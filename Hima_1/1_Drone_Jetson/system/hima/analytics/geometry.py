"""Pixel <-> ground geometry for a camera looking down, straight (nadir) or pitched forward, over flat ground.

Conventions
-----------
Image:   u to the right, v downward, origin at the top-left pixel corner.
Camera:  offset from the point under the drone, in metres: dx to the image right,
         dy toward the image top ("forward").
World:   local ENU plane: x east, y north (metres).
heading_deg: compass direction the image top points to (0 = north, 90 = east, clockwise).

Camera model: pinhole, focal length f_px = (width / 2) / tan(hfov / 2), square pixels. tilt_deg is the angle of the
optical axis from straight down, toward the image top (0 = nadir; 45 = halfway to the horizon). The drone's own
pitch and roll are not added (level flight; frames with a large roll are a known error).
Assumptions (written to meta.geometry_assumptions): flat_ground, nadir_camera or tilted_camera.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Camera:
    width_px: int
    height_px: int
    hfov_deg: float
    tilt_deg: float = 0.0            # optical axis from straight down, toward the image top

    @classmethod
    def from_meta(cls, cam: dict[str, Any]) -> "Camera":
        return cls(cam["width_px"], cam["height_px"], cam["hfov_deg"], float(cam.get("tilt_deg", 0.0)))

    @property
    def f_px(self) -> float:
        """Focal length in pixels."""
        return (self.width_px / 2.0) / math.tan(math.radians(self.hfov_deg) / 2.0)


@dataclass(frozen=True)
class DronePose:
    x_m: float
    y_m: float
    agl_m: float
    heading_deg: float

    @classmethod
    def from_frame(cls, drone: dict[str, Any]) -> "DronePose":
        return cls(drone["x_m"], drone["y_m"], drone["agl_m"], drone["heading_deg"])


@dataclass(frozen=True)
class GroundPoint:
    x_m: float        # world east
    y_m: float        # world north
    dx_m: float       # camera right offset from the nadir point
    dy_m: float       # camera forward offset from the nadir point
    slant_m: float    # straight-line distance drone -> animal


def footprint_width_m(agl_m: float, hfov_deg: float) -> float:
    """Ground width covered by the image: 2 * agl * tan(hfov / 2)."""
    if not agl_m > 0:
        raise ValueError(f"agl_m must be > 0, got {agl_m}")
    if not 0 < hfov_deg < 180:
        raise ValueError(f"hfov_deg must be in (0, 180), got {hfov_deg}")
    return 2.0 * agl_m * math.tan(math.radians(hfov_deg) / 2.0)


def gsd_m_per_px(agl_m: float, hfov_deg: float, width_px: int) -> float:
    """Ground sampling distance (metres per pixel)."""
    return footprint_width_m(agl_m, hfov_deg) / width_px


def camera_to_world_offset(dx_m: float, dy_m: float, heading_deg: float) -> tuple[float, float]:
    """Rotate a camera offset (right, forward) into world (east, north)."""
    h = math.radians(heading_deg)
    c, s = math.cos(h), math.sin(h)
    return dx_m * c + dy_m * s, -dx_m * s + dy_m * c


def world_to_camera_offset(east_m: float, north_m: float, heading_deg: float) -> tuple[float, float]:
    """Inverse of camera_to_world_offset."""
    h = math.radians(heading_deg)
    c, s = math.cos(h), math.sin(h)
    return east_m * c - north_m * s, east_m * s + north_m * c


def _ray(u: float, v: float, cam: Camera) -> tuple[float, float, float]:
    """Direction of the ray through pixel (u, v): (right, forward, down) in the drone's level frame."""
    a = (u - cam.width_px / 2.0) / cam.f_px                  # right, per unit along the optical axis
    b = (cam.height_px / 2.0 - v) / cam.f_px                 # toward the image top
    t = math.radians(cam.tilt_deg)
    return a, math.sin(t) + b * math.cos(t), math.cos(t) - b * math.sin(t)


def pixel_to_ground(u: float, v: float, cam: Camera, pose: DronePose) -> GroundPoint:
    """Where the ray through pixel (u, v) meets flat ground. A pixel at or above the horizon (tilted camera only)
    is put at the horizon limit, 50 x the height away, so it never lands behind the drone."""
    a, fwd, down = _ray(u, v, cam)
    k = pose.agl_m / max(down, 0.02)
    dx, dy = a * k, fwd * k
    east, north = camera_to_world_offset(dx, dy, pose.heading_deg)
    return GroundPoint(pose.x_m + east, pose.y_m + north, dx, dy,
                       math.sqrt(dx * dx + dy * dy + pose.agl_m * pose.agl_m))


def ground_to_pixel(x_m: float, y_m: float, cam: Camera, pose: DronePose) -> tuple[float, float]:
    """World point -> pixel (u, v). Inverse of pixel_to_ground. A point behind the camera gives a pixel far outside
    the image (callers test the image bounds)."""
    dx, dy = world_to_camera_offset(x_m - pose.x_m, y_m - pose.y_m, pose.heading_deg)
    h = pose.agl_m
    t = math.radians(cam.tilt_deg)
    c, s = math.cos(t), math.sin(t)
    z = dy * s + h * c                                     # along the optical axis
    if z <= 1e-6:
        return -1e9, -1e9
    b = (dy * c - h * s) / z
    return cam.width_px / 2.0 + cam.f_px * dx / z, cam.height_px / 2.0 - cam.f_px * b


def m_per_px_at(u: float, v: float, cam: Camera, pose: DronePose) -> float:
    """Ground metres of one pixel across the image (left-right) at pixel (u, v). Nadir camera: the same everywhere,
    = gsd_m_per_px. Tilted camera: larger toward the image top (further away). Up-down the ground is also
    foreshortened by the viewing angle; an animal's long side is measured with this left-right scale, which is
    exact for an animal lying across the image and the best single value otherwise."""
    a = pixel_to_ground(u - 0.5, v, cam, pose)
    b = pixel_to_ground(u + 0.5, v, cam, pose)
    return math.hypot(b.x_m - a.x_m, b.y_m - a.y_m)
