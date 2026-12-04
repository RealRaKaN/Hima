"""The Jetson's hands on ArduPlane (VTOL quadplane): modes, guided points, uploading the plan, checking the safety
parameters. Only commands from autonomy/behaviour.py come here; the LLM never commands the drone.

MAVLink (common.xml):
  MAV_CMD_DO_SET_MODE (176)      param1 = 1 (custom mode), param2 = ArduPlane mode number
  RC_CHANNELS_OVERRIDE (70)      the nose (and the tilted camera) is turned with the yaw stick: ArduPlane 4.7
                                 refuses MAV_CMD_CONDITION_YAW in GUIDED VTOL (result 3, UNSUPPORTED) and ignores the
                                 yaw of DO_REPOSITION / SET_POSITION_TARGET. Channel RCMAP_YAW only; UINT16_MAX = leave
                                 a channel alone, 0 = give it back to the radio. Accepted only from MAV_GCS_SYSID (the
                                 Jetson, already set for the failsafe); RC_OVERRIDE_TIME ends it if the Jetson stops
  MAV_CMD_DO_REPOSITION (192)    COMMAND_INT, frame GLOBAL_RELATIVE_ALT_INT, param2 = 1 (change to GUIDED),
                                 x / y = lat / lon degE7, z = height above home
  mission protocol               MISSION_COUNT -> MISSION_REQUEST(_INT) -> MISSION_ITEM_INT ... -> MISSION_ACK,
                                 mission type 0 (route) and 1 (fence)

Jetson failure -> home: ArduPilot's own GCS failsafe, with the Jetson as "the GCS": MAV_GCS_SYSID =
the Jetson's system id, FS_GCS_ENABL = 1, FS_LONG_ACTN = 1 (RTL). When the Jetson's HEARTBEAT stops for
FS_LONG_TIMEOUT seconds, ArduPilot returns home by itself, whatever the Jetson asked before. export.safety_params()
lists them; check_params() compares them with the autopilot before arming (this program never writes parameters).
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Callable

from hima.autonomy.behaviour import Command
from hima.autonomy.export import read_waypoints, safety_params  # noqa: F401 - safety_params used by callers
from hima.telemetry.geo import to_latlon
from hima.telemetry.mission import download_items, upload_items

PLANE_MODE_NUM = {"MANUAL": 0, "CIRCLE": 1, "STABILIZE": 2, "FBWA": 5, "FBWB": 6, "CRUISE": 7, "AUTO": 10,
                  "RTL": 11, "LOITER": 12, "TAKEOFF": 13, "GUIDED": 15, "QSTABILIZE": 17, "QHOVER": 18,
                  "QLOITER": 19, "QLAND": 20, "QRTL": 21}
RC_IGNORE = 65535
CMD_DO_SET_MODE = 176
CMD_DO_REPOSITION = 192
FRAME_GLOBAL_RELATIVE_ALT_INT = 6


class Executor:
    def __init__(self, reader: Any, home: tuple[float, float], log: Callable[[str], None] = print):
        self.reader = reader
        self.home = home
        self.log = log
        self.sent: list[dict[str, Any]] = []
        self.yaw_target: float | None = None              # wanted heading (deg); None = the stick is the pilot's
        self.yaw_ch, self.yaw_trim = 4, 1500.0
        self.yaw_gain, self.yaw_min, self.yaw_max, self.yaw_dead = 5.0, 60.0, 250.0, 4.0
        self._overriding = False
        self.spin: dict[str, float] | None = None          # A steady 360 deg turn in progress
        self.spin_us = 150.0
        self.spin_done = False
        self.yaw_log: list[list[float]] = []                # (t, target, heading, pwm), at most 2000

    def setup_yaw(self, cfg: Any) -> dict[str, Any]:
        """Before take-off: which channel is the yaw stick and its centre (read, never written)."""
        bh = cfg.behaviour
        self.yaw_gain, self.yaw_min, self.yaw_max, self.yaw_dead = (bh.yaw_gain_us_per_deg, bh.yaw_min_us,
                                                                    bh.yaw_max_us, bh.yaw_deadband_deg)
        self.spin_us = bh.spin_stick_us
        ch = self.read_param("RCMAP_YAW")
        self.yaw_ch = int(ch) if ch and 1 <= ch <= 8 else 4
        trim = self.read_param(f"RC{self.yaw_ch}_TRIM")
        self.yaw_trim = float(trim) if trim and 900 <= trim <= 2100 else 1500.0
        return {"channel": self.yaw_ch, "trim_us": self.yaw_trim, "read": ch is not None and trim is not None}

    def _target(self) -> tuple[int, int]:
        if self.reader.autopilot is None:
            raise ConnectionError("no autopilot HEARTBEAT")
        return self.reader.autopilot

    def apply(self, t: float, cmds: list[Command]) -> list[str]:
        """Send the mode / guided commands; return the texts to tell the ground station."""
        say = []
        for c in cmds:
            if c.kind == "say":
                say.append(c.text)
                continue
            try:
                if c.kind == "mode":
                    self.release_yaw()
                    self.set_mode(c.mode)
                    self.sent.append({"t": round(t, 1), "mode": c.mode})
                elif c.kind == "goto":
                    lat, lon = to_latlon(c.x, c.y, *self.home)
                    self.goto(lat, lon, c.alt)
                    self.sent.append({"t": round(t, 1), "goto": [round(lat, 7), round(lon, 7), c.alt]})
                elif c.kind == "spin":
                    self.yaw_target, self.spin, self.spin_done = None, {"turned": 0.0, "last": None}, False
                    self.sent.append({"t": round(t, 1), "spin": 360})
                elif c.kind == "yaw":
                    self.spin = None
                    if c.alt is None:
                        self.release_yaw()
                    else:
                        self.yaw_target = float(c.alt) % 360.0
                    self.sent.append({"t": round(t, 1), "yaw": c.alt})
            except Exception as e:                       # noqa: BLE001 - a failed send must not stop the flight
                self.log(f"  autonomy: could not send {c} ({type(e).__name__}: {e})")
                self.sent.append({"t": round(t, 1), "error": f"{c.kind}: {e}"[:200]})
        return say

    def set_mode(self, mode: str) -> None:
        sysid, comp = self._target()
        self.reader.conn.mav.command_long_send(sysid, comp, CMD_DO_SET_MODE, 0, 1, PLANE_MODE_NUM[mode],
                                               0, 0, 0, 0, 0)

    def yaw_step(self, t: float, heading_deg: float | None, mode: str | None) -> int | None:
        """Every analysed frame: turn the nose toward yaw_target with the yaw stick (P control). Returns the PWM sent."""
        if self.spin is not None:
            return self._spin_step(t, heading_deg, mode)
        if self.yaw_target is None:
            return None
        if mode != "GUIDED" or heading_deg is None:
            self.release_yaw()                               # the pilot's or ArduPilot's mode: the stick is theirs
            return None
        err = (self.yaw_target - heading_deg + 540.0) % 360.0 - 180.0
        off = 0.0 if abs(err) <= self.yaw_dead else \
            math.copysign(min(self.yaw_max, max(self.yaw_min, self.yaw_gain * abs(err))), err)
        pwm = int(round(self.yaw_trim + off))
        try:
            self._override(pwm)
            self._overriding = True
        except Exception as e:                               # noqa: BLE001
            self.log(f"  autonomy: yaw stick not sent ({type(e).__name__}: {e})")
            return None
        if len(self.yaw_log) < 2000:
            self.yaw_log.append([round(t, 1), round(self.yaw_target, 1), round(heading_deg, 1), pwm])
        return pwm

    def _spin_step(self, t: float, heading_deg: float | None, mode: str | None) -> int | None:
        """The stick held right until the heading has turned 360 deg (counted frame to frame)."""
        sp = self.spin
        if mode != "GUIDED" or heading_deg is None:
            self.release_yaw()
            return None
        if sp["last"] is not None:
            d = (heading_deg - sp["last"] + 540.0) % 360.0 - 180.0
            sp["turned"] += max(0.0, d)                       # only the turn to the right counts
        sp["last"] = heading_deg
        if sp["turned"] >= 360.0:
            self.release_yaw()
            self.spin_done = True
            return None
        pwm = int(round(self.yaw_trim + self.spin_us))
        try:
            self._override(pwm)
            self._overriding = True
        except Exception as e:                               # noqa: BLE001
            self.log(f"  autonomy: yaw stick not sent ({type(e).__name__}: {e})")
            return None
        if len(self.yaw_log) < 2000:
            self.yaw_log.append([round(t, 1), round(sp["turned"], 1), round(heading_deg, 1), pwm])
        return pwm

    def release_yaw(self) -> None:
        self.yaw_target = None
        self.spin = None
        if self._overriding:
            try:
                self._override(0)                            # 0 = back to the radio
            except Exception:                                # noqa: BLE001 - RC_OVERRIDE_TIME ends it anyway
                pass
            self._overriding = False

    def _override(self, pwm: int) -> None:
        sysid, comp = self._target()
        ch = [RC_IGNORE] * 8
        ch[self.yaw_ch - 1] = pwm
        self.reader.conn.mav.rc_channels_override_send(sysid, comp, *ch)

    def goto(self, lat: float, lon: float, alt_m: float) -> None:
        sysid, comp = self._target()
        self.reader.conn.mav.command_int_send(sysid, comp, FRAME_GLOBAL_RELATIVE_ALT_INT, CMD_DO_REPOSITION, 0, 0,
                                              -1, 1, 0, math.nan, int(round(lat * 1e7)), int(round(lon * 1e7)),
                                              float(alt_m))

    # ---- before take-off --------------------------------------------------------------------------
    def upload(self, items: list[dict[str, float]], mission_type: int, timeout_s: float = 30.0) -> bool:
        """Mission protocol (telemetry/mission.py); other messages still reach the reader."""
        r = self.reader
        return upload_items(r.conn, self._target(), items, mission_type, timeout_s=timeout_s, on_other=r._handle,
                            tick=r.heartbeat)

    def download(self, mission_type: int, timeout_s: float = 30.0) -> list[dict[str, float]] | None:
        """The items the autopilot holds now (the route the station may have changed over the radio)."""
        r = self.reader
        return download_items(r.conn, self._target(), mission_type, timeout_s=timeout_s, on_other=r._handle,
                              tick=r.heartbeat)

    def upload_plan(self, plan_dir: str | Path) -> dict[str, Any]:
        d = Path(plan_dir)
        fence = read_waypoints(d / "fence.waypoints")
        mission = read_waypoints(d / "mission.waypoints")
        ok_f = self.upload(fence, 1)
        ok_m = ok_f and self.upload(mission, 0)
        return {"fence": ok_f, "mission": ok_m, "fence_items": len(fence), "mission_items": len(mission)}

    def read_param(self, name: str, timeout_s: float = 3.0) -> float | None:
        r = self.reader
        sysid, comp = self._target()
        r.conn.mav.param_request_read_send(sysid, comp, name.encode(), -1)
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            m = r.conn.recv_match(blocking=True, timeout=0.5)
            if m is None:
                continue
            if m.get_type() == "PARAM_VALUE" and m.param_id == name:
                return float(m.param_value)
            r._handle(m)
        return None

    def check_params(self, want: dict[str, float]) -> list[str]:
        """Differences between the autopilot and want, as lines ('' list = all as wanted)."""
        bad = []
        for k, v in want.items():
            got = self.read_param(k)
            if got is None:
                bad.append(f"{k}: not read (wanted {v:g})")
            elif abs(got - float(v)) > 1e-3:
                bad.append(f"{k} = {got:g}, wanted {v:g}")
        return bad
