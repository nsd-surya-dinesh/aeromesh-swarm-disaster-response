#!/usr/bin/env python3
"""SS-owned flexible world geometry configuration and derived planning.

This module is the single SS-owned source of mission geometry. It does not
modify organizer scenarios or assets. Values are derived from configuration;
no dependent calculation assumes a square or 1000 m world.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

BASELINE_ID = "SS_DEVELOPMENT_BASELINE_1000M_X_1000M"
DEFAULT_COORDINATE_FRAME = "ENU_METRES_CENTRED_ORIGIN"
DEFAULT_UNITS = "metres"
DEFAULT_GEOMETRY_VERSION = "SS_GEOMETRY_V1"
DEFAULT_SOURCE = "SS_MEITY_WORLD_GEOMETRY_CONFIGURATION"
SNAPSHOT_SCHEMA = "SS_WORLD_GEOMETRY_SNAPSHOT_V1"

# Policy limits (not world dimensions). They must never be silently expanded.
MAX_ENDURANCE_S = 1200.0          # 20 minutes
RECOMMENDED_SPEED_MS = 10.0
MAX_HOP_M = 100.0
DELIVERY_SLA_S = 10.0
DEFAULT_RESERVE_FRACTION = 0.20
GCS_STANDOFF_M = 115.0            # -500 - 115 = -615 for the 1000 m baseline

KNOWN_FRAMES = frozenset({DEFAULT_COORDINATE_FRAME, "ENU", "ENU_METRES"})


class GeometryError(ValueError):
    pass


class GeometryMismatchError(GeometryError):
    pass


class GeometryReconfigurationError(GeometryError):
    pass


def _finite(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise GeometryError(f"{name} must be numeric") from exc
    if not math.isfinite(result):
        raise GeometryError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class WorldGeometry:
    """Immutable SS-owned geometry configuration. Origin is the world centre."""

    world_width_m: float = 1000.0
    world_height_m: float = 1000.0
    origin_x_m: float = 0.0
    origin_y_m: float = 0.0
    coordinate_frame: str = DEFAULT_COORDINATE_FRAME
    units: str = DEFAULT_UNITS
    boundary_margin_m: float = 0.0
    mission_area_fraction: float = 1.0
    permitted_subarea: tuple[float, float, float, float] | None = None
    gcs_standoff_m: float = GCS_STANDOFF_M
    geometry_source: str = DEFAULT_SOURCE
    geometry_version: str = DEFAULT_GEOMETRY_VERSION
    baseline_id: str = BASELINE_ID

    def __post_init__(self) -> None:
        self.validate()

    # -- validation ---------------------------------------------------------
    def validate(self, expected_version: str | None = None) -> dict:
        width = _finite(self.world_width_m, "world_width_m")
        height = _finite(self.world_height_m, "world_height_m")
        if width <= 0 or height <= 0:
            raise GeometryError("world dimensions must be positive")
        if width > 10000.0 or height > 10000.0:
            raise GeometryError("world dimensions above 10000 m are not supported")
        _finite(self.origin_x_m, "origin_x_m")
        _finite(self.origin_y_m, "origin_y_m")
        if not isinstance(self.coordinate_frame, str) or self.coordinate_frame not in KNOWN_FRAMES:
            raise GeometryError("coordinate_frame missing or unsupported")
        if self.units != DEFAULT_UNITS:
            raise GeometryError("units must be metres")
        margin = _finite(self.boundary_margin_m, "boundary_margin_m")
        if margin < 0 or 2.0 * margin >= min(width, height):
            raise GeometryError("boundary_margin_m invalid for configured world")
        fraction = _finite(self.mission_area_fraction, "mission_area_fraction")
        if not 0.0 < fraction <= 1.0:
            raise GeometryError("mission_area_fraction must be in (0, 1]")
        standoff = _finite(self.gcs_standoff_m, "gcs_standoff_m")
        if standoff < 0:
            raise GeometryError("gcs_standoff_m must be non-negative")
        if not isinstance(self.geometry_source, str) or not self.geometry_source:
            raise GeometryError("geometry_source missing")
        if not isinstance(self.geometry_version, str) or not self.geometry_version:
            raise GeometryError("geometry_version missing")
        if expected_version is not None and self.geometry_version != expected_version:
            raise GeometryMismatchError(
                f"geometry version mismatch: {self.geometry_version} != {expected_version}")
        xmin, xmax, ymin, ymax = self.world_boundary_m()
        if self.permitted_subarea is not None:
            sub = self.permitted_subarea
            if not isinstance(sub, (tuple, list)) or len(sub) != 4:
                raise GeometryError("permitted_subarea must have four coordinates")
            sxmin, sxmax, symin, symax = (_finite(v, "permitted_subarea") for v in sub)
            if sxmin >= sxmax or symin >= symax:
                raise GeometryError("permitted_subarea has non-positive extent")
            if sxmin < xmin or sxmax > xmax or symin < ymin or symax > ymax:
                raise GeometryError("permitted_subarea outside world boundary")
        return {"status": "PASS", "baseline_id": self.baseline_id}

    # -- derived geometry ---------------------------------------------------
    def world_boundary_m(self) -> tuple[float, float, float, float]:
        return (self.origin_x_m - self.world_width_m / 2.0,
                self.origin_x_m + self.world_width_m / 2.0,
                self.origin_y_m - self.world_height_m / 2.0,
                self.origin_y_m + self.world_height_m / 2.0)

    def mission_boundary_m(self) -> tuple[float, float, float, float]:
        xmin, xmax, ymin, ymax = self.world_boundary_m()
        return (xmin + self.boundary_margin_m, xmax - self.boundary_margin_m,
                ymin + self.boundary_margin_m, ymax - self.boundary_margin_m)

    def effective_mission_boundary(self) -> tuple[float, float, float, float]:
        if self.permitted_subarea is not None:
            return tuple(float(v) for v in self.permitted_subarea)
        return self.mission_boundary_m()

    def mission_area_m2(self) -> float:
        return self.world_width_m * self.world_height_m * self.mission_area_fraction

    def gcs_pose_enu(self) -> tuple[float, float]:
        xmin, _, ymin, _ = self.world_boundary_m()
        return (round(xmin - self.gcs_standoff_m, 3), round(ymin + self.world_height_m / 2.0, 3))

    def contains(self, x: float, y: float) -> bool:
        xmin, xmax, ymin, ymax = self.effective_mission_boundary()
        return xmin <= _finite(x, "x") <= xmax and ymin <= _finite(y, "y") <= ymax

    def geometry_identity(self) -> dict:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "world_width_m": self.world_width_m,
            "world_height_m": self.world_height_m,
            "origin_x_m": self.origin_x_m,
            "origin_y_m": self.origin_y_m,
            "coordinate_frame": self.coordinate_frame,
            "units": self.units,
            "boundary_margin_m": self.boundary_margin_m,
            "mission_area_fraction": self.mission_area_fraction,
            "permitted_subarea": list(self.permitted_subarea) if self.permitted_subarea else None,
            "mission_boundary_m": list(self.mission_boundary_m()),
            "mission_area_m2": self.mission_area_m2(),
            "geometry_source": self.geometry_source,
            "geometry_version": self.geometry_version,
            "baseline_id": self.baseline_id,
        }

    def snapshot(self, mission_id: str, source_hash: str) -> dict:
        """Immutable mission geometry snapshot; never mutated after creation."""
        if not isinstance(mission_id, str) or not mission_id:
            raise GeometryError("mission_id required for snapshot")
        if not isinstance(source_hash, str) or len(source_hash) != 64:
            raise GeometryError("source_hash must be a 64-character hex digest")
        result = dict(self.geometry_identity())
        result["mission_id"] = mission_id
        result["source_hash"] = source_hash
        result["immutable"] = True
        return json.loads(json.dumps(result, sort_keys=True))

    # -- derived planning ---------------------------------------------------
    def survey_grid(self, lane_spacing_m: float = 50.0) -> list[tuple[float, float]]:
        spacing = _finite(lane_spacing_m, "lane_spacing_m")
        if spacing <= 0:
            raise GeometryError("lane_spacing_m must be positive")
        xmin, xmax, ymin, ymax = self.effective_mission_boundary()
        waypoints: list[tuple[float, float]] = []
        x = xmin
        row = 0
        while x <= xmax + 1e-9:
            waypoints.append((round(x, 3), round(ymin if row % 2 == 0 else ymax, 3)))
            if x + spacing > xmax:
                break
            x += spacing
            row += 1
        return waypoints

    def roi_coverage_waypoints(self, roi_center: tuple[float, float],
                               radius_m: float,
                               lane_spacing_m: float = 20.0) -> list[tuple[float, float]]:
        cx = _finite(roi_center[0], "roi_center x")
        cy = _finite(roi_center[1], "roi_center y")
        radius = _finite(radius_m, "radius_m")
        if radius <= 0:
            raise GeometryError("radius_m must be positive")
        bxmin, bxmax, bymin, bymax = self.effective_mission_boundary()
        xmin, xmax = max(bxmin, cx - radius), min(bxmax, cx + radius)
        ymin, ymax = max(bymin, cy - radius), min(bymax, cy + radius)
        if xmin >= xmax or ymin >= ymax:
            return []
        spacing = _finite(lane_spacing_m, "lane_spacing_m")
        if spacing <= 0:
            raise GeometryError("lane_spacing_m must be positive")
        points = []
        x, row = xmin, 0
        while x <= xmax + 1e-9:
            points.append((round(x, 3), round(ymin if row % 2 == 0 else ymax, 3)))
            if x + spacing > xmax:
                break
            x += spacing
            row += 1
        return points

    @staticmethod
    def route_distance_m(points: list[tuple[float, float]],
                         start: tuple[float, float] | None = None) -> float:
        pts = list(points)
        if start is not None:
            pts = [tuple(start)] + pts  # type: ignore[list-item]
        return round(sum(math.hypot(pts[i + 1][0] - pts[i][0],
                                    pts[i + 1][1] - pts[i][1])
                         for i in range(len(pts) - 1)), 3)

    def relay_plan(self, gcs_pose: tuple[float, float],
                   uav_positions: list[tuple[float, float]],
                   max_hop_m: float = MAX_HOP_M) -> dict:
        limit = _finite(max_hop_m, "max_hop_m")
        if limit <= 0 or limit > MAX_HOP_M:
            raise GeometryError("max_hop_m must be in (0, 100]")
        inside = [p for p in uav_positions if self.contains(p[0], p[1])]
        if not inside:
            return {"relays": [], "hops_m": [], "feasible": False,
                    "reason": "NO_UAV_IN_BOUNDARY"}
        tx = sum(p[0] for p in inside) / len(inside)
        ty = sum(p[1] for p in inside) / len(inside)
        gx, gy = _finite(gcs_pose[0], "gcs x"), _finite(gcs_pose[1], "gcs y")
        bxmin, bxmax, bymin, bymax = self.effective_mission_boundary()
        # The GCS standoff may lie outside the mission area; relays may use the
        # corridor between the GCS and the mission boundary, never beyond it.
        corridor = (min(gx, bxmin), max(gx, bxmax), min(gy, bymin), max(gy, bymax))
        distance = math.hypot(tx - gx, ty - gy)
        segments = max(1, math.ceil(distance / limit))
        relays: list[tuple[float, float]] = []
        for index in range(1, segments):
            fraction = index / segments
            rx, ry = gx + (tx - gx) * fraction, gy + (ty - gy) * fraction
            if not (corridor[0] <= rx <= corridor[1] and corridor[2] <= ry <= corridor[3]):
                raise GeometryError("relay placement outside operating corridor")
            relays.append((round(rx, 3), round(ry, 3)))
        chain = [(gx, gy)] + relays + [(round(tx, 3), round(ty, 3))]
        hops = [round(math.hypot(chain[i + 1][0] - chain[i][0],
                                 chain[i + 1][1] - chain[i][1]), 3)
                for i in range(len(chain) - 1)]
        return {"relays": relays, "hops_m": hops,
                "feasible": all(h <= limit + 1e-9 for h in hops),
                "max_hop_m": limit, "operating_corridor_m": list(corridor)}

    def feasibility(self, route_m: float, uav_count: int,
                    speed_ms: float = RECOMMENDED_SPEED_MS,
                    reserve_fraction: float = DEFAULT_RESERVE_FRACTION,
                    return_distance_m: float = 0.0) -> dict:
        route = _finite(route_m, "route_m")
        speed = _finite(speed_ms, "speed_ms")
        if route < 0 or speed <= 0 or speed > RECOMMENDED_SPEED_MS:
            raise GeometryError("route_m or speed_ms invalid")
        if not isinstance(uav_count, int) or uav_count <= 0:
            raise GeometryError("uav_count must be a positive integer")
        reserve = _finite(reserve_fraction, "reserve_fraction")
        if not 0.0 <= reserve < 1.0:
            raise GeometryError("reserve_fraction must be in [0, 1)")
        returning = _finite(return_distance_m, "return_distance_m")
        if returning < 0:
            raise GeometryError("return_distance_m must be non-negative")
        usable_s = MAX_ENDURANCE_S * (1.0 - reserve)
        total_s = route / speed + returning / speed
        capacity_m = speed * usable_s
        sufficient = (route + returning) <= capacity_m * uav_count
        return {
            "route_distance_m": round(route, 3),
            "route_time_s": round(route / speed, 3),
            "return_time_s": round(returning / speed, 3),
            "total_time_s": round(total_s, 3),
            "usable_endurance_s": usable_s,
            "within_20_min_endurance": total_s <= usable_s + 1e-9,
            "uav_count": uav_count,
            "total_capacity_m": round(capacity_m * uav_count, 3),
            "sufficient_coverage_capacity": sufficient,
            "insufficient_coverage_capacity": not sufficient,
            "claimed_complete_coverage": False,
            "delivery_sla_s": DELIVERY_SLA_S,
        }

    def partition_targets(self, targets: list[tuple[float, float]],
                          uav_count: int,
                          max_route_per_uav_m: float) -> dict:
        if not isinstance(uav_count, int) or uav_count <= 0:
            raise GeometryError("uav_count must be a positive integer")
        limit = _finite(max_route_per_uav_m, "max_route_per_uav_m")
        if limit < 0:
            raise GeometryError("max_route_per_uav_m must be non-negative")
        buckets: list[list[tuple[float, float]]] = [[] for _ in range(uav_count)]
        uncovered = []
        for target in sorted(targets, key=lambda p: math.hypot(
                _finite(p[0], "target x") - self.origin_x_m,
                _finite(p[1], "target y") - self.origin_y_m)):
            placed = False
            for bucket in buckets:
                if self.route_distance_m(bucket + [target]) <= limit:
                    bucket.append(target)
                    placed = True
                    break
            if not placed:
                uncovered.append(target)
        return {"partitions": buckets, "uncovered_targets": uncovered,
                "claimed_complete_coverage": False}

    def return_feasible(self, position: tuple[float, float],
                        remaining_time_s: float,
                        speed_ms: float = RECOMMENDED_SPEED_MS,
                        reserve_fraction: float = DEFAULT_RESERVE_FRACTION) -> dict:
        if not self.contains(position[0], position[1]):
            return {"feasible": False, "reason": "POSITION_OUTSIDE_BOUNDARY"}
        remaining = _finite(remaining_time_s, "remaining_time_s")
        speed = _finite(speed_ms, "speed_ms")
        reserve = _finite(reserve_fraction, "reserve_fraction")
        if speed <= 0 or not 0.0 <= reserve < 1.0:
            raise GeometryError("invalid return feasibility inputs")
        gx, gy = self.gcs_pose_enu()
        distance = math.hypot(position[0] - gx, position[1] - gy)
        needed = distance / speed
        budget = min(remaining, MAX_ENDURANCE_S * (1.0 - reserve))
        return {"feasible": needed <= budget + 1e-9, "distance_m": round(distance, 3),
                "required_time_s": round(needed, 3), "available_time_s": round(budget, 3)}


# -- organizer mismatch and lifecycle ---------------------------------------
def geometry_from_ground_truth(ground_truth: dict) -> WorldGeometry:
    extent = ground_truth.get("mission_extent")
    size = ground_truth.get("size_m") or ground_truth.get("world", {}).get("size_m")
    centre = ground_truth.get("centre") or ground_truth.get("world", {}).get("centre") or (0.0, 0.0)
    if extent is None and size is None:
        raise GeometryMismatchError("organizer ground truth has no geometry declaration")
    if size is not None:
        width, height = _finite(size[0], "size_m width"), _finite(size[1], "size_m height")
    else:
        width = _finite(extent[1], "xmax") - _finite(extent[0], "xmin")
        height = _finite(extent[3], "ymax") - _finite(extent[2], "ymin")
    return WorldGeometry(world_width_m=width, world_height_m=height,
                         origin_x_m=_finite(centre[0], "centre x"),
                         origin_y_m=_finite(centre[1], "centre y"),
                         geometry_source="ORGANIZER_GROUND_TRUTH")


def check_organizer_geometry(config: WorldGeometry, fragment_path: str | Path) -> dict:
    """Read an organizer geometry fragment read-only; fail closed on mismatch."""
    path = Path(fragment_path)
    if not path.is_file():
        raise GeometryMismatchError(f"organizer geometry fragment unavailable: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")

    def _numbers(key: str) -> list[float] | None:
        match = re.search(rf"^{key}\s*:\s*\[([^\]]+)\]", text, re.MULTILINE)
        if not match:
            return None
        try:
            return [float(item.strip()) for item in match.group(1).split(",")]
        except ValueError as exc:
            raise GeometryMismatchError(f"invalid organizer {key}") from exc

    size = _numbers("size_m")
    extent = _numbers("mission_extent")
    if not size or len(size) < 2:
        raise GeometryMismatchError("organizer size_m not declared")
    if not extent or len(extent) < 4:
        raise GeometryMismatchError("organizer mission_extent not declared")
    expected = config.world_boundary_m()
    tolerance = 1e-6
    if (abs(size[0] - config.world_width_m) > tolerance
            or abs(size[1] - config.world_height_m) > tolerance
            or any(abs(actual - expected[index]) > tolerance
                   for index, actual in enumerate(extent[:4]))):
        raise GeometryMismatchError(
            "organizer scenario geometry differs from SS configuration; "
            "SS does not modify organizer assets")
    return {"status": "PASS", "organizer_size_m": size[:2],
            "organizer_mission_extent": extent[:4], "ss_boundary_m": list(expected),
            "fragment_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def validate_before_mission_start(config: WorldGeometry, *,
                                  organizer_fragment: str | Path | None = None,
                                  active_snapshot: dict | None = None,
                                  expected_version: str | None = None) -> dict:
    """Geometry must be validated before a mission can start."""
    validation = config.validate(expected_version=expected_version)
    organizer = None
    if organizer_fragment is not None:
        organizer = check_organizer_geometry(config, organizer_fragment)
    if active_snapshot is not None:
        identity = config.geometry_identity()
        for key, value in identity.items():
            if active_snapshot.get(key) != value:
                raise GeometryReconfigurationError(
                    f"active mission geometry mismatch: {key}")
    return {"status": "PASS", "validation": validation, "organizer": organizer,
            "mission_area_m2": config.mission_area_m2(),
            "boundary_m": list(config.mission_boundary_m())}


def reconfigure(current: WorldGeometry, new: WorldGeometry,
                active_snapshot: dict | None = None) -> WorldGeometry:
    """Change configuration only when no active mission is bound to the old one."""
    new.validate()
    if active_snapshot is not None:
        if any(active_snapshot.get(key) != value
               for key, value in current.geometry_identity().items()):
            raise GeometryReconfigurationError("active snapshot does not match current geometry")
        if new.geometry_identity() != current.geometry_identity():
            raise GeometryReconfigurationError(
                "explicit safe reconfiguration procedure required before changing active geometry")
    return replace(new)


def verify_evidence_geometry(evidence: dict, snapshot: dict) -> bool:
    """Execution evidence must correlate to the mission geometry snapshot."""
    record = evidence.get("geometry_snapshot") if isinstance(evidence, dict) else None
    return isinstance(record, dict) and all(record.get(key) == value
                                            for key, value in snapshot.items())


# -- DEFECT-02: immutable, attempt-bound geometry snapshots ------------------
SNAPSHOT_V2_SCHEMA = "SS_WORLD_GEOMETRY_SNAPSHOT_V2"


def canonical_json(value: Any) -> bytes:
    normalized = json.loads(json.dumps(value, separators=(",", ":")))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")


class ImmutableGeometrySnapshotError(GeometryError):
    pass


@dataclass(frozen=True)
class ImmutableGeometrySnapshot:
    """Frozen geometry snapshot bound to a mission and execution attempt."""

    schema: str = SNAPSHOT_V2_SCHEMA
    immutable: bool = True
    mission_id: str = ""
    attempt: int = 0
    world_width_m: float = 0.0
    world_height_m: float = 0.0
    origin_x_m: float = 0.0
    origin_y_m: float = 0.0
    coordinate_frame: str = ""
    units: str = DEFAULT_UNITS
    mission_boundary_m: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    permitted_subarea: tuple[float, float, float, float] | None = None
    mission_area_m2: float = 0.0
    geometry_source: str = ""
    geometry_version: str = ""
    baseline_id: str = ""
    source_hash: str = ""

    def _core(self) -> dict:
        return {
            "schema": self.schema,
            "immutable": True,
            "mission_id": self.mission_id,
            "attempt": int(self.attempt),
            "world_width_m": self.world_width_m,
            "world_height_m": self.world_height_m,
            "origin_x_m": self.origin_x_m,
            "origin_y_m": self.origin_y_m,
            "coordinate_frame": self.coordinate_frame,
            "units": self.units,
            "mission_boundary_m": list(self.mission_boundary_m),
            "permitted_subarea": (list(self.permitted_subarea)
                                  if self.permitted_subarea is not None else None),
            "mission_area_m2": self.mission_area_m2,
            "geometry_source": self.geometry_source,
            "geometry_version": self.geometry_version,
            "baseline_id": self.baseline_id,
            "source_hash": self.source_hash,
        }

    def digest(self) -> str:
        return hashlib.sha256(canonical_json(self._core())).hexdigest()

    def record(self) -> dict:
        result = self._core()
        result["snapshot_sha256"] = self.digest()
        return json.loads(json.dumps(result, sort_keys=True))


def make_immutable_snapshot(geometry: WorldGeometry, *, mission_id: str,
                            attempt: int, source_hash: str) -> ImmutableGeometrySnapshot:
    """Create a frozen snapshot from the active configuration and attempt."""
    geometry.validate()
    if not isinstance(mission_id, str) or not mission_id:
        raise ImmutableGeometrySnapshotError("mission_id required")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
        raise ImmutableGeometrySnapshotError("attempt must be a non-negative integer")
    if not isinstance(source_hash, str) or len(source_hash) != 64:
        raise ImmutableGeometrySnapshotError("source_hash must be a 64-character digest")
    identity = geometry.geometry_identity()
    return ImmutableGeometrySnapshot(
        mission_id=mission_id, attempt=int(attempt),
        world_width_m=geometry.world_width_m, world_height_m=geometry.world_height_m,
        origin_x_m=geometry.origin_x_m, origin_y_m=geometry.origin_y_m,
        coordinate_frame=geometry.coordinate_frame, units=geometry.units,
        mission_boundary_m=tuple(geometry.mission_boundary_m()),
        permitted_subarea=(tuple(geometry.permitted_subarea)
                           if geometry.permitted_subarea is not None else None),
        mission_area_m2=geometry.mission_area_m2(),
        geometry_source=identity["geometry_source"],
        geometry_version=geometry.geometry_version,
        baseline_id=geometry.baseline_id, source_hash=source_hash)


def verify_immutable_snapshot(record: dict, geometry: WorldGeometry, *,
                              mission_id: str, attempt: int) -> dict:
    """Fail closed on mutated, stale or attempt-mismatched geometry snapshots."""
    if not isinstance(record, dict):
        raise ImmutableGeometrySnapshotError("geometry snapshot must be an object")
    if record.get("schema") != SNAPSHOT_V2_SCHEMA or record.get("immutable") is not True:
        raise ImmutableGeometrySnapshotError("geometry snapshot schema or immutability invalid")
    expected_digest = record.get("snapshot_sha256")
    if not isinstance(expected_digest, str) or len(expected_digest) != 64:
        raise ImmutableGeometrySnapshotError("geometry snapshot digest missing")
    core = {key: value for key, value in record.items() if key != "snapshot_sha256"}
    recomputed = hashlib.sha256(canonical_json(core)).hexdigest()
    if recomputed != expected_digest:
        raise ImmutableGeometrySnapshotError("geometry snapshot digest mismatch")
    if record.get("mission_id") != mission_id or record.get("attempt") != int(attempt):
        raise ImmutableGeometrySnapshotError("geometry snapshot mission/attempt mismatch")
    identity = geometry.geometry_identity()
    for key in ("world_width_m", "world_height_m", "origin_x_m", "origin_y_m",
                "coordinate_frame", "units", "mission_boundary_m",
                "permitted_subarea", "mission_area_m2", "geometry_source",
                "geometry_version", "baseline_id"):
        expected = identity[key]
        actual = record.get(key)
        if isinstance(expected, tuple):
            expected = list(expected)
        if actual != expected:
            raise ImmutableGeometrySnapshotError(f"geometry snapshot changed: {key}")
    return {"status": "PASS", "snapshot_sha256": expected_digest,
            "mission_id": mission_id, "attempt": int(attempt)}
