#!/usr/bin/env python3
"""SS-owned full-forest coverage, multi-UAV allocation and revisit planning.

Planning only. No commands, completion claims or pipeline wiring. Endurance uses
the stricter 1080 s limit pending official clarification of 18 vs 20 minutes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import ss_world_geometry as wg

STRICT_ENDURANCE_S = 1080.0        # min(18 min protected airframe, 20 min supplied spec)
MIN_FOREST_ALTITUDE_M = 10.0
RECOMMENDED_SPEED_MS = wg.RECOMMENDED_SPEED_MS
MAX_HOP_M = wg.MAX_HOP_M
APPEAR_MIN_S = 30.0
APPEAR_MAX_S = 1800.0
DEFAULT_RESERVE_FRACTION = wg.DEFAULT_RESERVE_FRACTION


class ForestPlanningError(ValueError):
    pass


def _finite(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ForestPlanningError(f"{name} must be numeric") from exc
    if not math.isfinite(result):
        raise ForestPlanningError(f"{name} must be finite")
    return result


def full_forest_grid(geometry: wg.WorldGeometry, lane_spacing_m: float = 20.0,
                     overlap_fraction: float = 0.0) -> list[tuple[float, float]]:
    """Lawnmower waypoints covering the whole configured mission area."""
    geometry.validate()
    spacing = _finite(lane_spacing_m, "lane_spacing_m")
    overlap = _finite(overlap_fraction, "overlap_fraction")
    if spacing <= 0 or not 0 <= overlap < 0.9:
        raise ForestPlanningError("lane spacing/overlap invalid")
    effective = spacing * (1.0 - overlap)
    xmin, xmax, ymin, ymax = geometry.effective_mission_boundary()
    points: list[tuple[float, float]] = []
    row = 0
    y = ymin
    while y <= ymax + 1e-9:
        xs = []
        x = xmin
        while x <= xmax + 1e-9:
            xs.append(round(x, 3))
            if x + effective > xmax:
                break
            x += effective
        if row % 2 == 1:
            xs.reverse()
        points.extend((x_value, round(y, 3)) for x_value in xs)
        if y + effective > ymax:
            break
        y += effective
        row += 1
    if not points:
        raise ForestPlanningError("no forest grid waypoints")
    return points


@dataclass(frozen=True)
class UavAllocation:
    uav_id: int
    waypoints: tuple[tuple[float, float], ...]
    route_m: float
    duration_s: float
    return_m: float
    feasible: bool
    reason: str | None = None

    def summary(self) -> dict:
        return {"uav_id": self.uav_id, "waypoint_count": len(self.waypoints),
                "route_m": self.route_m, "duration_s": self.duration_s,
                "return_m": self.return_m, "feasible": self.feasible,
                "reason": self.reason}


def allocate_forest(uav_ids: list[int], waypoints: list[tuple[float, float]],
                    gcs_pose: tuple[float, float], *, speed_ms: float = RECOMMENDED_SPEED_MS,
                    endurance_s: float = STRICT_ENDURANCE_S,
                    reserve_fraction: float = DEFAULT_RESERVE_FRACTION) -> dict:
    """Partition the forest grid into per-UAV sorties starting and ending at GCS."""
    if not isinstance(uav_ids, list) or not uav_ids:
        raise ForestPlanningError("uav_ids must be a non-empty list")
    if len(set(uav_ids)) != len(uav_ids):
        raise ForestPlanningError("duplicate UAV id")
    speed = _finite(speed_ms, "speed_ms")
    limit = _finite(endurance_s, "endurance_s")
    if speed <= 0 or speed > RECOMMENDED_SPEED_MS:
        raise ForestPlanningError("speed must be in (0, 10]")
    if limit <= 0 or limit > STRICT_ENDURANCE_S:
        raise ForestPlanningError(f"endurance must be <= {STRICT_ENDURANCE_S} s")
    reserve = _finite(reserve_fraction, "reserve_fraction")
    if not 0 <= reserve < 1:
        raise ForestPlanningError("reserve_fraction invalid")
    budget_s = limit * (1.0 - reserve)
    gx, gy = _finite(gcs_pose[0], "gcs x"), _finite(gcs_pose[1], "gcs y")
    chunks: dict[int, list[tuple[float, float]]] = {int(uid): [] for uid in uav_ids}
    block_size = max(1, math.ceil(len(waypoints) / len(uav_ids)))
    for index, uid in enumerate(uav_ids):
        chunks[int(uid)] = list(waypoints[index * block_size:(index + 1) * block_size])
    allocations = []
    for uid in uav_ids:
        points = chunks[int(uid)]
        route = wg.WorldGeometry.route_distance_m(
            points, start=(gx, gy)) + math.hypot(points[-1][0] - gx, points[-1][1] - gy) \
            if points else 0.0
        duration = route / speed
        feasible = bool(points) and duration <= budget_s + 1e-9
        allocations.append(UavAllocation(
            uav_id=int(uid), waypoints=tuple(points), route_m=round(route, 3),
            duration_s=round(duration, 3),
            return_m=(round(math.hypot(points[-1][0] - gx, points[-1][1] - gy), 3)
                      if points else 0.0),
            feasible=feasible,
            reason=None if feasible else "ENDURANCE_INFEASIBLE"))
    return {"allocations": allocations,
            "unassigned_waypoints": len(waypoints) - sum(len(a.waypoints) for a in allocations),
            "claimed_complete_coverage": False,
            "budget_s": budget_s, "endurance_limit_s": limit}


@dataclass(frozen=True)
class RevisitEntry:
    site_id: str
    appear_s: float
    assigned_uav: int | None
    sortie_index: int
    visit_s: float | None
    feasible: bool
    reason: str | None = None

    def summary(self) -> dict:
        return {"site_id": self.site_id, "appear_s": self.appear_s,
                "assigned_uav": self.assigned_uav, "sortie_index": self.sortie_index,
                "visit_s": self.visit_s, "feasible": self.feasible,
                "reason": self.reason}


def plan_revisits(sites: list[dict], allocations: dict,
                  gcs_pose: tuple[float, float], *,
                  speed_ms: float = RECOMMENDED_SPEED_MS,
                  endurance_s: float = STRICT_ENDURANCE_S,
                  reserve_fraction: float = DEFAULT_RESERVE_FRACTION,
                  revisit_window_s: float = 300.0) -> dict:
    """Schedule sites that appear between 30 s and 1800 s across repeated sorties."""
    speed = _finite(speed_ms, "speed_ms")
    limit = _finite(endurance_s, "endurance_s")
    if speed <= 0 or speed > RECOMMENDED_SPEED_MS or limit <= 0 or limit > STRICT_ENDURANCE_S:
        raise ForestPlanningError("invalid speed or endurance")
    reserve = _finite(reserve_fraction, "reserve_fraction")
    window = _finite(revisit_window_s, "revisit_window_s")
    if not 0 <= reserve < 1 or window <= 0:
        raise ForestPlanningError("invalid reserve or revisit window")
    budget_s = limit * (1.0 - reserve)
    gx, gy = _finite(gcs_pose[0], "gcs x"), _finite(gcs_pose[1], "gcs y")
    active = [a for a in allocations.get("allocations", []) if a.feasible and a.waypoints]
    entries = []
    for site in sites:
        site_id = site.get("site_id")
        appear = _finite(site.get("appear_s"), "appear_s")
        if not isinstance(site_id, str) or not site_id:
            raise ForestPlanningError("site_id missing")
        if not APPEAR_MIN_S <= appear <= APPEAR_MAX_S:
            raise ForestPlanningError("appear_s outside 30..1800 s")
        sx, sy = _finite(site["enu"][0], "site x"), _finite(site["enu"][1], "site y")
        sortie_index = int(math.floor(appear / budget_s))
        sortie_start = sortie_index * budget_s
        travel_s = math.hypot(sx - gx, sy - gy) / speed
        visit_s = max(appear, sortie_start + travel_s)
        return_s = math.hypot(sx - gx, sy - gy) / speed
        deadline_s = sortie_start + budget_s
        assigned = None
        reason = None
        feasible = (visit_s + return_s <= deadline_s + 1e-9
                    and visit_s <= appear + window + 1e-9)
        if feasible:
            for allocation in active:
                if any(math.hypot(sx - wx, sy - wy) <= 50.0
                       for wx, wy in allocation.waypoints):
                    assigned = allocation.uav_id
                    break
            if assigned is None:
                feasible = False
                reason = "NO_UAV_ALLOCATION_FOR_SITE"
        else:
            reason = "VISIT_EXCEEDS_SORTIE_ENDURANCE"
        entries.append(RevisitEntry(
            site_id=site_id, appear_s=appear, assigned_uav=assigned,
            sortie_index=sortie_index,
            visit_s=round(visit_s, 3) if feasible else None,
            feasible=feasible, reason=reason))
    return {"entries": entries, "unvisited_sites": [e.site_id for e in entries if not e.feasible],
            "claimed_complete_coverage": False, "sortie_budget_s": budget_s}


@dataclass(frozen=True)
class ReturnPath:
    """Explicit manifest-derived return; RTL is never used."""
    gcs_pose_enu: tuple[float, float]
    final_waypoint_enu: tuple[float, float]
    approach_waypoint_enu: tuple[float, float]
    arrival_tolerance_m: float = 2.0
    landing_verification_required: bool = True
    rtl_used: bool = False
    source: str = "MANIFEST_GCS_POSE"

    def ned_targets(self, altitude_m: float) -> dict:
        if altitude_m < MIN_FOREST_ALTITUDE_M:
            raise ForestPlanningError("altitude below 10 m")
        e, n, _ = self.gcs_pose_enu[0], self.gcs_pose_enu[1], 0.0
        a_e, a_n = self.approach_waypoint_enu
        # ENU -> NED: north=y, east=x, down=-z
        return {"final_ned": (n, e, -float(altitude_m)),
                "approach_ned": (a_n, a_e, -float(altitude_m)),
                "rtl_used": False}


def build_return_path(manifest: dict, *, altitude_m: float = MIN_FOREST_ALTITUDE_M,
                      approach_offset_m: float = 20.0) -> ReturnPath:
    pose = manifest.get("gcs", {}).get("pose_enu") if isinstance(manifest, dict) else None
    if not isinstance(pose, list) or len(pose) < 2:
        raise ForestPlanningError("manifest GCS pose_enu missing")
    gx, gy = _finite(pose[0], "gcs x"), _finite(pose[1], "gcs y")
    if altitude_m < MIN_FOREST_ALTITUDE_M:
        raise ForestPlanningError("minimum forest cruise altitude is 10 m")
    offset = _finite(approach_offset_m, "approach_offset_m")
    if offset <= 0:
        raise ForestPlanningError("approach offset must be positive")
    return ReturnPath(gcs_pose_enu=(gx, gy),
                      final_waypoint_enu=(round(gx, 3), round(gy, 3)),
                      approach_waypoint_enu=(round(gx + offset, 3), round(gy, 3)))


def verify_landing(evidence: dict | None) -> dict:
    """Landing is never claimed from a command ACK or RTL assumption."""
    if not isinstance(evidence, dict) or evidence.get("landing_verified") is not True:
        return {"landing_verified": False, "reason": "NO_INDEPENDENT_LANDING_EVIDENCE"}
    return {"landing_verified": True,
            "source": evidence.get("source", "UNVERIFIED"),
            "rtl_used": bool(evidence.get("rtl_used", False))}


def coverage_accounting(grid: list[tuple[float, float]],
                        visited: list[tuple[float, float]],
                        tolerance_m: float = 20.0) -> dict:
    tol = _finite(tolerance_m, "tolerance_m")
    if tol <= 0:
        raise ForestPlanningError("tolerance must be positive")
    covered = sum(1 for point in grid
                  if any(math.hypot(point[0] - v[0], point[1] - v[1]) <= tol
                         for v in visited))
    return {"total_cells": len(grid), "covered_cells": covered,
            "unvisited_cells": len(grid) - covered,
            "claimed_complete_coverage": False}
