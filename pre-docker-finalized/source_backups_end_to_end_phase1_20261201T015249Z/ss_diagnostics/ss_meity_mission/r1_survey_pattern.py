#!/usr/bin/env python3
"""SS-owned survey pattern planning derived solely from ss_world_geometry."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import ss_world_geometry as wg

MAX_ENDURANCE_S = wg.MAX_ENDURANCE_S
RECOMMENDED_SPEED_MS = wg.RECOMMENDED_SPEED_MS
MAX_HOP_M = wg.MAX_HOP_M
SAFETY_ALTITUDE_M = 15.0


class SurveyPatternError(ValueError):
    pass


def _finite(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise SurveyPatternError(f"{name} must be numeric") from exc
    if not math.isfinite(result):
        raise SurveyPatternError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class SurveyPlan:
    mission_id: str
    task_id: str
    uav_id: int
    attempt: int
    roi_id: str
    geometry_snapshot: dict
    subarea_m: tuple[float, float, float, float]
    waypoints: tuple[tuple[float, float], ...]
    lane_spacing_m: float
    overlap_fraction: float
    altitude_m: float
    speed_ms: float
    route_distance_m: float
    estimated_duration_s: float
    endurance_ok: bool
    return_feasible: dict
    covered_cells: int
    total_cells: int
    unvisited_cells: int
    unvisited_regions: tuple[tuple[float, float], ...]
    claimed_complete_coverage: bool = False

    def summary(self) -> dict:
        return {
            "mission_id": self.mission_id, "task_id": self.task_id,
            "uav_id": self.uav_id, "attempt": self.attempt,
            "waypoint_count": len(self.waypoints),
            "route_distance_m": self.route_distance_m,
            "estimated_duration_s": self.estimated_duration_s,
            "endurance_ok": self.endurance_ok,
            "return_feasible": self.return_feasible["feasible"],
            "coverage": {"covered_cells": self.covered_cells,
                         "total_cells": self.total_cells,
                         "unvisited_cells": self.unvisited_cells,
                         "claimed_complete_coverage": self.claimed_complete_coverage},
        }


class SurveyPatternPlanner:
    """Generate and account for a survey route; never execute it."""

    def __init__(self, geometry: wg.WorldGeometry) -> None:
        geometry.validate()
        self.geometry = geometry

    def validate_frame(self) -> dict:
        if self.geometry.coordinate_frame not in wg.KNOWN_FRAMES:
            raise SurveyPatternError("coordinate frame unsupported")
        if self.geometry.units != "metres":
            raise SurveyPatternError("geometry units must be metres")
        return {"frame": self.geometry.coordinate_frame, "units": self.geometry.units}

    def _resolve_subarea(self, roi_center: tuple[float, float],
                         roi_radius_m: float,
                         subarea: tuple[float, float, float, float] | None
                         ) -> tuple[float, float, float, float]:
        bxmin, bxmax, bymin, bymax = self.geometry.effective_mission_boundary()
        if subarea is None:
            cx, cy = _finite(roi_center[0], "roi_center x"), _finite(roi_center[1], "roi_center y")
            radius = _finite(roi_radius_m, "roi_radius_m")
            if radius <= 0:
                raise SurveyPatternError("roi_radius_m must be positive")
            bounds = (max(bxmin, cx - radius), min(bxmax, cx + radius),
                      max(bymin, cy - radius), min(bymax, cy + radius))
        else:
            if len(subarea) != 4:
                raise SurveyPatternError("subarea must have four coordinates")
            bounds = tuple(_finite(value, "subarea") for value in subarea)
        if bounds[0] >= bounds[1] or bounds[2] >= bounds[3]:
            raise SurveyPatternError("subarea has non-positive extent")
        if (bounds[0] < bxmin or bounds[1] > bxmax
                or bounds[2] < bymin or bounds[3] > bymax):
            raise SurveyPatternError("subarea outside configured world boundary")
        return bounds  # type: ignore[return-value]

    def plan(self, *, mission_id: str, task_id: str, uav_id: int, attempt: int,
             roi_id: str, roi_center: tuple[float, float], roi_radius_m: float,
             geometry_snapshot: dict, lane_spacing_m: float = 20.0,
             overlap_fraction: float = 0.0, altitude_m: float = SAFETY_ALTITUDE_M,
             speed_ms: float = RECOMMENDED_SPEED_MS,
             subarea: tuple[float, float, float, float] | None = None,
             gcs_pose: tuple[float, float] | None = None,
             reserve_fraction: float = wg.DEFAULT_RESERVE_FRACTION,
             arrival_tolerance_m: float = 2.0,
             max_pose_age_s: float = 2.0) -> SurveyPlan:
        self.validate_frame()
        for name, value in (("mission_id", mission_id), ("task_id", task_id),
                            ("roi_id", roi_id)):
            if not isinstance(value, str) or not value:
                raise SurveyPatternError(f"{name} missing")
        if not isinstance(uav_id, int) or uav_id <= 0:
            raise SurveyPatternError("uav_id must be a positive integer")
        if not isinstance(attempt, int) or attempt < 0:
            raise SurveyPatternError("attempt must be non-negative")
        if geometry_snapshot.get("immutable") is not True:
            raise SurveyPatternError("geometry snapshot must be immutable")
        identity = self.geometry.geometry_identity()
        for key in ("world_width_m", "world_height_m", "origin_x_m", "origin_y_m",
                    "coordinate_frame", "geometry_version"):
            if geometry_snapshot.get(key) != identity[key]:
                raise SurveyPatternError(f"geometry snapshot mismatch: {key}")

        spacing = _finite(lane_spacing_m, "lane_spacing_m")
        overlap = _finite(overlap_fraction, "overlap_fraction")
        altitude = _finite(altitude_m, "altitude_m")
        speed = _finite(speed_ms, "speed_ms")
        reserve = _finite(reserve_fraction, "reserve_fraction")
        if spacing <= 0 or overlap < 0 or overlap >= 0.9:
            raise SurveyPatternError("lane spacing/overlap invalid")
        if altitude <= 0 or altitude > 120:
            raise SurveyPatternError("altitude outside safety envelope")
        if speed <= 0 or speed > RECOMMENDED_SPEED_MS:
            raise SurveyPatternError("speed must be positive and <= 10 m/s")
        if not 0 <= reserve < 1:
            raise SurveyPatternError("reserve_fraction must be in [0, 1)")

        bounds = self._resolve_subarea(roi_center, roi_radius_m, subarea)
        effective_spacing = round(spacing * (1.0 - overlap), 6)
        waypoints = self.geometry.roi_coverage_waypoints(
            roi_center, roi_radius_m, effective_spacing)
        waypoints = [point for point in waypoints
                     if bounds[0] <= point[0] <= bounds[1]
                     and bounds[2] <= point[1] <= bounds[3]]
        if not waypoints:
            raise SurveyPatternError("no feasible waypoints in configured subarea")

        route = self.geometry.route_distance_m(
            waypoints, start=gcs_pose if gcs_pose is not None else None)
        duration = route / speed
        endurance_ok = duration <= MAX_ENDURANCE_S * (1.0 - reserve) + 1e-9
        centroid = (sum(p[0] for p in waypoints) / len(waypoints),
                    sum(p[1] for p in waypoints) / len(waypoints))
        returning = self.geometry.return_feasible(
            centroid, MAX_ENDURANCE_S * (1.0 - reserve) - duration,
            speed_ms=speed, reserve_fraction=reserve)

        covered, total, unvisited_regions = self._coverage(
            bounds, effective_spacing, waypoints)
        return SurveyPlan(
            mission_id=mission_id, task_id=task_id, uav_id=uav_id, attempt=attempt,
            roi_id=roi_id, geometry_snapshot=dict(geometry_snapshot),
            subarea_m=bounds, waypoints=tuple(waypoints),
            lane_spacing_m=effective_spacing, overlap_fraction=overlap,
            altitude_m=altitude, speed_ms=speed,
            route_distance_m=round(route, 3), estimated_duration_s=round(duration, 3),
            endurance_ok=endurance_ok, return_feasible=returning,
            covered_cells=covered, total_cells=total, unvisited_cells=total - covered,
            unvisited_regions=tuple(unvisited_regions),
            claimed_complete_coverage=False)

    @staticmethod
    def _coverage(bounds: tuple[float, float, float, float],
                  spacing: float,
                  waypoints: list[tuple[float, float]]) -> tuple[int, int, list[tuple[float, float]]]:
        xmin, xmax, ymin, ymax = bounds
        cells_x = max(1, math.ceil((xmax - xmin) / spacing))
        cells_y = max(1, math.ceil((ymax - ymin) / spacing))
        total = cells_x * cells_y
        covered = set()
        for row in range(cells_y):
            for col in range(cells_x):
                cx = xmin + (col + 0.5) * (xmax - xmin) / cells_x
                cy = ymin + (row + 0.5) * (ymax - ymin) / cells_y
                if any(math.hypot(cx - wx, cy - wy) <= spacing
                       for wx, wy in waypoints):
                    covered.add((col, row))
        unvisited = [(round(xmin + (col + 0.5) * (xmax - xmin) / cells_x, 3),
                      round(ymin + (row + 0.5) * (ymax - ymin) / cells_y, 3))
                     for row in range(cells_y) for col in range(cells_x)
                     if (col, row) not in covered]
        return len(covered), total, unvisited
