"""Keep the search frame rate at [detector].min_search_fps or more ("2.2").

Why: with the camera tilted 45 deg at 80 m the picture covers ground 63-102 m ahead (39 m deep); at 24 m/s ground
speed an animal is in it for about 1.6 s, and the candidate rule needs it in [behaviour].candidate_frames (3) frames.
In SITL one frame per second gave 1-2 frames: no candidate. So the search needs >= 2 frames per second.

The enlargement x2 is what costs time. Before take-off (warm-up) the enlargement is chosen: the largest of
upscale, upscale - step, ..., 1.0 whose measured model time allows min_search_fps (median of `trials` runs on a real
camera frame). In flight the real rate of analysed search frames (everything included: tracker, general model,
autonomy) is watched over window_s; if it stays below min_search_fps the enlargement goes one step down (never up
again in the same flight: no see-saw), and the station is told.
"""
from __future__ import annotations

import statistics
import time
from typing import Any, Callable


def steps(upscale: float, step: float) -> list[float]:
    """upscale, upscale - step, ..., 1.0 (always ends at 1.0)."""
    out, k = [], upscale
    while k > 1.0 + 1e-9:
        out.append(round(k, 3))
        k -= step
    return out + [1.0]


def imgsz_for(width_px: int, k: float) -> int:
    return -(-int(round(width_px * k)) // 32) * 32


class SearchRate:
    def __init__(self, cfg: Any, width_px: int, clock: Callable[[], float] = time.monotonic):
        d = cfg.detector
        self.min_fps = d.min_search_fps
        self.window_s = d.search_fps_window_s
        self.width = width_px
        self.ladder = steps(d.upscale, d.upscale_step) if not d.imgsz else [1.0]
        self.i = 0
        self.clock = clock
        self.picked: dict[str, Any] = {}
        self.changes: list[dict[str, Any]] = []
        self._frames: list[float] = []
        self._since: float | None = None

    @property
    def upscale(self) -> float:
        return self.ladder[self.i]

    @property
    def imgsz(self) -> int:
        return imgsz_for(self.width, self.upscale)

    def pick(self, run: Callable[[int], None], trials: int = 5) -> dict[str, Any]:
        """Before take-off: run(imgsz) is one model call on a real frame. Largest enlargement fast enough."""
        tried = []
        for i, k in enumerate(self.ladder):
            sz = imgsz_for(self.width, k)
            run(sz)                                           # first call of a size is slow (memory, kernels)
            ts = []
            for _ in range(trials):
                t0 = time.perf_counter()
                run(sz)
                ts.append(time.perf_counter() - t0)
            med = statistics.median(ts)
            fps = 1.0 / med if med > 0 else float("inf")
            tried.append({"upscale": k, "imgsz": sz, "model_ms": round(med * 1000, 1), "model_fps": round(fps, 2)})
            self.i = i
            if fps >= self.min_fps:
                break
        self.picked = {"upscale": self.upscale, "imgsz": self.imgsz, "tried": tried,
                       "ok": tried[-1]["model_fps"] >= self.min_fps}
        return self.picked

    def frame(self, searching: bool) -> dict[str, Any] | None:
        """After each analysed frame. Returns a change (the new enlargement) when the search stayed too slow."""
        now = self.clock()
        if not searching:
            self._frames, self._since = [], None             # over a herd: other sizes, other rate
            return None
        self._since = now if self._since is None else self._since
        self._frames = [t for t in self._frames if now - t <= self.window_s] + [now]
        if now - self._since < self.window_s or len(self._frames) < 2:
            return None
        fps = (len(self._frames) - 1) / (self._frames[-1] - self._frames[0])
        if fps >= self.min_fps or self.i >= len(self.ladder) - 1:
            return None
        self.i += 1
        ch = {"fps": round(fps, 2), "upscale": self.upscale, "imgsz": self.imgsz}
        self.changes.append(ch)
        self._frames, self._since = [], None
        return ch

    def summary(self) -> dict[str, Any]:
        return {"min_fps": self.min_fps, "picked": self.picked, "in_flight_changes": self.changes,
                "upscale_now": self.upscale, "imgsz_now": self.imgsz}
