#!/usr/bin/env python3
"""Versioned planner-waypoint assignment representation (SS-owned, offline).

Backward compatible: `ExecutionAssignment.planner_waypoints` defaults to None.
The representation is validated fail-closed and carried in V2 evidence via the
already-allowed versioned `extensions` field; V1/V2 allowlists are unchanged.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

SCHEMA = "SS_R1_PLANNER_WAYPOINTS_V1"
COORDINATE_FRAME = "ENU_METRES_CENTRED_ORIGIN"
MAX_WAYPOINTS = 256
MIN_ALTITUDE_M = 10.0
MAX_ALTITUDE_M = 120.0
MAX_ENDURANCE_S = 1080.0
RECOMMENDED_SPEED_MS = 10.0
DEFAULT_RESERVE_FRACTION = 0.2

ALLOWED_FIELDS = frozenset({
    "schema", "mission_id", "task_id", "uav_id", "attempt", "roi_id",
    "coordinate_frame", "altitude_m", "speed_ms", "waypoints",
    "waypoints_sha256", "route_m", "duration_s", "return_m", "feasible",
    "gcs_pose_enu", "geometry_snapshot_sha256", "assignment_sha256",
})
REQUIRED_FIELDS = ALLOWED_FIELDS


class WaypointAssignmentError(ValueError):
    pass


def canonical_json(value: Any) -> bytes:
    normalized = json.loads(json.dumps(value, separators=(",", ":")))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")


def waypoints_digest(waypoints: list[tuple[float, float]]) -> str:
    return hashlib.sha256(canonical_json(
        [[float(x), float(y)] for x, y in waypoints])).hexdigest()


def _finite(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise WaypointAssignmentError(f"{name} must be numeric") from exc
    if not math.isfinite(result):
        raise WaypointAssignmentError(f"{name} must be finite")
    return result


def build(*, mission_id: str, task_id: str, uav_id: int, attempt: int,
          roi_id: str, waypoints: list[tuple[float, float]],
          altitude_m: float, route_m: float, duration_s: float,
          return_m: float, gcs_pose_enu: tuple[float, float],
          geometry_snapshot_sha256: str,
          speed_ms: float = RECOMMENDED_SPEED_MS) -> dict:
    """Build a versioned waypoint assignment from planner outputs."""
    record = {
        "schema": SCHEMA,
        "mission_id": mission_id,
        "task_id": task_id,
        "uav_id": int(uav_id),
        "attempt": int(attempt),
        "roi_id": roi_id,
        "coordinate_frame": COORDINATE_FRAME,
        "altitude_m": float(altitude_m),
        "speed_ms": float(speed_ms),
        "waypoints": [[float(x), float(y)] for x, y in waypoints],
        "waypoints_sha256": waypoints_digest(waypoints),
        "route_m": float(route_m),
        "duration_s": float(duration_s),
        "return_m": float(return_m),
        "feasible": True,
        "gcs_pose_enu": [float(gcs_pose_enu[0]), float(gcs_pose_enu[1])],
        "geometry_snapshot_sha256": geometry_snapshot_sha256,
    }
    core = {k: v for k, v in record.items() if k != "assignment_sha256"}
    record["assignment_sha256"] = hashlib.sha256(canonical_json(core)).hexdigest()
    return record


def validate(record: Any, *, mission_id: str, task_id: str,
             uav_id: int, attempt: int, geometry_snapshot: dict,
             gcs_pose_enu: tuple[float, float] | None = None) -> dict:
    """Fail-closed validation of identity, ordering, limits and geometry binding."""
    if not isinstance(record, dict):
        raise WaypointAssignmentError("waypoint assignment must be an object")
    missing = sorted(REQUIRED_FIELDS - set(record))
    if missing:
        raise WaypointAssignmentError(f"missing waypoint field: {missing[0]}")
    unknown = sorted(set(record) - ALLOWED_FIELDS)
    if unknown:
        raise WaypointAssignmentError(f"unknown waypoint field: {unknown[0]}")
    if record.get("schema") != SCHEMA:
        raise WaypointAssignmentError("unsupported waypoint assignment schema")
    expected = {"mission_id": mission_id, "task_id": task_id,
                "uav_id": int(uav_id), "attempt": int(attempt)}
    for key, value in expected.items():
        if record.get(key) != value:
            raise WaypointAssignmentError(f"{key} mismatch")
    if not isinstance(record.get("roi_id"), str) or not record["roi_id"]:
        raise WaypointAssignmentError("roi_id missing")
    if record.get("coordinate_frame") != COORDINATE_FRAME:
        raise WaypointAssignmentError("coordinate frame invalid")
    altitude = _finite(record.get("altitude_m"), "altitude_m")
    if not MIN_ALTITUDE_M <= altitude <= MAX_ALTITUDE_M:
        raise WaypointAssignmentError("altitude outside 10..120 m envelope")
    speed = _finite(record.get("speed_ms"), "speed_ms")
    if speed <= 0 or speed > RECOMMENDED_SPEED_MS:
        raise WaypointAssignmentError("speed above 10 m/s")
    waypoints = record.get("waypoints")
    if (not isinstance(waypoints, list) or not waypoints
            or len(waypoints) > MAX_WAYPOINTS):
        raise WaypointAssignmentError("waypoint count invalid or oversized")
    normalized = []
    for index, point in enumerate(waypoints):
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise WaypointAssignmentError(f"malformed waypoint at index {index}")
        x, y = _finite(point[0], "waypoint x"), _finite(point[1], "waypoint y")
        normalized.append((x, y))
    if len(set(normalized)) != len(normalized):
        raise WaypointAssignmentError("duplicate waypoint")
    if record.get("waypoints_sha256") != waypoints_digest(normalized):
        raise WaypointAssignmentError("waypoint ordering or bytes altered")
    boundary = geometry_snapshot.get("mission_boundary_m")
    if not isinstance(boundary, list) or len(boundary) != 4:
        raise WaypointAssignmentError("geometry boundary missing")
    xmin, xmax, ymin, ymax = (_finite(v, "boundary") for v in boundary)
    for x, y in normalized:
        if not (xmin <= x <= xmax and ymin <= y <= ymax):
            raise WaypointAssignmentError("waypoint outside mission boundary")
    snap_digest = geometry_snapshot.get("snapshot_sha256")
    if not isinstance(snap_digest, str) or snap_digest != record.get("geometry_snapshot_sha256"):
        raise WaypointAssignmentError("geometry snapshot binding mismatch")
    route = _finite(record.get("route_m"), "route_m")
    duration = _finite(record.get("duration_s"), "duration_s")
    returning = _finite(record.get("return_m"), "return_m")
    if route < 0 or duration < 0 or returning < 0:
        raise WaypointAssignmentError("negative route metrics")
    budget_s = MAX_ENDURANCE_S * (1.0 - DEFAULT_RESERVE_FRACTION)
    if duration > budget_s + 1e-9 or route / speed > budget_s + 1e-9:
        raise WaypointAssignmentError("endurance infeasible")
    last = normalized[-1]
    gcs = record.get("gcs_pose_enu")
    if not isinstance(gcs, list) or len(gcs) != 2:
        raise WaypointAssignmentError("gcs_pose_enu missing")
    gx, gy = _finite(gcs[0], "gcs x"), _finite(gcs[1], "gcs y")
    if gcs_pose_enu is not None and (gx, gy) != (float(gcs_pose_enu[0]), float(gcs_pose_enu[1])):
        raise WaypointAssignmentError("gcs pose mismatch")
    return_distance = math.hypot(last[0] - gx, last[1] - gy)
    if abs(return_distance - returning) > 1e-3:
        raise WaypointAssignmentError("return distance mismatch")
    if returning / speed > budget_s + 1e-9:
        raise WaypointAssignmentError("GCS return infeasible")
    if record.get("feasible") is not True:
        raise WaypointAssignmentError("waypoint assignment not feasible")
    assignment_digest = hashlib.sha256(canonical_json(
        {k: v for k, v in record.items() if k != "assignment_sha256"})).hexdigest()
    if record.get("assignment_sha256") != assignment_digest:
        raise WaypointAssignmentError("assignment sha256 mismatch")
    return {"status": "PASS", "schema": SCHEMA, "waypoint_count": len(normalized),
            "waypoints_sha256": record["waypoints_sha256"],
            "assignment_sha256": assignment_digest,
            "return_distance_m": round(return_distance, 3)}


def enu_to_ned(point: tuple[float, float], altitude_m: float) -> tuple[float, float, float]:
    """north=y, east=x, down=-z."""
    altitude = _finite(altitude_m, "altitude_m")
    if altitude < MIN_ALTITUDE_M:
        raise WaypointAssignmentError("altitude below 10 m")
    return (float(point[1]), float(point[0]), -altitude)
