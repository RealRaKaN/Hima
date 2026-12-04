"""Autonomy, part 2: what the drone does in flight.

States
  PATROL          the planned route, ArduPilot AUTO (fixed wing)
  FOLLOW_HERD     over a herd, ArduPilot GUIDED: it flies to the herd's centre as a plane, and there ArduPilot changes
                  to VTOL and hovers (Q_GUIDED_MODE = 1, quadplane.cpp: "switch to VTOL flight when the guided
                  destination is reached and hover"). It stays over the herd and moves only when the herd's centre is
                  more than hover_move_m from where it hovers ("stop in place or move a little",
                  not passes back and forth like a plane)
                  phases once at the stand-off point (VTOL): a big herd (spread > big_herd_m) is flown first in
                  survey lines survey_spacing_m apart (skip order); then a quarter-circle arc around the centre on the
                  downwind side, nose on the centre; then the hover; then (where it watched from, never over the herd) climb to spin_alt_m and turn
                  360 deg in one steady turn of the yaw stick (vehicles around the herd), then the route. Strong wind:
                  hover only
  FOLLOW_VEHICLE  the same over a vehicle near a herd, until the vehicle leaves the herd
  CHECK           a candidate seen while searching high (an animal box in candidate_frames frames at one place).
                  GUIDED as a plane, never arriving (arriving starts a hover), down at observe_alt_m. Tilted camera
                 : a set-up point candidate_lead_m before the candidate (into the wind, else back the way it
                  came), then straight at it, re-aimed so it stays on the nose, to a VTOL stop at the stand-off
                  point observe_alt * tan(tilt) short of it (never over it); a herd seen is then followed
                  from there.
                  Nadir: a set-up point candidate_turn_m to the left, then a straight line through the candidate. On that pass the camera
                  (tilted forward) sees it again closer; registered animals within candidate_confirm_m decide: a herd
                  is followed, a single animal is noted, nothing = a false candidate. Then back to the route (AUTO)
                  A visit (injured) uses the same pass: a single animal from a check is on the watch list (INJ1);
                  visit 2 after visit2_after_s, visit 3 after visit3_after_s. Still within visit_same_m = INJ2 / INJ3;
                  moved = withdrawn; not seen = "not found"
  PHOTO           after INJ3 the drone hovers at its stand-off point, goes down to injury_photo_alt_m (VTOL) for
                  injury_photo_s, climbs back and resumes; it stops and climbs at once if the animal moves
  RTL             going home: energy, or ArduPilot itself chose RTL (fence, failsafe); no more commands
  MANUAL          the pilot took over (a mode we did not ask for); back to PATROL when the pilot selects AUTO

Rules
  - In-flight following has its own time: planner.herd_share of the forward flight (Budget.herd_s, in forward-flight
    seconds). Hovering draws vehicle.hover_power_ratio times the power, so one second of hover costs that many seconds
    of the budget (and of the energy left). A drone within hover_arrive_m of its hover point counts as hovering.
  - A herd: >= herd_min_animals within herd_link_m of each other (each animal at its last place, kept
    herd_memory_s). Hovered over at most follow_herd_max_s, until lost herd_lost_s, and not again within
    herd_revisit_s / herd_revisit_m (the same for a vehicle already followed).
  - A vehicle is a danger only within vehicle_near_herd_m (200 m) of a herd (a single animal counts here); within
    vehicle_close_m (30 m) the station gets "HIMA VEH CLOSE" at once. It is followed until it is more than
    vehicle_leave_m from the herd's last known place for vehicle_leave_s, or lost vehicle_lost_s; there is no time
    limit and the herd budget does not stop it: only the energy does. A vehicle near a herd
    beats a herd. All vehicles are one class (nothing is known yet about the reserve's own
    vehicles); [rangers].enabled = false keeps rangers.py out.
  - Energy: home when the forward flight left, minus the way home and the vertical landing, falls under
    energy_margin_s, or the battery reads reserve_frac + battery_margin_pct.
  - No pose: a follow cannot go on; back to the route.
  - Targets outside the safe area (plan_margin_m inside the fence) are never sent.

All positions are local metres (east, north) from the flight's home, like the session frames. The LLM plays no part.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable

from hima.autonomy.planner import Budget
from hima.config import Config

PATROL, FOLLOW_HERD, FOLLOW_VEHICLE, RTL, MANUAL = "PATROL", "FOLLOW_HERD", "FOLLOW_VEHICLE", "RTL", "MANUAL"
CHECK, PHOTO = "CHECK", "PHOTO"
SPENDING = (FOLLOW_HERD, FOLLOW_VEHICLE, CHECK, PHOTO)  # states paid from the herd budget
HOME_MODES = {"RTL", "QRTL", "QLAND", "LAND"}          # ArduPilot is bringing the drone home or down on its own


VEH_STILL_MPS = 0.5      # slower than this between two sightings: the vehicle stands
VEH_MAX_MPS = 30.0       # a faster estimate is noise from the ground projection
VEH_PREDICT_S = 15.0     # out of the picture: on where it was going this long at most, then wait there (lost_s)


@dataclass(frozen=True)
class Command:
    kind: str                       # "mode" | "goto" | "say" | "yaw" (alt = heading, deg from north)
    mode: str | None = None
    x: float | None = None
    y: float | None = None
    alt: float | None = None
    text: str | None = None


@dataclass
class Herd:
    x: float
    y: float
    n: int
    last_t: float
    ids: tuple
    species: str | None = None       # A herd made of ground-placed boxes has no ids, only the boxes' species


@dataclass
class Vehicle:
    t: float
    x: float
    y: float
    owner: str | None               # None = unknown; else why it is the reserve's ("marker 3", "field op ...")


@dataclass
class Behaviour:
    cfg: Config
    budget: Budget
    is_safe: Callable[[float, float], bool] = lambda x, y: True
    route_leg: Callable[[], tuple | None] = lambda: None  # The mission leg flown now ((x, y) from, (x, y) to)
    state: str = PATROL
    animals: dict = field(default_factory=dict)          # animal id -> (t, x, y, species)
    vehicles: list = field(default_factory=list)         # recent Vehicle sightings
    visited: list = field(default_factory=list)          # (x, y, t_end) of herds already followed
    visited_veh: list = field(default_factory=list)      # (x, y, t_end) of vehicle follows (no follow again soon)
    follow_spent_s: float = 0.0                           # seconds spent following (clock time)
    follow_cost_s: float = 0.0                            # the same in forward-flight seconds (hover costs more)
    hover_s: float = 0.0                                  # seconds hovering (energy: hover_power_ratio each)
    log: list = field(default_factory=list)              # (t, state, why)
    follows: list = field(default_factory=list)          # one dict per follow
    _expect: str = "AUTO"
    _expect_since: float = 0.0
    _odd_since: float | None = None
    _last_t: float | None = None
    _last_pose: tuple | None = None
    _next_tick: float = -1e9
    _target: tuple | None = None                          # (x, y) of the guided (hover) point now
    _follow: dict | None = None
    _ranger_said: dict = field(default_factory=dict)      # owner -> t of the last "ranger" message
    _close_said: float = -1e9                             # t of the last "vehicle close" message
    boxes: list = field(default_factory=list)            # (t, x, y, conf) of every animal box while searching
    candidates: list = field(default_factory=list)       # one dict per candidate (checked or only logged)
    odo_m: float = 1e12                                   # route flown since the last candidate (first one allowed)
    _track: list = field(default_factory=list)            # (t, x, y) of the last poses: the direction of travel
    _check: dict | None = None
    watch: list = field(default_factory=list)            # Single animals to visit again (injured?)
    _photo: dict | None = None
    wind: tuple | None = None                             # (from_deg, speed_mps) from the autopilot's WIND message
    spun: bool = False                                    # The executor counted the 360 deg spin through
    important: list = field(default_factory=list)        # (x, y) of past poaching / vehicle incidents
    past_herds: list = field(default_factory=list)       # (x, y) of herds seen on today's earlier flights (history)
    reactions: list = field(default_factory=list)        # Every herd reaction to the drone (level 1 / 2)
    rejoins: list = field(default_factory=list)          # Every way back onto the planned line
    _rejoin: dict | None = None                           # Flying (GUIDED) back to the planned line
    _ahist: dict = field(default_factory=dict)            # Animal id -> its places of the last 3 s

    # ---- what the camera saw --------------------------------------------------------------------------
    def see_animals(self, t: float, pts: list[tuple[int, str, float, float]]) -> None:
        for aid, sp, x, y in pts:
            self.animals[aid] = (t, x, y, sp)
            hs = self._ahist.setdefault(aid, [])
            hs.append((t, x, y))
            if hs[0][0] < t - 10.0:
                self._ahist[aid] = [q for q in hs if q[0] >= t - 10.0]
        if len(self._ahist) > 200:
            self._ahist = {k: v for k, v in self._ahist.items() if v and v[-1][0] >= t - 10.0}

    def _walk_velocity(self, t, h: Herd) -> tuple[float, float] | None:
        """(simulated flight 9: a false DISTURB 1 on a grazing herd of 5 with 3 in the picture; the centre of the animals
        in view moved 1.4 m/s as they came and went): the herd's walk is the median of each animal's own move between
        the first and the last 2 s of its last 5 to 10 s (>= 2 places at each end). Needs >= 2 such animals; else
        None (flight 9 truth: the herd grazed; animals came into the picture as the nose turned, placed anew)."""
        vxs, vys = [], []
        for aid in h.ids:
            q = [p for p in self._ahist.get(aid, []) if p[0] >= t - 10.0]
            if len(q) < 4 or q[-1][0] - q[0][0] < 5.0:
                continue
            e = [p for p in q if p[0] - q[0][0] <= 2.0]
            lt = [p for p in q if q[-1][0] - p[0] <= 2.0]
            if len(e) < 2 or len(lt) < 2:          # one edge-of-picture frame at either end is not a move
                continue
            te, tl = sum(p[0] for p in e) / len(e), sum(p[0] for p in lt) / len(lt)
            dt = tl - te
            if dt < 3.0:
                continue
            vxs.append((sum(p[1] for p in lt) / len(lt) - sum(p[1] for p in e) / len(e)) / dt)
            vys.append((sum(p[2] for p in lt) / len(lt) - sum(p[2] for p in e) / len(e)) / dt)
        if len(vxs) < 2:
            return None
        vxs.sort(), vys.sort()
        m = len(vxs) // 2
        return ((vxs[m] + vxs[~m]) / 2, (vys[m] + vys[~m]) / 2)

    def _animal_velocity(self, aid, t) -> tuple[float, float] | None:
        """One tracked animal's ground velocity (least squares over its last 3 s, >= 2 s and 6 places)."""
        q = [p for p in self._ahist.get(aid, []) if p[0] >= t - 3.0]
        if len(q) < 6 or q[-1][0] - q[0][0] < 2.0:
            return None
        tm = sum(p[0] for p in q) / len(q)
        xm, ym = sum(p[1] for p in q) / len(q), sum(p[2] for p in q) / len(q)
        st = sum((p[0] - tm) ** 2 for p in q)
        if st <= 1e-9:
            return None
        return (sum((p[0] - tm) * (p[1] - xm) for p in q) / st, sum((p[0] - tm) * (p[2] - ym) for p in q) / st)

    def _running_off(self, t, pose, h: Herd) -> float | None:
        """(simulated flight 9: a herd ran off 6 s after the drone stopped and left the 47-77 m picture in ~3 s, before
        the centre's 5 s window): the median speed of the herd's animals that run (> disturb_fast_mps) away from the
        drone, when they are >= 2 and >= half of the animals with a velocity; else None."""
        bh = self.cfg.behaviour
        vs = []
        for aid in h.ids:
            v = self._animal_velocity(aid, t)
            a = self.animals.get(aid)
            if v is None or a is None:
                continue
            vs.append((math.hypot(*v), v[0] * (a[1] - pose[0]) + v[1] * (a[2] - pose[1]) > 0))
        fast = sorted(sp for sp, away in vs if away and sp > bh.disturb_fast_mps)
        if len(fast) >= 2 and 2 * len(fast) >= len(vs):
            return fast[len(fast) // 2]
        return None

    def see_boxes(self, t: float, pts: list[tuple], agl_m: float | None = None) -> None:
        """Every animal box of a frame (x, y, conf[, species]), registered or not; kept while searching high,
        and the sure ones near the candidate during a pass (they confirm it when the tracker gives no id)."""
        bh = self.cfg.behaviour
        if self.state == PATROL and agl_m is not None and agl_m >= self.cfg.detector.upscale_above_m:
            self.boxes += [(t, p[0], p[1], p[2]) for p in pts]
        self.boxes = [b for b in self.boxes if t - b[0] <= bh.candidate_window_s]
        k = self._check
        if self.state == CHECK and k is not None:
            cx, cy = k["c"]["x"], k["c"]["y"]
            k.setdefault("_boxes", []).extend(
                (t, p[0], p[1], p[2], p[3] if len(p) > 3 else None) for p in pts
                if p[2] >= bh.confirm_box_conf and math.hypot(p[0] - cx, p[1] - cy) <= bh.candidate_confirm_m)
        f = self._follow
        if (self.state == FOLLOW_HERD and f is not None and agl_m is not None and self._tilted()
                and f.get("_phase") in ("hover", "arc", "survey")):
            # (simulated flight 10: the tracker gave the running herd's boxes no id, so the ids' places stood still): the
            # sure boxes near the followed herd, with their ground distance from the drone, for the last 12 s
            cx, cy = f["_center"]
            pp = self._last_pose
            f["_bx"] = [q for q in f.get("_bx", []) if t - q[0] <= 12.0] + [
                (t, p[0], p[1], p[2], None if pp is None else math.hypot(p[0] - pp[0], p[1] - pp[1]),
                 p[3] if len(p) > 3 else None)
                for p in pts if p[2] >= bh.confirm_box_conf and math.hypot(p[0] - cx, p[1] - cy) <= bh.herd_link_m]
        ph = self._photo
        if self.state == PHOTO and ph is not None and agl_m is not None and ph["step"] in ("mid", "down", "low"):
            # On the way down and at 10 m the animal is placed again from its boxes (the place from 60 m is
            # +-3 m, the 10 m picture ~5 x 5 m)
            ax, ay = ph["at"]
            ph.setdefault("_fix", []).extend((t, p[0], p[1], agl_m) for p in pts
                                             if p[2] >= 0.2 and math.hypot(p[0] - ax, p[1] - ay) <= bh.photo_refine_m)
            ph["_fix"] = [q for q in ph["_fix"] if t - q[0] <= 3.0]
        f = self._follow
        if self.state == FOLLOW_HERD and f is not None:
            # While the plane slows down for the stand-off the tracker still gives no id; sure boxes near the
            # herd keep it "seen" (its place still comes from the tracked animals)
            c = f["_center"]
            if any(p[2] >= bh.confirm_box_conf and math.hypot(p[0] - c[0], p[1] - c[1]) <= max(bh.herd_link_m * 3, 300.0)
                   for p in pts):
                f["_last_seen"] = max(f["_last_seen"], t)
            if f.get("look") and f.get("_phase") == "hover":
                # the whole look (simulated flight 12: 5 reem, at 60 m mostly one boxed per frame, conf 0.2-0.8)
                f["_boxes"] = [b for b in f.get("_boxes", []) if t - b[0] <= bh.count_look_s + 2.0] + [
                    (t, p[0], p[1], p[2], p[3] if len(p) > 3 else None) for p in pts
                    if p[2] >= 0.2 and math.hypot(p[0] - c[0], p[1] - c[1]) <= bh.herd_link_m]

    @staticmethod
    def _place_count(boxes, r: float = 2.5, need: int = 3) -> int:
        """The animals of a still hover from where their boxes fall on the ground over the look: boxes within r
        of a place's mean are one animal; a place counts with >= need boxes over >= 0.5 s. Grazing animals stand
        still, so a detector that finds one of five per frame still finds each at its own place (flight 12: 5 reem
        -> 3 places, the lone injured oryx -> 1 place in flights 9 to 12, herd A of 6 -> 6). Only in a still hover:
        while the drone moves the places drift (flight 10, the arc: 12 for 6)."""
        cl: list[list] = []
        for b in sorted(boxes, key=lambda q: -q[3]):
            best = None
            for c in cl:
                d = math.hypot(b[1] - c[0], b[2] - c[1])
                if d <= r and (best is None or d < best[0]):
                    best = (d, c)
            if best is None:
                cl.append([b[1], b[2], [b]])
            else:
                c = best[1]
                c[2].append(b)
                c[0] += (b[1] - c[0]) / len(c[2])
                c[1] += (b[2] - c[1]) / len(c[2])
        return sum(1 for c in cl if len(c[2]) >= need and max(q[0] for q in c[2]) - min(q[0] for q in c[2]) >= 0.5)

    def _box_herd(self, k) -> Herd | None:
        """The animals of a pass from its ground-placed boxes: per frame, boxes closer than confirm_box_merge_m are
        one animal; the count is the 2nd largest frame count (one frame alone can be a double box), the place the
        mean of the boxes of the frames with at least that count."""
        bh = self.cfg.behaviour
        frames: dict[float, list] = {}
        for b in k.get("_boxes", []):
            fr = frames.setdefault(b[0], [])
            if all(math.hypot(b[1] - q[1], b[2] - q[2]) > bh.confirm_box_merge_m for q in fr):
                fr.append(b)
        if len(frames) < bh.confirm_box_frames:
            return None
        counts = sorted((len(v) for v in frames.values()), reverse=True)
        n = counts[min(1, len(counts) - 1)] if bh.confirm_box_frames > 1 else counts[0]
        pts = [b for v in frames.values() if len(v) >= n for b in v]
        sp = [b[4] for b in pts if b[4]]
        return Herd(sum(b[1] for b in pts) / len(pts), sum(b[2] for b in pts) / len(pts), n, max(frames),
                    (), max(set(sp), key=sp.count) if sp else None)

    def find_candidate(self, t: float) -> dict | None:
        """The strongest group of recent boxes seen in >= candidate_frames frames within candidate_link_m."""
        bh = self.cfg.behaviour
        self.boxes = [b for b in self.boxes if t - b[0] <= bh.candidate_window_s]
        best = None
        for b in self.boxes:
            near = [q for q in self.boxes if math.hypot(q[1] - b[1], q[2] - b[2]) <= bh.candidate_link_m]
            frames = {round(q[0], 3) for q in near}
            if len(frames) >= bh.candidate_frames:
                score = sum(q[3] for q in near)
                if best is None or score > best[0]:
                    best = (score, near, len(frames))
        if best is None:
            return None
        _, near, nf = best
        return {"t": round(t, 1), "x": round(sum(q[1] for q in near) / len(near), 1),
                "y": round(sum(q[2] for q in near) / len(near), 1), "frames": nf,
                "best_conf": round(max(q[3] for q in near), 3)}

    def see_wind(self, from_deg: float, speed_mps: float) -> None:
        self.wind = (from_deg % 360.0, speed_mps)

    def strong_wind(self) -> bool:
        return self.wind is not None and self.wind[1] >= self.cfg.behaviour.wind_strong_mps

    def see_vehicles(self, t: float, pts: list[tuple[float, float, str | None]]) -> None:
        for x, y, owner in pts:
            self.vehicles.append(Vehicle(t, x, y, owner))
        keep = max(self.cfg.behaviour.vehicle_lost_s, self.cfg.behaviour.herd_memory_s)
        self.vehicles = [v for v in self.vehicles if t - v.t <= keep]

    def herds(self, t: float, min_n: int) -> list[Herd]:
        """Single-linkage groups of the animals seen in the last herd_memory_s, at their last place."""
        bh = self.cfg.behaviour
        pts = [(aid, x, y, ts) for aid, (ts, x, y, _) in self.animals.items() if t - ts <= bh.herd_memory_s]
        groups: list[list] = []
        for p in pts:
            near = [g for g in groups if any(math.hypot(p[1] - q[1], p[2] - q[2]) <= bh.herd_link_m for q in g)]
            merged = [p]
            for g in near:
                merged += g
                groups.remove(g)
            groups.append(merged)
        out = []
        for g in groups:
            if len(g) >= min_n:
                out.append(Herd(sum(q[1] for q in g) / len(g), sum(q[2] for q in g) / len(g), len(g),
                                max(q[3] for q in g), tuple(sorted(q[0] for q in g))))
        return sorted(out, key=lambda h: (-h.n, -h.last_t))

    # ---- decisions --------------------------------------------------------------------------------------
    def energy_left_s(self, t: float, pos: tuple[float, float] | None) -> float:
        """Forward-flight seconds left after going home and landing (time model; t = mission s since arming)."""
        v = self.cfg.vehicle
        used = t + (v.takeoff_hover_s + self.hover_s) * (v.hover_power_ratio - 1)
        home = 0.0 if pos is None else math.hypot(*pos) / v.cruise_speed_mps
        return self.budget.usable_s - used - home - v.landing_hover_s * v.hover_power_ratio

    def hovering(self, pose) -> bool:
        """Following and within hover_arrive_m of the hover point (ArduPilot hovers there with Q_GUIDED_MODE)."""
        if self.state == FOLLOW_HERD and self._follow is not None and self._follow.get("_phase", "approach") != "approach":
            return pose is not None                       # survey, arc, hover and spin are all flown as a VTOL
        return (self.state in (FOLLOW_HERD, FOLLOW_VEHICLE, PHOTO) and pose is not None and self._target is not None
                and math.hypot(pose[0] - self._target[0], pose[1] - self._target[1]) <= self.cfg.behaviour.hover_arrive_m)

    def tick(self, t: float, pose: tuple[float, float, float] | None, mode: str | None,
             battery_pct: float | None = None, landing: bool = False) -> list[Command]:
        """Called every frame; decides at most every behaviour.tick_s. pose = (x, y, agl) or None."""
        bh = self.cfg.behaviour
        if pose is not None and self._last_pose is not None and self.state == PATROL:
            self.odo_m += math.hypot(pose[0] - self._last_pose[0], pose[1] - self._last_pose[1])
        if pose is not None:
            self._track = [p for p in self._track if t - p[0] <= 10.0] + [(t, pose[0], pose[1])]
        if self._last_t is not None and self.state in SPENDING:
            dt = max(0.0, t - self._last_t)
            self.follow_spent_s += dt
            if self.hovering(self._last_pose):
                self.hover_s += dt
                self.follow_cost_s += dt * self.cfg.vehicle.hover_power_ratio
                if self._follow is not None:
                    self._follow["_hover_s"] += dt
            else:
                self.follow_cost_s += dt
        self._last_t, self._last_pose = t, pose
        if t + 1e-9 < self._next_tick:
            return []
        self._next_tick = t + bh.tick_s
        out: list[Command] = []

        # 1. what ArduPilot is doing: its own return home, or the pilot
        if mode in HOME_MODES and self.state != RTL:
            self._to(t, RTL, f"autopilot mode {mode}")
            self._end_follow(t, "autopilot home")
            return [Command("say", text=f"HIMA AP {mode} @{t:.0f}")]
        if self.state == RTL:
            return []
        if mode is not None and mode != self._expect and t - self._expect_since > bh.manual_grace_s:
            self._odd_since = t if self._odd_since is None else self._odd_since
            if t - self._odd_since >= bh.manual_grace_s and self.state != MANUAL:
                self._end_follow(t, f"pilot mode {mode}")
                self._to(t, MANUAL, f"mode {mode} not asked for")
                return [Command("say", text=f"HIMA MANUAL {mode} @{t:.0f}")]
        else:
            self._odd_since = None
        if self.state == MANUAL:
            if mode == "AUTO":
                self._expect, self._expect_since = "AUTO", t
                self._to(t, PATROL, "pilot gave back AUTO")
                return [Command("say", text=f"HIMA AUTO BACK @{t:.0f}")]
            return []

        # 2. energy
        pos = None if pose is None else (pose[0], pose[1])
        left = self.energy_left_s(t, pos)
        low_batt = battery_pct is not None and battery_pct <= self.cfg.vehicle.reserve_frac * 100 + bh.battery_margin_pct
        if left <= bh.energy_margin_s or low_batt:
            self._end_follow(t, "energy")
            self._end_check(t, "energy")
            self._photo = None
            self._drop_rejoin(t, "energy")
            self._to(t, RTL, "battery" if low_batt else f"energy left {left:.0f} s")
            return self._mode(t, "RTL") + [Command("say", text=f"HIMA RTL ENERGY @{t:.0f}")]

        # 3. no position: no follow
        if pose is None:
            if self.state != PATROL or self._rejoin is not None:
                self._end_follow(t, "no position")
                self._end_check(t, "no position")
                self._photo = None
                self._drop_rejoin(t, "no position")
                out += self._mode(t, "AUTO") + [Command("say", text=f"HIMA RESUME NOPOS @{t:.0f}")]
                self._to(t, PATROL, "no position")
            return out

        # On the way back to the planned line; AUTO before arriving (arriving would start a hover)
        rj = self._rejoin
        if self.state == PATROL and rj is not None:
            d = math.hypot(pose[0] - rj["p"][0], pose[1] - rj["p"][1])
            if d <= bh.rejoin_switch_m or t - rj["t"] > rj["max_s"]:
                self._rejoin = None
                rj["rec"]["end_t"] = round(t, 1)
                rj["rec"]["result"] = "on the line" if d <= bh.rejoin_switch_m else "time"
                out += self._mode(t, "AUTO") + [Command("say", text=f"HIMA ROUTE BACK @{t:.0f}")]

        budget_left = self.budget.herd_s - self.follow_cost_s
        up = not landing and pose[2] >= 0.8 * self.cfg.vehicle.patrol_alt_m
        # a herd needs at least herd_min_hover_s of hover left in the budget
        can_start = up and budget_left > bh.herd_min_hover_s * self.cfg.vehicle.hover_power_ratio

        # 4. a vehicle near a herd (beats everything but energy; the herd budget does not stop it)
        veh, d_herd = self._vehicle_near_herd(t)
        if veh is not None and veh.owner is not None:
            last = self._ranger_said.get(veh.owner)
            if last is None or t - last > 120.0:
                self._ranger_said[veh.owner] = t
                out.append(Command("say", text=f"HIMA VEH RANGER {veh.owner[:18]} @{t:.0f}"))
            veh = None
        if veh is not None and d_herd <= bh.vehicle_close_m and t - self._close_said > 120.0:
            self._close_said = t
            out.append(Command("say", text=f"HIMA VEH CLOSE {d_herd:.0f}m @{t:.0f}"))
        if self.state == FOLLOW_VEHICLE:
            return out + self._go_on_vehicle(t, pose)
        if veh is not None and (up or self.state == CHECK) and self.state != PHOTO:
            self._end_follow(t, "vehicle near herd")
            self._end_check(t, "vehicle near herd")
            return out + self._start(t, FOLLOW_VEHICLE, (veh.x, veh.y), f"vehicle {d_herd:.0f} m from a herd")

        # 5. herds
        if self.state == FOLLOW_HERD:
            return out + self._go_on_herd(t, pose, budget_left)
        if self.state == CHECK:
            return out + self._go_on_check(t, pose, budget_left)
        if self.state == PHOTO:
            return out + self._go_on_photo(t, pose)
        if can_start:
            for h in self.herds(t, bh.herd_min_animals):
                if not self._visited(t, h) and t - h.last_t <= bh.herd_lost_s:
                    return out + self._start(t, FOLLOW_HERD, (h.x, h.y), f"herd of {h.n}", herd=h)

        # 6. a visit due (injured): close enough and with budget
        if self.state == PATROL and up:
            for w in self.watch:
                due = w["t1"] + (bh.visit2_after_s if w["stage"] == 1 else bh.visit3_after_s)
                if w["state"] != "watch" or t < due:
                    continue
                if (2 * math.hypot(w["x"] - pose[0], w["y"] - pose[1]) > bh.visit_max_detour_m
                        or budget_left < bh.candidate_min_budget_s / 2):
                    continue
                return out + self._start_check(t, pose, {"t": round(t, 1), "x": w["x"], "y": w["y"],
                                                         "frames": 0, "best_conf": 0.0, "visit": w["id"]}, log=False)

        # 7. a candidate: at most one per candidate_every_m of route, checked only with budget for a small herd
        if self.state == PATROL and up and self.odo_m >= bh.candidate_every_m:
            c = self.find_candidate(t)
            if c is not None and not self._near_visit(t, c["x"], c["y"], self.visited):
                self.odo_m = 0.0
                self.boxes = []
                self.candidates.append(c)
                if budget_left < bh.candidate_min_budget_s:
                    c["result"] = "logged: budget"
                    return out + [Command("say", text=f"HIMA CAND LOGGED @{t:.0f}")]
                return out + self._start_check(t, pose, c)
        return out

    # ---- a candidate: turn back and pass over it lower -----------------------------------------
    def _heading_unit(self) -> tuple[float, float] | None:
        if len(self._track) < 2:
            return None
        t0, x0, y0 = self._track[0]
        t1, x1, y1 = self._track[-1]
        tr = [p for p in self._track if t1 - p[0] <= 5.0]
        t0, x0, y0 = tr[0]
        n = math.hypot(x1 - x0, y1 - y0)
        return None if n < 5.0 else ((x1 - x0) / n, (y1 - y0) / n)

    def _start_check(self, t, pose, c, log: bool = True) -> list[Command]:
        bh = self.cfg.behaviour
        u = self._heading_unit() or self._dir_from((c["x"], c["y"]), pose)
        if self._tilted():
            # SITL: the tilted camera sees 47-77 m ahead at 60 m, so the pass must come straight at the
            # candidate from far enough to be lined up when it enters the picture. Into the wind when there is wind
            # (slower over the ground: more frames, the upwind approach), else back the way the drone came
            side = self._wind_side()
            if side is not None:
                a = math.radians((side + 180.0) % 360.0)
                p = (math.sin(a), math.cos(a))
            else:
                p = (-u[0], -u[1])
            w1 = (c["x"] - bh.candidate_lead_m * p[0], c["y"] - bh.candidate_lead_m * p[1])
            dx, dy = p
        else:
            left = (-u[1], u[0])
            w1 = (pose[0] + 60.0 * u[0] + bh.candidate_turn_m * left[0],
                  pose[1] + 60.0 * u[1] + bh.candidate_turn_m * left[1])
            dx, dy = c["x"] - w1[0], c["y"] - w1[1]
        n = math.hypot(dx, dy) or 1.0
        w2 = (c["x"] + bh.candidate_pass_m * dx / n, c["y"] + bh.candidate_pass_m * dy / n)
        if self._tilted():
            # (simulated flight 11: the pass flew over the herds at 1 and 9 m: the candidate enters the 47-77 m picture
            # ~75 m ahead and the plane needs ~60 m to turn away at 23 m/s): the pass ends at the stand-off point,
            # observe_alt * tan(tilt) short of the candidate; ArduPlane arrives there in VTOL, the nose on it, and
            # the candidate is in the middle of the picture while it slows down and stops
            w2 = (c["x"] - self._standoff_d() * dx / n, c["y"] - self._standoff_d() * dy / n)
        if not all(self.is_safe(*p) for p in (w1, w2, (c["x"], c["y"]))):
            c["result"] = "logged: unsafe"
            return [Command("say", text=f"HIMA CAND UNSAFE @{t:.0f}")]
        # SITL: a visit flies km to the animal first; the time limit is for the check, so the way there is added
        go_s = math.hypot(w1[0] - pose[0], w1[1] - pose[1]) / self.cfg.vehicle.cruise_speed_mps
        self._drop_rejoin(t, "a new task came first")
        self._check = {"c": c, "w1": w1, "w2": w2, "leg": 1, "start_t": t, "pass_dir": (dx / n, dy / n),
                       "_start_spent": self.follow_spent_s, "max_s": bh.candidate_max_s + go_s}
        self._to(t, CHECK, "visit" if "visit" in c else "candidate")
        word = f"VISIT {c['visit']}" if "visit" in c else "CAND CHECK"
        return self._goto(t, w1) + [Command("say", text=f"HIMA {word} @{t:.0f}")]

    def _go_on_check(self, t, pose, budget_left) -> list[Command]:
        bh = self.cfg.behaviour
        k = self._check
        c = k["c"]
        cx, cy = c["x"], c["y"]
        # confirmed: a herd near the candidate is followed (it needs the hover budget), a single animal is noted
        near = [h for h in self.herds(t, 1) if math.hypot(h.x - cx, h.y - cy) <= bh.candidate_confirm_m
                and h.last_t >= k["start_t"]]
        herd = max(near, key=lambda h: h.n, default=None)
        if herd is None:                                     # No tracker id at pass speed: the boxes
            herd = self._box_herd(k)
            near = [herd] if herd is not None else []
            if herd is not None:
                c["confirmed_by"] = "boxes"
        if "visit" in c:
            return self._go_on_visit(t, pose, k, near)
        if herd is not None and herd.n >= bh.herd_min_animals and self._tilted() and "visit" not in c:
            legs = self._legs(t, pose, k)                    # Stop at the stand-off point first (no overflight)
            if (legs is None or legs) and t - k["start_t"] <= k["max_s"]:
                return legs or []
        if herd is not None and herd.n >= bh.herd_min_animals:
            follow = budget_left > bh.herd_min_hover_s * self.cfg.vehicle.hover_power_ratio and not self._visited(t, herd)
            self._end_check(t, f"herd of {herd.n}")
            if follow:
                return self._start(t, FOLLOW_HERD, (herd.x, herd.y), f"herd of {herd.n} (candidate)", herd=herd)
            return self._back(t, "herd seen")
        if t - k["start_t"] > k["max_s"]:
            self._end_check(t, "alone" if herd is not None else "time")
            return self._back(t, "check time")
        legs = self._legs(t, pose, k)
        if legs is None or legs:
            return legs or []
        # the pass is over
        if (herd is not None and self._tilted() and not self._visited(t, herd)
                and budget_left > (bh.count_look_s + bh.herd_min_hover_s) * self.cfg.vehicle.hover_power_ratio):
            # (simulated flight 8: a herd of 4 oryx counted as 1 on the pass, put on the watch list as "injured"): at
            # 22 m/s the pass gives a few frames; so stop at the stand-off point and count in the hover first
            self._end_check(t, "look: count in the hover")
            out = self._start(t, FOLLOW_HERD, (herd.x, herd.y), f"{herd.n} animal seen on the pass: count", herd=herd)
            if self._follow is not None:
                self._follow["look"] = True
                self._follow["_species"] = herd.species
                self._follow["_cand"] = c
                return out
            c["result"] = "alone"                            # could not start (unsafe target): as before
        else:
            self._end_check(t, "alone" if herd is not None else "nothing")
        out = self._add_watch(t, herd) if herd is not None else []
        return out + self._back(t, "check done")

    def _add_watch(self, t, herd) -> list[Command]:
        bh = self.cfg.behaviour
        if len(self.watch) >= bh.watch_max:
            return []
        sp = herd.species or (self.animals.get(herd.ids[0], (0, 0, 0, "?"))[3] if herd.ids else "?")
        self.watch.append({"id": len(self.watch) + 1, "x": round(herd.x, 1), "y": round(herd.y, 1),
                           "species": sp, "t1": round(t, 1), "stage": 1, "state": "watch", "visits": []})
        return [Command("say", text=f"HIMA WATCH {len(self.watch)} @{t:.0f}")]

    # ---- visits to a single animal (injured) -----------------------------------------------------
    def _legs(self, t, pose, k) -> list[Command] | None:
        """Leg 1 -> 2 switch (and, tilted camera, re-aiming at the candidate): None while flying, a goto list for
        a new point, [] when the pass is over."""
        bh = self.cfg.behaviour
        if k["leg"] == 1:
            # tilted: switch earlier; near the set-up point at 25 m/s ArduPlane already began the VTOL arrival
            # (SITL: MC and a climb to 86 m, then the pass at 72-79 m instead of 60)
            sw = bh.candidate_lead_switch_m if self._tilted() else bh.candidate_switch_m
            if math.hypot(pose[0] - k["w1"][0], pose[1] - k["w1"][1]) <= sw:
                k["leg"] = 2
                return self._goto(t, k["w2"])
            return None
        cx, cy = k["c"]["x"], k["c"]["y"]
        ux, uy = k["pass_dir"]
        along = (pose[0] - cx) * ux + (pose[1] - cy) * uy
        near_w2 = math.hypot(pose[0] - k["w2"][0], pose[1] - k["w2"][1]) <= bh.candidate_switch_m
        if not self._tilted():
            return [] if along > 20.0 or near_w2 else None
        # tilted: over once stopped at the stand-off point, or (overshoot) the candidate closer ahead than
        # candidate_end_m (the bottom of the picture)
        D = self._standoff_d()
        if along >= -bh.candidate_end_m or (math.hypot(pose[0] - k["w2"][0], pose[1] - k["w2"][1]) <= 12.0
                                            and self._speed(t) <= bh.arrive_speed_mps):
            return []
        # SITL: after the turn the plane is off the line, and GUIDED flies straight to w2, past the candidate
        # to one side; so aim w2 again on the line from the drone to the candidate (the nose stays on it). Only far
        # out: a new guided point near the end would start the VTOL arrival again
        vx, vy = cx - pose[0], cy - pose[1]
        d = math.hypot(vx, vy)
        if d > D + 150.0 and abs(math.degrees(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))) > 5.0:
            k["pass_dir"] = (vx / d, vy / d)
            k["w2"] = (cx - D * vx / d, cy - D * vy / d)
            if self.is_safe(*k["w2"]):
                return self._goto(t, k["w2"])
            k["w2"] = (cx, cy)
        return None

    def _drop_rejoin(self, t, why: str) -> None:
        """Stop flying back to the route line; its record says why (a visit or a herd came first)."""
        rj = self._rejoin
        self._rejoin = None
        if rj is not None and "result" not in rj["rec"]:
            rj["rec"]["end_t"] = round(t, 1)
            rj["rec"]["result"] = why

    def _standoff_d(self) -> float:
        return self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))

    def _tilted(self) -> bool:
        return self.cfg.camera.tilt_deg >= 1.0

    def _go_on_visit(self, t, pose, k, near) -> list[Command]:
        bh = self.cfg.behaviour
        w = next(x for x in self.watch if x["id"] == k["c"]["visit"])
        seen = [math.hypot(h.x - w["x"], h.y - w["y"]) for h in near]
        d = min(seen, default=None)
        legs = self._legs(t, pose, k)
        timeout = t - k["start_t"] > k["max_s"]
        if d is None:
            if legs is None and not timeout:
                return []
            if legs:                                        # leg 1 -> 2 switch
                return legs
            w["visits"].append({"t": round(t, 1), "result": "not found"})
            w["state"] = "not found"
            self._end_check(t, "visit: not found")
            return self._back(t, "visit not found")
        if d > bh.visit_same_m:
            w["visits"].append({"t": round(t, 1), "result": "moved", "d_m": round(d, 1)})
            w["state"] = "moved"
            self._end_check(t, "visit: moved")
            return [Command("say", text=f"HIMA WATCH {w['id']} MOVED @{t:.0f}")] + self._back(t, "visit moved")
        w["stage"] += 1
        w["visits"].append({"t": round(t, 1), "result": "same place", "d_m": round(d, 1)})
        herd_near = min((math.hypot(h.x - w["x"], h.y - w["y"]) for h in self.herds(t, bh.herd_min_animals)
                         if math.hypot(h.x - w["x"], h.y - w["y"]) > bh.visit_same_m), default=None)
        note = "" if herd_near is None or herd_near > 300.0 else f" herd {herd_near:.0f}m"
        self._end_check(t, f"visit: INJ{w['stage']}")
        say = [Command("say", text=f"HIMA STILL INJ{w['stage']} {w['id']}{note} @{t:.0f}")]
        if w["stage"] >= 3:
            w["state"] = "INJ3"
            return say + self._start_photo(t, pose, w)
        return say + self._back(t, "visit done")

    def _start_photo(self, t, pose, w) -> list[Command]:
        p = self.standoff((w["x"], w["y"]), pose)
        if not self.is_safe(*p):
            return self._back(t, "photo unsafe")
        self._photo = {"w": w, "p": p, "step": "hover", "since": None, "at": (w["x"], w["y"]),
                       "_start_spent": self.follow_spent_s}
        self._to(t, PHOTO, f"INJ3 photo {w['id']}")
        return self._goto(t, p)

    def _go_on_photo(self, t, pose) -> list[Command]:
        bh = self.cfg.behaviour
        k = self._photo
        w = k["w"]
        # the animal got up and moved: not immobile, the alert is withdrawn, climb and go
        moved = [a for a in self.animals.values() if t - a[0] <= 2.0
                 and bh.visit_same_m < math.hypot(a[1] - w["x"], a[2] - w["y"]) <= bh.candidate_confirm_m]
        if moved and k["step"] in ("mid", "down", "low"):
            w["state"] = "withdrawn: moved"
            self._photo = None
            return ([Command("say", text=f"HIMA WATCH {w['id']} UP WITHDRAWN @{t:.0f}"),
                     Command("goto", x=k["p"][0], y=k["p"][1], alt=self.follow_alt())] + self._back(t, "animal moved"))
        tilt = math.tan(math.radians(self.cfg.camera.tilt_deg))
        if k["step"] == "hover":
            if self.hovering(pose) and self._speed(t) <= bh.arrive_speed_mps:
                # SITL: down at the 60 m stand-off point, the tilted camera (10 m ahead at 10 m) missed the
                # animal. (simulated flight 7: 5 of 7 photos sand): first a stop at photo_mid_alt_m, photo_mid_alt * tan(tilt)
                # before it with the nose on it, where its boxes place it again (to ~1 m)
                ux, uy = self._dir_from(k["at"], pose)
                k["u"] = (ux, uy)
                d = bh.photo_mid_alt_m * tilt
                mid = (k["at"][0] - d * ux, k["at"][1] - d * uy)
                if not self.is_safe(*mid):
                    return self._back(t, "photo unsafe")
                k["step"], k["mid"], k["since"] = "mid", mid, None
                return self._photo_aim(t, mid, bh.photo_mid_alt_m)
            return []
        if k["step"] == "mid":
            mid = k["mid"]
            there = (abs(pose[2] - bh.photo_mid_alt_m) <= 3.0 and math.hypot(pose[0] - mid[0], pose[1] - mid[1]) <= 4.0
                     and self._speed(t) <= bh.arrive_speed_mps)
            if not there:
                return []
            k["since"] = k["since"] or t
            if t - k["since"] < 3.0:
                return self._photo_face(pose, k)
            self._photo_fix(k, bh.photo_mid_alt_m + 5.0)
            ux, uy = self._dir_from(k["at"], pose)
            d = bh.injury_photo_alt_m * tilt
            low = (k["at"][0] - d * ux, k["at"][1] - d * uy)
            if not self.is_safe(*low):
                return self._back(t, "photo unsafe")
            k["step"], k["low"], k["since"] = "down", low, None
            return self._photo_aim(t, low, bh.injury_photo_alt_m)
        if k["step"] == "down":
            low = k["low"]
            if pose[2] <= bh.injury_photo_alt_m + 2.0 and math.hypot(pose[0] - low[0], pose[1] - low[1]) <= 3.0:
                k["step"], k["since"] = "low", t
            return self._photo_face(pose, k)
        if k["step"] == "low" and t - k["since"] < bh.injury_photo_s:
            # every new box at 10 m: the nose on it, and the stand point moved when it is > 2 m off
            if self._photo_fix(k, bh.injury_photo_alt_m + 5.0):
                ux, uy = self._dir_from(k["at"], pose)
                d = bh.injury_photo_alt_m * tilt
                low = (k["at"][0] - d * ux, k["at"][1] - d * uy)
                if math.hypot(low[0] - k["low"][0], low[1] - k["low"][1]) > 2.0 and self.is_safe(*low):
                    k["low"] = low
                    return self._photo_aim(t, low, bh.injury_photo_alt_m)
            return self._photo_face(pose, k)
        if k["step"] == "low" and t - k["since"] >= bh.injury_photo_s:
            k["step"] = "up"
            w["photo_t"] = round(t, 1)
            return [Command("goto", x=k["p"][0], y=k["p"][1], alt=self.follow_alt())]
        if k["step"] == "up" and pose[2] >= self.follow_alt() - 5.0:
            self._photo = None
            return self._back(t, "photo done")
        return []

    def _photo_fix(self, k, max_agl) -> bool:
        """The animal's place from its boxes of the last 3 s seen from at most max_agl; True when it moved > 0.5 m."""
        q = [b for b in k.get("_fix", []) if b[3] <= max_agl]
        if not q:
            return False
        x, y = sum(b[1] for b in q) / len(q), sum(b[2] for b in q) / len(q)
        moved = math.hypot(x - k["at"][0], y - k["at"][1]) > 0.5
        k["at"] = (x, y)
        k.setdefault("fixes", 0)
        k["fixes"] += 1
        k["w"]["photo_at"] = [round(x, 1), round(y, 1)]
        return moved

    def _photo_aim(self, t, p, alt) -> list[Command]:
        k = self._photo
        yaw = math.degrees(math.atan2(k["at"][0] - p[0], k["at"][1] - p[1])) % 360.0
        k["_yaw"] = yaw
        return [Command("goto", x=p[0], y=p[1], alt=alt), Command("yaw", alt=round(yaw, 1))]

    def _photo_face(self, pose, k) -> list[Command]:
        """The nose on the animal's (latest) place, a new heading when it is > 3 deg off the last one."""
        if math.hypot(k["at"][0] - pose[0], k["at"][1] - pose[1]) < 3.0:
            return []
        yaw = math.degrees(math.atan2(k["at"][0] - pose[0], k["at"][1] - pose[1])) % 360.0
        if k.get("_yaw") is not None and abs((yaw - k["_yaw"] + 180) % 360 - 180) <= 3.0:
            return []
        k["_yaw"] = yaw
        return [Command("yaw", alt=round(yaw, 1))]

    def _end_check(self, t, why) -> None:
        k = self._check
        if k is None:
            return
        k["c"]["result"] = why
        k["c"]["spent_s"] = round(self.follow_spent_s - k["_start_spent"], 1)
        k["c"]["end_t"] = round(t, 1)
        self.visited.append((k["c"]["x"], k["c"]["y"], t))
        self._check = None
        self._target = None

    def _back(self, t, why) -> list[Command]:
        return self._to_route(t, why)

    def _to_route(self, t, why) -> list[Command]:
        """Back to the route. (simulated flight 6): AUTO alone flies straight from here to the leg's waypoint, off the
        planned line until it; so when the drone is more than rejoin_min_m from the leg it first flies (GUIDED, as a
        plane) to the leg rejoin_lead_m ahead of its foot point, and AUTO takes over rejoin_switch_m before that."""
        self._to(t, PATROL, f"resume: {why}")
        say = Command("say", text=f"HIMA RESUME {why.split()[0].upper()[:8]} @{t:.0f}")
        p, cross = self._rejoin_point()
        if p is None:
            self._rejoin = None
            return self._mode(t, "AUTO") + [say]
        pose = self._last_pose
        dist = math.hypot(p[0] - pose[0], p[1] - pose[1])
        rec = {"t": round(t, 1), "why": why, "off_line_m": round(cross, 1), "to": [round(p[0], 1), round(p[1], 1)]}
        self.rejoins.append(rec)
        self._rejoin = {"p": p, "t": t, "rec": rec, "max_s": 60.0 + 3.0 * dist / self.cfg.vehicle.cruise_speed_mps}
        alt = min(self.cfg.safety.alt_max_m, self.cfg.vehicle.patrol_alt_m)
        return self._goto(t, p, alt) + [say]

    def _rejoin_point(self) -> tuple[tuple[float, float] | None, float]:
        bh = self.cfg.behaviour
        leg, pose = self.route_leg(), self._last_pose
        if leg is None or pose is None:
            return None, 0.0
        (ax, ay), (bx, by) = leg
        L = math.hypot(bx - ax, by - ay)
        if L < 1.0:
            return None, 0.0
        ux, uy = (bx - ax) / L, (by - ay) / L
        along = (pose[0] - ax) * ux + (pose[1] - ay) * uy
        cross = abs((pose[0] - ax) * uy - (pose[1] - ay) * ux)
        if cross < bh.rejoin_min_m:
            return None, cross
        s = max(0.0, along) + bh.rejoin_lead_m
        if s > L - bh.rejoin_switch_m:                     # near the leg's end: AUTO to its waypoint, then on the line
            return None, cross
        p = (ax + s * ux, ay + s * uy)
        return (p if self.is_safe(*p) else None), cross

    # ---- follow mechanics: fly there, hover, move a little ----------------------------------------
    def _start(self, t, state, at, why, herd: Herd | None = None) -> list[Command]:
        p = self.standoff(at, self._last_pose)
        if not (self.is_safe(*at) and self.is_safe(*p)):
            return []                                     # never a target outside the safe area
        self._drop_rejoin(t, "a new task came first")
        self._follow = {"kind": state, "start_t": round(t, 1), "at": [round(at[0], 1), round(at[1], 1)],
                        "why": why, "n": herd.n if herd else None, "spent_s": 0.0, "hover_s": 0.0, "moves": 0,
                        "_start_spent": self.follow_spent_s, "_hover_s": 0.0, "_last_seen": t, "_center": at,
                        "_far_since": None, "_herd": (herd.x, herd.y) if herd else None, "_aim": at,
                        "_dir": self._dir_from(at, self._last_pose)}
        self._to(t, state, why)
        word = "HERD" if state == FOLLOW_HERD else "VEH"
        extra = f" {herd.n}" if herd else ""
        say = [Command("say", text=f"HIMA FOLLOW {word}{extra} @{t:.0f}")]
        legs = self._approach_legs(at, self._last_pose) if state == FOLLOW_HERD else []
        if legs:
            self._follow["_legs"] = legs
            self._follow["approach"] = [[round(q[0], 1), round(q[1], 1)] for q in legs]
            return self._goto(t, legs[0]) + say
        self._follow["_dir"] = self._dir_from(at, self._last_pose)
        return self._goto(t, self.standoff(at, self._last_pose)) + say

    # ---- come to the stand-off point without passing over the herd -----------------------------
    def _now_speed(self) -> float:
        tr = self._track
        if len(tr) < 2 or tr[-1][0] - tr[0][0] < 0.9:
            return self.cfg.vehicle.cruise_speed_mps
        a = [q for q in tr if tr[-1][0] - q[0] <= 3.0][0]
        b = tr[-1]
        return math.hypot(b[1] - a[1], b[2] - a[2]) / max(1e-3, b[0] - a[0])

    @staticmethod
    def _seg_dist(p, q, c) -> float:
        """Distance from c to the segment p-q."""
        vx, vy = q[0] - p[0], q[1] - p[1]
        L2 = vx * vx + vy * vy
        s = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((c[0] - p[0]) * vx + (c[1] - p[1]) * vy) / L2))
        return math.hypot(p[0] + s * vx - c[0], p[1] + s * vy - c[1])

    def _approach_legs(self, at, pose) -> list[tuple[float, float]]:
        """Set-up points before the stand-off point, or [] to fly straight to it. (simulated flight 7): the tilted camera
        first sees a herd 47-102 m ahead at ~22 m/s, inside ArduPlane's VTOL stopping distance (v^2 / 2 Q_TRANS_DECEL
        + 10 m, ~130 m), so the drone braked over the herd and came back. Now, when it cannot stop in time on a line
        that keeps clear of the herd: a set-up point approach_lead_m before the stand-off point (on the downwind side
        when the wind matters, else on the drone's side), reached on a way that keeps approach_clear_m from the herd
        (a point to the side first if needed), then a straight stop at the stand-off point."""
        bh = self.cfg.behaviour
        D = self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))
        if pose is None or D < 0.5:
            return []
        side = self._wind_side()
        if side is not None:
            a = math.radians(side)
            u = (-math.sin(a), -math.cos(a))                # the way in: from the downwind side toward the herd
        else:
            u = self._dir_from(at, pose)
        p = (at[0] - D * u[0], at[1] - D * u[1])
        v = self._now_speed()
        stop = v * v / (2.0 * bh.approach_decel_mss) + 30.0
        dp = math.hypot(p[0] - pose[0], p[1] - pose[1])
        h = self._heading_unit()
        lined = v < 6.0 or (dp > 1.0 and (h is None or
                            (h[0] * (p[0] - pose[0]) + h[1] * (p[1] - pose[1])) / dp > math.cos(math.radians(25.0))))
        # (simulated flight 12: the candidate pass stopped at the stand-off point, then the follow flew a 300 m set-up
        # loop because it was "closer than its stopping distance", and the herd ran off meanwhile): slow (VTOL) = it
        # can stop anywhere, so straight in when the way keeps clear of the herd
        if (dp >= stop or v < 6.0) and lined and self._seg_dist(pose, p, at) >= 0.8 * D:
            return []
        s = (p[0] - bh.approach_lead_m * u[0], p[1] - bh.approach_lead_m * u[1])
        legs = [s]
        now = math.hypot(pose[0] - at[0], pose[1] - at[1])
        if self._seg_dist(pose, s, at) < min(bh.approach_clear_m, now) - 1.0:     # the way would pass nearer
            w = (pose[0] - at[0], pose[1] - at[1])
            left = (u[0] * w[1] - u[1] * w[0]) >= 0
            n = (-u[1], u[0]) if left else (u[1], -u[0])
            r = bh.approach_clear_m + 50.0
            legs = [(at[0] + r * n[0], at[1] + r * n[1]), s]
        if not all(self.is_safe(*q) for q in legs):
            return []
        return legs

    def _approach_step(self, t, pose, f) -> list[Command]:
        bh = self.cfg.behaviour
        tgt = f["_legs"][0]
        if math.hypot(pose[0] - tgt[0], pose[1] - tgt[1]) > bh.approach_switch_m:
            return []
        f["_legs"].pop(0)
        if f["_legs"]:
            return self._goto(t, f["_legs"][0])
        # the straight stop at the stand-off point, on the line from the set-up point (the herd was out of view)
        f["_last_seen"] = max(f["_last_seen"], t)
        c = f["_center"]
        f["_aim"] = c
        f["_dir"] = self._dir_from(c, pose)
        return self._goto(t, self.standoff(c, pose))

    @staticmethod
    def _dir_from(at, pose) -> tuple[float, float]:
        if pose is None:
            return 0.0, 1.0
        ux, uy = at[0] - pose[0], at[1] - pose[1]
        n = math.hypot(ux, uy)
        return (ux / n, uy / n) if n > 1e-6 else (0.0, 1.0)

    def _go_on(self, t, pose, center, max_s, lost_s, budget_left=None) -> list[Command]:
        """Hover over center; a new hover point only when center moved more than hover_move_m."""
        f = self._follow
        f["spent_s"] = round(self.follow_spent_s - f["_start_spent"], 1)
        if t - f["_last_seen"] > lost_s:
            return self._resume(t, "lost")
        if max_s is not None and f["spent_s"] >= max_s:
            return self._resume(t, "time")
        if budget_left is not None and budget_left <= 0:
            return self._resume(t, "budget")
        f["_center"] = center
        bh = self.cfg.behaviour
        aim = f.get("_aim")
        if aim is None or math.hypot(center[0] - aim[0], center[1] - aim[1]) > bh.hover_move_m:
            p = self.standoff(center, pose)
            if not (self.is_safe(*center) and self.is_safe(*p)):
                return self._resume(t, "unsafe target")
            f["moves"] += 1
            f["_aim"] = center
            if f.get("_phase", "approach") == "approach" or self._target is None or not self._tilted():
                return self._goto(t, p, f.get("_hold_alt"))
            f["_goal"] = p                                  # Watching: in steps of hover_step_m (below)
        # Keep the herd in the middle of the picture: the drone stays observe_alt*tan(tilt)
        # from the centre on its side, so a herd that walks under it makes it back off and one that walks away is
        # followed; each move at most hover_step_m (ArduPlane flies it in QPOS_POSITION2, the yaw stick holds the nose)
        g = f.get("_goal")
        tg = self._target
        if g is not None and tg is not None and f.get("_phase", "approach") != "approach":
            if math.hypot(g[0] - tg[0], g[1] - tg[1]) < 0.5:
                f["_goal"] = None
            elif math.hypot(pose[0] - tg[0], pose[1] - tg[1]) <= 4.0:
                dg = math.hypot(g[0] - pose[0], g[1] - pose[1])
                k = min(1.0, bh.hover_step_m / max(dg, 1e-6))
                q = (pose[0] + k * (g[0] - pose[0]), pose[1] + k * (g[1] - pose[1]))
                if k >= 1.0:
                    f["_goal"] = None
                return self._goto(t, q, f.get("_hold_alt"))
        return []

    def standoff(self, center, pose) -> tuple[float, float]:
        """Hover point for watching center. A camera tilted forward by tilt_deg sees the ground
        observe_alt * tan(tilt) ahead of the drone, so the drone stops that far short of the target, on the line it
        comes from, and arrives with its nose (and the camera) toward it. Nadir camera: over the target."""
        d = self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))
        if d < 0.5:
            return center
        f = self._follow or {}
        if pose is not None and math.hypot(center[0] - pose[0], center[1] - pose[1]) > d + self.cfg.behaviour.hover_move_m:
            ux, uy = center[0] - pose[0], center[1] - pose[1]
        else:                                             # already close: keep the side it watches from
            ux, uy = f.get("_dir", (0.0, 1.0))
        n = math.hypot(ux, uy) or 1.0
        ux, uy = ux / n, uy / n
        side = self._wind_side()
        if side is not None:
            # SITL: hovering with the tail into the wind, the quadplane cannot hold (it drifted downwind 1.3 m/s
            # in 4 m/s and lost the herd); so watch from the downwind side, nose (camera) into the wind +- wind_side_deg
            a = math.degrees(math.atan2(-ux, -uy)) % 360.0                 # where the drone is, seen from the centre
            rel = (a - side + 540.0) % 360.0 - 180.0
            w = self.cfg.behaviour.wind_side_deg
            a = math.radians(side + max(-w, min(w, rel)))
            ux, uy = -math.sin(a), -math.cos(a)
        f["_dir"] = (ux, uy)
        return center[0] - d * ux, center[1] - d * uy

    def _wind_side(self) -> float | None:
        """The downwind direction from a herd (deg) when the wind matters for the hover, else None."""
        if self.wind is None or self.wind[1] < self.cfg.behaviour.wind_side_min_mps:
            return None
        return (self.wind[0] + 180.0) % 360.0

    def _go_on_herd(self, t, pose, budget_left) -> list[Command]:
        bh = self.cfg.behaviour
        f = self._follow
        c = f["_center"]
        best = None
        for h in self.herds(t, 1):
            d = math.hypot(h.x - c[0], h.y - c[1])
            if d <= max(bh.herd_link_m * 3, 300.0) and (best is None or d < best[0]):
                best = (d, h)
        if best is not None:
            f["_last_seen"] = best[1].last_t
            c = (best[1].x, best[1].y)
            f["_spread"] = max(f.get("_spread", 0.0), self._spread(t, best[1]))
        phase = f.setdefault("_phase", "approach")
        bc = self._box_centre(f, t) if phase in ("hover", "arc", "survey") else None
        if bc is not None and (best is None or t - best[1].last_t > 2.0):
            c = bc                                   # No tracked id in view, the boxes are: follow them
            f["_last_seen"] = t
        f["_center"] = c
        f["spent_s"] = round(self.follow_spent_s - f["_start_spent"], 1)
        important = self._important(c)
        max_s = bh.follow_herd_important_s if important else bh.follow_herd_max_s
        if phase in ("spin_go", "spin"):
            return self._go_on_spin(t, pose, f)
        if phase == "approach" and f.get("_legs"):
            if budget_left <= 0:
                return self._resume(t, "budget")
            return self._approach_step(t, pose, f)       # the herd is out of view on the way round: not "lost"
        # a run that starts within disturb_window_s of arriving is seen leaving the picture up to 8 s later
        if phase in ("hover", "arc", "survey") and t - f.get("_arrive_t", t) <= bh.disturb_window_s + 8.0:
            v = self._box_run(t, pose, f)
            if v is not None:
                h = best[1] if best is not None else Herd(c[0], c[1], f.get("n") or 1, t, (), f.get("_species"))
                return self._react(t, pose, f, h, 2, v, 0.0, v, False, by="boxes")
        if phase != "approach" and best is not None:
            r = self._disturbance(t, pose, f, best[1])
            if r is not None:
                return r
        # the end of the watch: lost or time -> the 360 deg spin (if allowed), then the route
        ended = ("lost" if t - f["_last_seen"] > bh.herd_lost_s else
                 "time" if f["spent_s"] >= max_s and phase == "hover" else
                 "budget" if budget_left <= 0 else None)
        if ended == "time" and phase != "hover":
            ended = None
        if ended is not None:
            return self._start_spin(t, pose, f, ended, important)
        if phase == "approach":
            out = self._go_on(t, pose, c, None, bh.herd_lost_s, budget_left)
            if out or self.state != FOLLOW_HERD or not self.hovering(pose) or self._speed(t) > bh.arrive_speed_mps:
                return out
            return self._after_approach(t, pose, f)
        if phase == "survey":
            return self._next_point(t, pose, f, "survey")
        if phase == "arc":
            return self._next_point(t, pose, f, "arc")
        if f.get("look") and t >= f.get("_look_until", math.inf):
            bx = self._box_herd(f)
            n = max(best[1].n if best is not None else 0, bx.n if bx is not None else 0,
                    self._place_count(f.get("_boxes", [])))
            f["look"] = False
            f["counted"] = n
            if n >= bh.herd_min_animals:
                f["n"] = n
                f["why"] = f"herd of {n} (counted in the hover)"
                if f.get("_cand") is not None:
                    f["_cand"]["result"] = f"herd of {n} (counted in the hover)"
                return [Command("say", text=f"HIMA HERD COUNT {n} @{t:.0f}")] + self._after_approach(t, pose, f)
            if f.get("_cand") is not None:
                f["_cand"]["result"] = "alone (counted in the hover)"
            h = best[1] if best is not None else Herd(c[0], c[1], 1, t, (), f.get("_species"))
            if not h.species and not h.ids:
                h.species = f.get("_species")
            out = self._add_watch(t, h)
            return out + self._resume(t, "alone")
        # (simulated flight 10: the nose was held 6-9 deg off on a herd centre of two tracked ids): the nose on the boxes
        return self._go_on(t, pose, c, None, bh.herd_lost_s, budget_left) + self._face(pose, bc or c, f)

    def _face(self, pose, c, f) -> list[Command]:
        """In the hover the nose (the camera) is kept on the herd centre; a new heading only when it moved > 5 deg."""
        if self.cfg.camera.tilt_deg < 1.0 or math.hypot(c[0] - pose[0], c[1] - pose[1]) < 5.0:
            return []                                     # a nadir camera sees the herd whatever the nose does
        yaw = math.degrees(math.atan2(c[0] - pose[0], c[1] - pose[1])) % 360.0
        last = f.get("_yaw")
        if last is not None and abs((yaw - last + 180) % 360 - 180) <= 5.0:
            return []
        f["_yaw"] = yaw
        return [Command("yaw", alt=round(yaw, 1))]

    def _speed(self, t) -> float:
        """Ground speed from the last 1.5 s of positions: the path flown, not start to end, so passing through the
        point and back is not 'stopped' (inf when not known yet)."""
        tr = [q for q in self._track if t - q[0] <= 1.5]
        if len(tr) < 2 or tr[-1][0] - tr[0][0] < 0.9:
            return math.inf
        path = sum(math.hypot(q[1] - o[1], q[2] - o[2]) for o, q in zip(tr, tr[1:]))
        return path / (tr[-1][0] - tr[0][0])

    # ---- disturbance ---------------------------------------------------------------------------------
    def _box_centre(self, f, t, s: float = 3.0) -> tuple[float, float] | None:
        """The mean of the followed herd's sure boxes of the last s seconds (>= 2 boxes), with or without ids."""
        q = [b for b in f.get("_bx", []) if t - b[0] <= s]
        if len(q) < 2:
            return None
        return sum(b[1] for b in q) / len(q), sum(b[2] for b in q) / len(q)

    def _far_edge_m(self, agl: float) -> float:
        """Ground distance ahead of the drone of the top edge of the tilted picture."""
        cam = self.cfg.camera
        vh = math.degrees(math.atan(math.tan(math.radians(cam.hfov_deg / 2)) * cam.height_px / cam.width_px))
        return agl * math.tan(math.radians(min(85.0, cam.tilt_deg + vh)))

    def _box_run(self, t, pose, f) -> float | None:
        """(simulated flight 10: the herd ran off 9 s after the drone stopped; the tracker gave its boxes no id; it was in
        the picture ~4 s more and left it by the top edge, its boxes moving away ~2 m/s on the ground, the ground
        distance under-read at the top of the picture): from the herd's boxes (ids or not), the speed away from the
        drone between 3-7 s and the last 2 s before the last box. Running off = (a) >= disturb_fast_mps and >= 15 m,
        or (b) >= disturb_walk_mps away and then gone from the top of the picture (last boxes >= 0.9 of its far edge,
        none for >= 2.5 s) while the drone holds (< 3 m/s) with its nose within 20 deg of where it was last seen."""
        bh = self.cfg.behaviour
        bx = f.get("_bx") or []
        if len(bx) < 5:
            return None
        tl = bx[-1][0]
        if t - tl > 8.0:
            return None
        late = [b for b in bx if tl - b[0] <= 2.0]
        early = [b for b in bx if 3.0 <= tl - b[0] <= 7.0]
        if len(late) < 2 or len(early) < 3:
            return None
        ex, ey = sum(b[1] for b in early) / len(early), sum(b[2] for b in early) / len(early)
        lx, ly = sum(b[1] for b in late) / len(late), sum(b[2] for b in late) / len(late)
        dt = sum(b[0] for b in late) / len(late) - sum(b[0] for b in early) / len(early)
        ux, uy = ex - pose[0], ey - pose[1]
        n = math.hypot(ux, uy)
        if n < 1.0 or dt <= 0.5:
            return None
        disp = ((lx - ex) * ux + (ly - ey) * uy) / n
        v = disp / dt
        if disp >= 15.0 and v >= bh.disturb_fast_mps:
            return v
        far = max((b[4] for b in late if b[4] is not None), default=0.0)
        if t - tl < 2.5 or v < bh.disturb_walk_mps or disp < 5.0 or far < 0.9 * self._far_edge_m(pose[2]):
            return None
        yaw = f.get("_yaw")
        brg = math.degrees(math.atan2(lx - pose[0], ly - pose[1])) % 360.0
        if yaw is None or abs((brg - yaw + 180.0) % 360.0 - 180.0) > 20.0 or self._speed(t) > 3.0:
            return None
        return max(v, bh.disturb_fast_mps)          # out of the picture faster than it could be measured

    def _disturbance(self, t, pose, f, h: Herd) -> list[Command] | None:
        bh = self.cfg.behaviour
        f.setdefault("_arrive_t", t)
        hist = f.setdefault("_ctr", [])
        sv = self._spread_seen(t, h)
        hist.append((t, h.x, h.y, None if sv is None else sv[0], 0 if sv is None else sv[1]))
        f["_ctr"] = hist = [q for q in hist if t - q[0] <= 10.0]
        run = self._running_off(t, pose, h)
        if run is not None and t - f["_arrive_t"] <= bh.disturb_window_s:
            return self._react(t, pose, f, h, 2, run, 0.0, run, False)
        if len(hist) < 2 or hist[-1][0] - hist[0][0] < 5.0:     # over >= 5 s: the ground position noise is ~3 m
            return None
        t0 = hist[0][0]
        # The centre's speed from the mean of the first and the last 2 s (one jumpy frame is not a walk)
        e = [q for q in hist if q[0] - t0 <= 2.0]
        lt = [q for q in hist if hist[-1][0] - q[0] <= 2.0]
        te, tl = sum(q[0] for q in e) / len(e), sum(q[0] for q in lt) / len(lt)
        dt = max(tl - te, 1e-3)
        vx = (sum(q[1] for q in lt) / len(lt) - sum(q[1] for q in e) / len(e)) / dt
        vy = (sum(q[2] for q in lt) / len(lt) - sum(q[2] for q in e) / len(e)) / dt
        wv = self._walk_velocity(t, h)
        if wv is not None:     # the animals' own moves; the centre (only for running off) when < 2 are tracked through
            vx, vy = wv
        herd_v = math.hypot(vx, vy)
        drone_v = 0.0
        # the drone's own GPS speed while it holds the herd in view: only in the hover (arc / survey / spin motion is
        # planned), over the last >= 5 s. The drone now steps after the herd to keep it in the middle of the
        # picture, so its speed counts only for running off (level 2, a herd faster than the drone leaves the picture);
        # walking off (level 1) is the herd centre's own speed (flight 9: a re-centring step read as "walks off")
        tr = [q for q in self._track if q[0] >= max(f.get("_hover_since", math.inf), t - 6.0)]
        if f.get("_phase") == "hover" and len(tr) >= 2 and tr[-1][0] - tr[0][0] >= 5.0:
            a, b = tr[0], tr[-1]
            drone_v = math.hypot(b[1] - a[1], b[2] - a[2]) / (b[0] - a[0])
        v = max(herd_v, drone_v)
        ax, ay = h.x - pose[0], h.y - pose[1]
        away = (vx * ax + vy * ay) > 0 if herd_v > 0.1 else True
        # (simulated flights 3, 5, 6: "bunched" on grazing herds): the spread is now the median distance of the animals
        # seen in the last 1.5 s from their own centre (not the largest distance of every id still remembered: a
        # re-tracked animal had two ids, and when the old one expired the herd "shrank"). Bunching needs >= 3 animals
        # seen at the start and the end of the window, no fewer seen at the end, and must hold 3 s in a row
        se = [q for q in e if q[3] is not None]
        sl = [q for q in lt if q[3] is not None]
        bunched = False
        if se and sl:
            s0 = sorted(q[3] for q in se)[len(se) // 2]
            s1 = sorted(q[3] for q in sl)[len(sl) // 2]
            n0, n1 = max(q[4] for q in se), min(q[4] for q in sl)
            bunched = s0 > 4.0 and n1 >= n0 and s1 < (1 - bh.bunch_frac) * s0
        f["_bunch_s"] = (f.get("_bunch_s") or t) if bunched else None
        bunched = bunched and t - f["_bunch_s"] >= 3.0
        early = t - f["_arrive_t"] <= bh.disturb_window_s
        level = 2 if (v > bh.disturb_fast_mps and away and early) else             1 if ((wv is not None and herd_v > bh.disturb_walk_mps and away) or bunched) else 0
        if level == 0 or (level == 1 and f.get("_level1")):
            return None
        return self._react(t, pose, f, h, level, herd_v, drone_v, v if level == 2 else herd_v, bunched)

    def _react(self, t, pose, f, h: Herd, level, herd_v, drone_v, v, bunched, by="tracks") -> list[Command]:
        bh = self.cfg.behaviour
        ax, ay = h.x - pose[0], h.y - pose[1]
        bsp = [q[5] for q in f.get("_bx", []) if len(q) > 5 and q[5]]
        sp = (self.animals.get(h.ids[0], (0, 0, 0, "?"))[3] if h.ids else
              h.species or f.get("_species") or (max(set(bsp), key=bsp.count) if bsp else "?"))
        rec = {"t": round(t, 1), "level": level, "speed_mps": round(v, 2),
               "herd_mps": round(herd_v, 2), "drone_mps": round(drone_v, 2), "bunched": bunched, "species": sp,
               "n": max(h.n, f.get("n") or 0), "agl_m": round(pose[2], 1), "dist_m": round(math.hypot(ax, ay), 1),
               "phase": f.get("_phase"), "by": by}
        self.reactions.append(rec)
        f.setdefault("reactions", []).append(rec)
        if level == 2:
            f["_ctr"] = []
            return [Command("say", text=f"HIMA DISTURB 2 {sp[:12]} @{t:.0f}")] + self._resume(t, "disturbed")
        f["_level1"] = True
        f["_phase"], f["_hover_since"] = "hover", t                                  # stop the arc / survey, hold here, a little higher
        p = self._target or (pose[0], pose[1])
        f["_aim"] = (h.x, h.y)
        alt = min(self.cfg.safety.alt_max_m, self.follow_alt() + bh.disturb_climb_m)
        f["_hold_alt"] = alt
        return [Command("say", text=f"HIMA DISTURB 1 {sp[:12]} @{t:.0f}")] + self._goto(t, p, alt)

    # ---- herd: survey lines, arc, spin -------------------------------------------------------------
    def _spread(self, t, h: Herd) -> float:
        pts = [self.animals[i] for i in h.ids if i in self.animals]
        return max((math.hypot(a[1] - h.x, a[2] - h.y) for a in pts), default=0.0)

    def _spread_seen(self, t, h: Herd) -> tuple[float, int] | None:
        """(median distance from their centre, count) of the herd's animals seen in the last 1.5 s; None if < 3."""
        pts = [self.animals[i] for i in h.ids if i in self.animals and t - self.animals[i][0] <= 1.5]
        if len(pts) < 3:
            return None
        cx, cy = sum(a[1] for a in pts) / len(pts), sum(a[2] for a in pts) / len(pts)
        d = sorted(math.hypot(a[1] - cx, a[2] - cy) for a in pts)
        return d[len(d) // 2], len(pts)

    def _important(self, c) -> bool:
        return any(math.hypot(c[0] - x, c[1] - y) <= self.cfg.behaviour.important_m for x, y in self.important)

    def _after_approach(self, t, pose, f) -> list[Command]:
        bh = self.cfg.behaviour
        d = self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))
        f["_phase"], f["_hover_since"] = "hover", t
        f.setdefault("_arrive_t", t)
        if f.get("look"):
            f["_look_until"] = t + bh.count_look_s
            return []
        if self.strong_wind() or d < 0.5:
            f["plan"] = "hover only (strong wind)" if self.strong_wind() else "hover only (nadir camera)"
            return []
        c = f["_center"]
        if f.get("_spread", 0.0) > bh.big_herd_m:
            lines = self._survey_lines(c, f.get("_spread", 0.0), f["_dir"])
            if lines and all(self.is_safe(*p) for p, _ in lines):
                f["_phase"], f["_pts"], f["plan"] = "survey", lines, f"survey {len(lines) // 2} lines + arc"
                f["survey_lines"] = len(lines) // 2
                return self._point_cmds(t, *lines[0])
        return self._start_arc(t, pose, f)

    def _survey_lines(self, c, spread, u) -> list:
        """(point, yaw) pairs: start and end of each line, skip order, alternating direction. At observe_alt the
        tilted camera sees 47-76 m ahead: a line starts 76 m before the near edge and ends 47 m before the far one."""
        bh = self.cfg.behaviour
        h = self.cfg.vehicle.observe_alt_m
        cam = self.cfg.camera
        hv = math.atan(math.tan(math.radians(cam.hfov_deg) / 2) * cam.height_px / cam.width_px)   # half vertical field
        t = math.radians(self.cfg.camera.tilt_deg)
        near, far = h * math.tan(t - hv), h * math.tan(t + hv)
        v = (-u[1], u[0])
        n = max(2, int(math.ceil(2 * spread / bh.survey_spacing_m)) + 1)
        offs = [(k - (n - 1) / 2) * bh.survey_spacing_m for k in range(n)]
        order = list(range(0, n, 2)) + list(range(1, n, 2))
        out = []
        for j, k in enumerate(order):
            s = 1.0 if j % 2 == 0 else -1.0
            dx, dy = s * u[0], s * u[1]
            ox, oy = c[0] + offs[k] * v[0], c[1] + offs[k] * v[1]
            a = (ox - (spread + far) * dx, oy - (spread + far) * dy)
            b = (ox + (spread - near) * dx, oy + (spread - near) * dy)
            yaw = math.degrees(math.atan2(dx, dy)) % 360.0
            out += [(a, yaw), (b, yaw)]
        return out

    def _start_arc(self, t, pose, f) -> list[Command]:
        bh = self.cfg.behaviour
        c = f["_center"]
        # SITL: an arc on the far side meant a 120 m hop flown as a plane (and overshot to 200 m). The arc now
        # starts where the drone is and turns toward the downwind side (where the hover ends, nose into the wind)
        now = math.degrees(math.atan2(pose[0] - c[0], pose[1] - c[1])) % 360.0
        sign, span = 1.0, bh.arc_deg
        side = self._wind_side()
        if side is not None:
            # in wind the arc stays on the downwind side (nose into the wind +- wind_side_deg): from where the drone
            # is (the stand-off point is already there) to the far end of that side
            rel = max(-bh.wind_side_deg, min(bh.wind_side_deg, (now - side + 540.0) % 360.0 - 180.0))
            now = (side + rel) % 360.0
            sign = -1.0 if rel >= 0 else 1.0
            span = min(bh.arc_deg, bh.wind_side_deg + abs(rel))
        if span < bh.arc_step_deg / 2:
            f["_phase"], f["_hover_since"] = "hover", t
            return []
        n = max(1, int(round(span / bh.arc_step_deg)))
        angs = [(now + sign * k * span / n) % 360.0 for k in range(n + 1)]
        d = self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))
        pts = [self._arc_point(c, a, d) for a in angs]
        if not all(self.is_safe(*p) for p, _ in pts):
            f["plan"] = f.get("plan", "") + " (arc unsafe: hover)"
            f["_phase"], f["_hover_since"] = "hover", t
            return []
        f["_phase"], f["_angs"], f["_pts"] = "arc", angs, pts
        f.setdefault("plan", "arc")
        f["arc"] = [round(angs[0], 1), round(angs[-1], 1)]
        f["_yaw"] = pts[0][1]
        return self._point_cmds(t, *pts[0])

    @staticmethod
    def _arc_point(c, ang_deg, d):
        a = math.radians(ang_deg)
        return (c[0] + d * math.sin(a), c[1] + d * math.cos(a)), (ang_deg + 180.0) % 360.0

    def _point_cmds(self, t, p, yaw, alt=None) -> list[Command]:
        return self._goto(t, p, alt) + [Command("yaw", alt=round(yaw, 1))]

    def _next_point(self, t, pose, f, phase) -> list[Command]:
        bh = self.cfg.behaviour
        if math.hypot(pose[0] - self._target[0], pose[1] - self._target[1]) > bh.arc_switch_m:
            return []
        if phase == "arc" and bh.arc_dwell_s > 0:
            # SITL: while the drone moves, ArduPlane turns the nose to the direction of travel and the yaw stick
            # loses; so stop at each arc point, let the stick turn the nose onto the herd, then go on
            if self._speed(t) > bh.arrive_speed_mps:
                return []
            if f.get("_dwell") is None:
                f["_dwell"] = t + bh.arc_dwell_s
            if t < f["_dwell"]:
                return []
            f["_dwell"] = None
        f["_pts"].pop(0)
        if phase == "arc":
            f["_angs"].pop(0)
        if not f["_pts"]:
            if phase == "survey":
                return self._start_arc(t, pose, f)
            f["_phase"], f["_hover_since"] = "hover", t                               # watch from the last arc point, same side
            c = f["_center"]
            f["_aim"] = c
            ux, uy = c[0] - self._target[0], c[1] - self._target[1]
            n = math.hypot(ux, uy) or 1.0
            f["_dir"] = (ux / n, uy / n)
            return []
        if phase == "arc":                                      # re-centre on the latest centre (the Arduino idea)
            d = self.cfg.vehicle.observe_alt_m * math.tan(math.radians(self.cfg.camera.tilt_deg))
            p, yaw = self._arc_point(f["_center"], f["_angs"][0], d)
            if not self.is_safe(*p):
                f["_phase"], f["_hover_since"] = "hover", t
                return []
            f["_pts"][0] = (p, yaw)
        return self._point_cmds(t, *f["_pts"][0])

    def _start_spin(self, t, pose, f, why, important) -> list[Command]:
        bh = self.cfg.behaviour
        # Never over the herd: the spin is made where the drone watched from (the stand-off
        # point, observe_alt*tan(tilt) from the centre), climbing there, not over the herd's centre
        c = (pose[0], pose[1]) if self._target is None else self._target
        if not bh.spin_after_herd or why == "budget" or self.strong_wind() or not self.is_safe(*c):
            return self._resume(t, why)
        alt = bh.spin_alt_important_m if important else bh.spin_alt_m
        f["_phase"], f["_why"], f["_spin_alt"], f["_spin"] = "spin_go", why, alt, None
        f["spin_alt_m"] = alt
        f["spin_at"] = [round(c[0], 1), round(c[1], 1)]
        return self._goto(t, c, alt) + [Command("yaw")]          # the stick back

    def _go_on_spin(self, t, pose, f) -> list[Command]:
        bh = self.cfg.behaviour
        if f["_phase"] == "spin_go":
            near = math.hypot(pose[0] - self._target[0], pose[1] - self._target[1]) <= bh.hover_arrive_m
            if near and pose[2] >= f["_spin_alt"] - 5.0:
                # one steady 360 deg turn with the yaw stick, then on with the route
                f["_phase"], f["_spin"] = "spin", {"t0": t}
                self.spun = False
                return [Command("spin")]
            elif t - f["_last_seen"] > bh.herd_lost_s + 120.0:     # cannot get there: give up the spin
                return self._resume(t, f["_why"])
            else:
                return []
        sp = f["_spin"]
        if self.spun or t - sp["t0"] >= bh.spin_max_s:
            f["spin"] = "done" if self.spun else "time"
            f["spin_s"] = round(t - sp["t0"], 1)
            return [Command("yaw")] + self._resume(t, f["_why"])
        return []

    def see_spin_done(self) -> None:
        """The executor counted the heading through 360 deg."""
        self.spun = True

    def _go_on_vehicle(self, t, pose) -> list[Command]:
        bh = self.cfg.behaviour
        f = self._follow
        c = f["_center"]
        # the herd's last known place: hovering over the vehicle, the herd (up to 200 m away) is out of the camera,
        # so it drops out of memory while it is still there (seen in SITL)
        hs = [h for h in self.herds(t, bh.vehicle_herd_min_animals)
              if math.hypot(h.x - c[0], h.y - c[1]) <= bh.vehicle_leave_m]
        if hs:
            h = min(hs, key=lambda h: math.hypot(h.x - c[0], h.y - c[1]))
            f["_herd"] = (h.x, h.y)
        near = [v for v in self.vehicles if v.owner is None and math.hypot(v.x - c[0], v.y - c[1]) <= 300.0]
        if near:
            v = max(near, key=lambda v: v.t)
            f["_last_seen"] = v.t
            # its speed from an earlier sighting 1 to 8 s before (a parked vehicle: 0)
            older = [u for u in near if 1.0 <= v.t - u.t <= 8.0]
            vel = (0.0, 0.0)
            if older:
                u = min(older, key=lambda u: abs(v.t - u.t - 3.0))     # about 3 s: less ground noise
                dt_ = v.t - u.t
                vel = ((v.x - u.x) / dt_, (v.y - u.y) / dt_)
                sp = math.hypot(*vel)
                vel = (0.0, 0.0) if sp < VEH_STILL_MPS else tuple(x * min(1.0, VEH_MAX_MPS / sp) for x in vel)
            f["_vel"], f["_seen_at"] = vel, (v.t, v.x, v.y)
            herd = f.get("_herd")
            far = herd is None or math.hypot(herd[0] - v.x, herd[1] - v.y) > bh.vehicle_leave_m
            if not far:
                f["_far_since"] = None
            elif f["_far_since"] is None:
                f["_far_since"] = t
            if far and t - f["_far_since"] >= bh.vehicle_leave_s:
                return self._resume(t, "vehicle left the herd")
        if f.get("_seen_at") is not None:
            # hover ahead of a moving vehicle; out of the picture: on where it was going, for VEH_PREDICT_S
            st, sx, sy = f["_seen_at"]
            lead = min(t - st, VEH_PREDICT_S) + bh.vehicle_lead_s
            c = (sx + f["_vel"][0] * lead, sy + f["_vel"][1] * lead)
        return self._go_on(t, pose, c, None, bh.vehicle_lost_s)

    def herd_places(self, t) -> list[tuple[float, float, float]]:
        """(x, y, allowed vehicle distance) of every herd to guard: the ones in view now (vehicle_near_herd_m),
        the ones followed or seen earlier this flight (+veh_memory_grow_m per veh_memory_grow_s since), and today's
        earlier flights from the history (vehicle_near_herd_m: their time of day is not kept)."""
        bh = self.cfg.behaviour
        out = [(h.x, h.y, bh.vehicle_near_herd_m) for h in self.herds(t, bh.vehicle_herd_min_animals)]
        for x, y, te in self.visited:
            age = t - te
            if 0 <= age <= bh.veh_memory_max_s:
                out.append((x, y, bh.vehicle_near_herd_m + bh.veh_memory_grow_m * age / bh.veh_memory_grow_s))
        out += [(x, y, bh.vehicle_near_herd_m) for x, y in self.past_herds]
        return out

    def _veh_velocity(self, v: Vehicle) -> tuple[float, float]:
        older = [u for u in self.vehicles if u is not v and 1.0 <= v.t - u.t <= 8.0
                 and math.hypot(u.x - v.x, u.y - v.y) <= VEH_MAX_MPS * (v.t - u.t)]
        if not older:
            return 0.0, 0.0
        u = min(older, key=lambda u: abs(v.t - u.t - 3.0))
        dt_ = v.t - u.t
        vel = ((v.x - u.x) / dt_, (v.y - u.y) / dt_)
        sp = math.hypot(*vel)
        return (0.0, 0.0) if sp < VEH_STILL_MPS else tuple(x * min(1.0, VEH_MAX_MPS / sp) for x in vel)

    def _vehicle_near_herd(self, t) -> tuple[Vehicle | None, float]:
        """The vehicle to act on (an unknown one first, then the newest) and its distance to the nearest herd.
        Herds remembered from earlier, and where a moving vehicle will be in vehicle_predict_s, count too."""
        bh = self.cfg.behaviour
        places = self.herd_places(t)
        best, best_d = None, math.inf
        for v in self.vehicles:
            if t - v.t > bh.vehicle_lost_s:
                continue
            if v.owner is None and self._near_visit(t, v.x, v.y, self.visited_veh):
                continue                                  # followed it already (SITL: it restarted at once)
            vel = self._veh_velocity(v)
            ahead = (v.x + vel[0] * bh.vehicle_predict_s, v.y + vel[1] * bh.vehicle_predict_s)
            d = math.inf
            for x, y, allowed in places:
                dn = math.hypot(v.x - x, v.y - y)
                da = math.hypot(ahead[0] - x, ahead[1] - y)
                if min(dn, da) <= allowed:
                    d = min(d, dn)
            if d < math.inf and (best is None or (v.owner is None, v.t) > (best.owner is None, best.t)):
                best, best_d = v, d
        return best, best_d

    def _visited(self, t, h: Herd) -> bool:
        return self._near_visit(t, h.x, h.y, self.visited)

    def _near_visit(self, t, px, py, visits) -> bool:
        bh = self.cfg.behaviour
        return any(t - te <= bh.herd_revisit_s and math.hypot(px - x, py - y) <= bh.herd_revisit_m
                   for x, y, te in visits)

    def _resume(self, t, why) -> list[Command]:
        self._end_follow(t, why)
        return self._to_route(t, why)

    def _end_follow(self, t, why) -> None:
        f = self._follow
        if f is None:
            return
        f["end_t"] = round(t, 1)
        f["end_why"] = why
        f["spent_s"] = round(self.follow_spent_s - f["_start_spent"], 1)
        f["hover_s"] = round(f["_hover_s"], 1)
        (self.visited if f["kind"] == FOLLOW_HERD else self.visited_veh).append((f["_center"][0], f["_center"][1], t))
        self.follows.append({k: v for k, v in f.items() if not k.startswith("_")})
        self._follow = None
        self._target = None

    # ---- commands ------------------------------------------------------------------------------------
    def _mode(self, t, mode) -> list[Command]:
        self._expect, self._expect_since = mode, t
        return [Command("mode", mode=mode)]

    def _goto(self, t, p, alt: float | None = None) -> list[Command]:
        self._target = p
        self._expect, self._expect_since = "GUIDED", t
        return [Command("goto", x=p[0], y=p[1], alt=self.follow_alt() if alt is None else alt)]

    def follow_alt(self) -> float:
        s = self.cfg.safety
        return min(s.alt_max_m, max(s.observe_min_m, s.alt_min_m, self.cfg.vehicle.observe_alt_m))

    def _to(self, t, state, why) -> None:
        if state != self.state:
            self.log.append((round(t, 1), state, why))
            self.state = state

    def summary(self) -> dict[str, Any]:
        return {"state": self.state, "follow_spent_s": round(self.follow_spent_s, 1),
                "follow_cost_s": round(self.follow_cost_s, 1), "hover_s": round(self.hover_s, 1),
                "herd_budget_s": round(self.budget.herd_s, 1), "follows": self.follows,
                "states": self.log, "animals_seen": len(self.animals), "candidates": self.candidates,
                "watch": self.watch, "reactions": self.reactions,
                "rejoins": self.rejoins}
