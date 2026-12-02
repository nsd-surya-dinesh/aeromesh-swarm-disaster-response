"""SS MEITY mission core — pure logic, no ROS, no MAVLink commands.

All fixes for the compatibility audit live here so they can be tested offline.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path

# Import existing SS components from whichever filesystem is available.
if os.path.isdir("/mnt/c/Users/umash/aeromesh-swarm-disaster-response"):
    AEROMESH = "/mnt/c/Users/umash/aeromesh-swarm-disaster-response"
    SIMTOOLS = "/mnt/c/Users/umash/robotics-sim-agent"
else:
    AEROMESH = r"C:\Users\umash\aeromesh-swarm-disaster-response"
    SIMTOOLS = r"C:\Users\umash\robotics-sim-agent"
for _p in (AEROMESH, SIMTOOLS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.models import (MissionState, UAV, PointOfInterest, GCS, Vector3D,
                         UAVRole, UAVState)
from core.mission.models import MissionTask, TaskStatus, MissionState as EngineMissionState
from core.mission.engine import MissionExecutionEngine

MIN_RELAYS = 1
BATTERY_WARN = 0.30
BATTERY_RECOVER = 0.20
BATTERY_CRIT = 0.10
MAX_TELEMETRY_AGE_S = 5.0
MIN_TELEMETRY_AGE_S = -1.0  # tolerated future clock skew
# SS integration freshness guard for detection-derived task assignment.
# This is not an organizer-specified threshold.
MAX_OBSERVATION_AGE_S = 10.0


class GuardedMissionExecutionEngine(MissionExecutionEngine):
    """SS-owned fail-closed facade; the shared DroneOS engine is not modified.

    Task start is bookkeeping until an executor supplies explicit completion
    evidence. Unguarded completion is disabled, ownership attempts are fenced,
    and at most one survey task per UAV may be RUNNING.
    """

    def __init__(self, event_bus=None, logger=None, mission_coordinator=None,
                 cbba=None, path_planner=None, vehicle_validator=None):
        super().__init__(event_bus=event_bus, logger=logger,
                         mission_coordinator=mission_coordinator, cbba=cbba,
                         path_planner=path_planner)
        self.vehicle_validator = vehicle_validator
        self.failed_uavs = set()
        self.task_audit = []

    def _audit(self, mission_id, task_id, action, accepted, **details):
        self.task_audit.append({"mission_id": mission_id, "task_id": task_id,
                                "action": action, "accepted": bool(accepted),
                                "timestamp": time.time(),
                                "clock_domain": "WALL_TIME", **details})

    def mark_uav_failed(self, uav_id, reason, evidence=None):
        self.failed_uavs.add(int(uav_id))
        self._audit(None, None, "UAV_FAILED", True, uav_id=int(uav_id),
                    reason=reason, evidence=evidence)

    def recover_uav(self, uav_id, evidence=None):
        self.failed_uavs.discard(int(uav_id))
        self._audit(None, None, "UAV_RECOVERED", True, uav_id=int(uav_id),
                    evidence=evidence)

    def _vehicle_eligible(self, mission, vehicle_id):
        if vehicle_id not in mission.vehicle_ids or vehicle_id in self.failed_uavs:
            return False
        if self.vehicle_validator is None:
            return True
        return bool(self.vehicle_validator(vehicle_id))

    def add_task(self, mission_id, task):
        if any(t.task_id == task.task_id for t in self._missions[mission_id].tasks):
            raise ValueError("duplicate task_id")
        task.payload.setdefault("attempt", 0)
        task.payload.setdefault("assignment_generation", 0)
        task.payload.setdefault("execution_verified", False)
        task.payload.setdefault("completion_evidence", None)
        super().add_task(mission_id, task)
        self._audit(mission_id, task.task_id, "TASK_ADDED", True)

    def assign_task(self, mission_id, task_id, vehicle_id):
        mission = self._missions.get(mission_id)
        task = next((t for t in mission.tasks if t.task_id == task_id), None) if mission else None
        if (mission is None or self.get_state(mission_id) != EngineMissionState.RUNNING
                or task is None or task.status != TaskStatus.READY
                or task.vehicle_id is not None
                or not self._vehicle_eligible(mission, int(vehicle_id))
                or any(dep not in {t.task_id for t in mission.tasks
                                   if t.status == TaskStatus.COMPLETED}
                       for dep in task.dependencies)):
            self._audit(mission_id, task_id, "ASSIGN_TASK", False,
                        uav_id=int(vehicle_id), reason="state_owner_eligibility_or_dependency")
            return False
        task.vehicle_id = int(vehicle_id)
        task.status = TaskStatus.ASSIGNED
        task.payload["assignment_generation"] = int(task.payload.get("assignment_generation", 0)) + 1
        task.payload["attempt"] = task.payload["assignment_generation"]
        self._audit(mission_id, task_id, "ASSIGN_TASK", True,
                    uav_id=int(vehicle_id), attempt=task.payload["attempt"])
        return True

    def start_task(self, mission_id, task_id, expected_attempt=None):
        mission = self._missions.get(mission_id)
        task = next((t for t in mission.tasks if t.task_id == task_id), None) if mission else None
        attempt = task.payload.get("attempt") if task else None
        if (mission is None or self.get_state(mission_id) != EngineMissionState.RUNNING
                or task is None or task.status != TaskStatus.ASSIGNED
                or task.vehicle_id is None
                or (expected_attempt is not None and attempt != expected_attempt)
                or any(t.vehicle_id == task.vehicle_id and t.status == TaskStatus.RUNNING
                       for t in mission.tasks if t.task_id != task_id)):
            self._audit(mission_id, task_id, "START_TASK", False,
                        reason="state_owner_attempt_or_active_task", attempt=attempt)
            return False
        task.status = TaskStatus.RUNNING
        task.payload["started_at"] = time.time()
        task.payload["started_clock_domain"] = "WALL_TIME"
        task.payload["execution_verified"] = False
        self._audit(mission_id, task_id, "START_TASK", True,
                    uav_id=task.vehicle_id, attempt=attempt)
        return True

    def complete_task(self, mission_id, task_id):
        self._audit(mission_id, task_id, "UNGUARDED_COMPLETE_TASK", False,
                    reason="execution_evidence_required")
        return False

    def complete_task_with_evidence(self, mission_id, task_id, owner_id,
                                    attempt, evidence):
        mission = self._missions.get(mission_id)
        task = next((t for t in mission.tasks if t.task_id == task_id), None) if mission else None
        evidence_digest = None
        if isinstance(evidence, dict):
            evidence_digest = hashlib.sha256(json.dumps(
                evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if task is not None and task.status == TaskStatus.COMPLETED:
            existing = task.payload.get("completion_evidence") or {}
            same = existing.get("computed_sha256") == evidence_digest
            self._audit(mission_id, task_id, "COMPLETE_TASK_WITH_EVIDENCE", same,
                        reason="idempotent_replay" if same else "conflicting_completion")
            return same
        if not isinstance(evidence, dict):
            self._audit(mission_id, task_id, "COMPLETE_TASK_WITH_EVIDENCE", False,
                        reason="evidence_not_object")
            return False
        refs = evidence.get("evidence_refs")
        timestamp = evidence.get("timestamp")
        valid_evidence = (evidence.get("result") == "COMPLETED"
                          and evidence.get("execution_verified") is True
                          and isinstance(evidence.get("source"), str) and evidence["source"]
                          and isinstance(refs, list) and refs
                          and all(isinstance(r, str) and r for r in refs)
                          and isinstance(timestamp, (int, float))
                          and math.isfinite(float(timestamp)))
        if (mission is None or self.get_state(mission_id) != EngineMissionState.RUNNING
                or task is None or task.status != TaskStatus.RUNNING
                or task.vehicle_id != int(owner_id)
                or task.payload.get("attempt") != int(attempt)
                or not valid_evidence):
            self._audit(mission_id, task_id, "COMPLETE_TASK_WITH_EVIDENCE", False,
                        reason="state_owner_attempt_or_evidence", owner_id=int(owner_id),
                        attempt=int(attempt))
            return False
        evidence_digest = hashlib.sha256(json.dumps(
            evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        evidence = dict(evidence, computed_sha256=evidence_digest)
        super().complete_task(mission_id, task_id)
        task.payload["completion_evidence"] = evidence
        task.payload["execution_verified"] = True
        task.payload["completed_at"] = time.time()
        self._audit(mission_id, task_id, "COMPLETE_TASK_WITH_EVIDENCE", True,
                    uav_id=int(owner_id), attempt=int(attempt),
                    evidence_sha256=evidence_digest)
        return True

    def complete_mission(self, mission_id):
        mission = self._missions.get(mission_id)
        complete = bool(mission and mission.tasks
                        and all(t.status == TaskStatus.COMPLETED
                                and t.payload.get("execution_verified") is True
                                for t in mission.tasks))
        if not complete:
            self._audit(mission_id, None, "COMPLETE_MISSION", False,
                        reason="all_tasks_require_verified_completion")
            return False
        return super().complete_mission(mission_id)


def ned_to_enu(ned):
    """Convert MAVLink LOCAL_POSITION_NED (x=North, y=East, z=Down) to ENU metres."""
    if ned is None:
        return None
    n, e, d = float(ned[0]), float(ned[1]), float(ned[2])
    return (e, n, -d)


def roi_identity_map(gt):
    """Map ArUco marker id -> authoritative ROI identity and activation time."""
    aruco_to_roi = {}
    activation = {}
    for r in gt.get("rois", []):
        marker = r.get("marker", {})
        aruco = int(marker.get("aruco_id", r.get("index", -1)))
        aruco_to_roi[aruco] = r.get("id", "roi_%d" % aruco)
        activation[aruco] = float(r.get("appear_s", 0.0))
    return aruco_to_roi, activation


def fresh_value(store, key, now=None, max_age=MAX_TELEMETRY_AGE_S):
    """Return a value only if its timestamp is fresh. store[key] = (value, ts)."""
    now = time.time() if now is None else now
    item = store.get(key)
    if not item:
        return None
    value, ts = item
    try:
        ts = float(ts)
        current = float(now)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or not math.isfinite(current):
        return None
    if current - ts < MIN_TELEMETRY_AGE_S or current - ts > float(max_age):
        return None
    return value


def battery_state(ratio, now=None, max_age=MAX_TELEMETRY_AGE_S, source="MAVLINK"):
    """Software-only battery decision state with hysteresis thresholds."""
    if ratio is None:
        return "TELEMETRY_INVALID"
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        return "TELEMETRY_INVALID"
    if not math.isfinite(ratio) or not 0.0 <= ratio <= 1.0:
        return "TELEMETRY_INVALID"
    if ratio <= BATTERY_CRIT:
        return "LANDING_REQUIRED"
    if ratio <= BATTERY_RECOVER:
        return "SAFE_RETURN_ELIGIBLE"
    if ratio <= BATTERY_WARN:
        return "RECOVERY_REQUIRED"
    return "NORMAL"


def select_relay(ms, battery_store, now=None):
    """Dynamic relay: highest-battery operational UAV with fresh valid position."""
    candidates = []
    for uid, uav in ms.uavs.items():
        if not uav.is_operational():
            continue
        pos = (uav.position.x, uav.position.y)
        if pos == (0.0, 0.0):
            continue
        bat = fresh_value(battery_store, uid, now=now)
        if bat is None:
            continue
        candidates.append((bat, uid))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


def build_mission_state(gt, positions_enu=None, battery_store=None, now=None,
                        min_relays=MIN_RELAYS, sysids=None):
    """Build MissionState with ENU positions and dynamic relay selection."""
    positions_enu = positions_enu or {}
    battery_store = battery_store or {}
    ms = MissionState()
    gcs_pose = gt.get("gcs", {}).get("pose_enu", [-615.0, 0.0, 0.0])
    ms.gcs = GCS(position=Vector3D(float(gcs_pose[0]), float(gcs_pose[1]), 0.0))
    for i in (sysids if sysids is not None else range(1, 5)):
        u = UAV(id=int(i))
        u.role = UAVRole.SCOUT
        u.state = UAVState.IDLE
        p = positions_enu.get(i)
        if p:
            try:
                coords = [float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0]
            except (TypeError, ValueError, IndexError):
                coords = []
            if len(coords) == 3 and all(math.isfinite(v) for v in coords):
                u.position = Vector3D(*coords)
        bat = fresh_value(battery_store, i, now=now)
        if bat is not None:
            try:
                bat = float(bat)
            except (TypeError, ValueError):
                bat = None
            if bat is not None and math.isfinite(bat) and 0.0 <= bat <= 1.0:
                u.battery_level = bat
        ms.uavs[i] = u
    relay = select_relay(ms, battery_store, now=now)
    if relay is None:
        raise RuntimeError("no eligible relay; min_relays=%d not satisfied" % min_relays)
    for _ in range(min_relays):
        ms.uavs[relay].role = UAVRole.RELAY
    for r in gt.get("rois", []):
        marker = r.get("marker", {})
        aruco = int(marker.get("aruco_id", r.get("index", -1)))
        enu = r.get("enu", [0.0, 0.0])
        poi = PointOfInterest(id=aruco, position=Vector3D(float(enu[0]), float(enu[1]), 0.0),
                              priority=1.0, survey_duration=30.0)
        poi.discovery_time = float(r.get("appear_s", 0.0))
        ms.pois[aruco] = poi
    return ms, relay


def validate_observation(ev, activation, sim_now=None,
                         max_observation_age_s=MAX_OBSERVATION_AGE_S,
                         aruco_to_roi=None, require_gps=False,
                         require_corners=False, image_size=None,
                         strict_evidence=False):
    """Return (valid, reason) for one observation without mutating it."""
    if not isinstance(ev, dict):
        return False, "invalid_observation"
    if strict_evidence and sim_now is None:
        return False, "missing_sim_now"
    if ev.get("association_status") != "ASSOCIATED":
        return False, "not_associated"
    if ev.get("validation_status") != "VALID":
        return False, "validation_rejected"
    event_id = ev.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return False, "missing_event_id"
    try:
        aruco = int(ev.get("aruco_id", -1))
    except (TypeError, ValueError):
        return False, "invalid_aruco_id"
    if aruco not in activation:
        return False, "unknown_aruco_id"
    if aruco_to_roi is not None and aruco not in aruco_to_roi:
        return False, "unknown_aruco_id"
    try:
        sim_t = float(ev.get("simulation_time_s"))
    except (TypeError, ValueError):
        return False, "invalid_simulation_time"
    if not math.isfinite(sim_t):
        return False, "invalid_simulation_time"
    if sim_t < float(activation.get(aruco, 0.0)):
        return False, "pre_activation"
    if sim_now is not None and max_observation_age_s is not None:
        try:
            current_sim_t = float(sim_now)
        except (TypeError, ValueError):
            raise ValueError("sim_now must be finite")
        if not math.isfinite(current_sim_t):
            raise ValueError("sim_now must be finite")
        if current_sim_t - sim_t > float(max_observation_age_s):
            return False, "stale_observation"
        if sim_t > current_sim_t + 1.0:
            return False, "future_timestamp"
    raw_sha = ev.get("raw_observation_sha256")
    if (not isinstance(raw_sha, str) or len(raw_sha) != 64
            or any(c not in "0123456789abcdef" for c in raw_sha.lower())):
        return False, "invalid_raw_sha256"
    if strict_evidence:
        require_gps = True
        require_corners = True
        provenance = ev.get("source_provenance")
        if (not isinstance(provenance, dict)
                or provenance.get("source") != "opencv_aruco_image_detection"
                or not isinstance(ev.get("detector_parameters"), dict)):
            return False, "missing_detector_provenance"
        image = ev.get("original_image")
        if not isinstance(image, dict):
            return False, "missing_original_image"
        if image.get("sha256") != raw_sha:
            return False, "original_image_hash_mismatch"
        width, height = image.get("width"), image.get("height")
        if (not isinstance(width, int) or isinstance(width, bool) or width <= 0
                or not isinstance(height, int) or isinstance(height, bool) or height <= 0
                or not isinstance(image.get("encoding"), str) or not image.get("encoding")):
            return False, "invalid_image_metadata"
        image_size = (width, height)
        try:
            captured = float(ev.get("capture_wall_time"))
        except (TypeError, ValueError):
            return False, "missing_capture_wall_time"
        if not math.isfinite(captured):
            return False, "invalid_capture_wall_time"
        confidence = ev.get("detection_confidence")
        status = ev.get("confidence_status")
        if confidence is None:
            if status != "NOT_AVAILABLE":
                return False, "confidence_status_mismatch"
        elif (not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
              or not math.isfinite(float(confidence)) or not 0.0 <= confidence <= 1.0
              or status != "PROVIDED"):
            return False, "invalid_confidence"
        image_path = image.get("path")
        if not isinstance(image_path, str) or not image_path:
            return False, "missing_image_path"
        try:
            actual = hashlib.sha256(Path(image_path).read_bytes()).hexdigest()
        except OSError:
            return False, "original_image_unreadable"
        if actual != raw_sha:
            return False, "original_image_content_mismatch"
    if require_gps:
        gps = ev.get("gps")
        if not isinstance(gps, dict):
            return False, "missing_gps"
        try:
            lat_raw = float(gps["lat"])
            lon_raw = float(gps["lon"])
            alt = float(gps["alt"])
            fix = int(gps.get("fix_type", 0))
        except (KeyError, TypeError, ValueError):
            return False, "invalid_gps"
        if gps.get("source") == "MAVLINK_GPS_RAW_INT":
            lat = lat_raw / 1e7
            lon = lon_raw / 1e7
        else:
            lat = float(gps.get("lat_deg", lat_raw))
            lon = float(gps.get("lon_deg", lon_raw))
        if fix < 3 or not all(math.isfinite(v) for v in (lat, lon, alt)):
            return False, "invalid_gps"
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return False, "invalid_gps"
        gps_t = gps.get("telemetry_sim_time_s")
        if gps_t is not None:
            try:
                gps_t = float(gps_t)
            except (TypeError, ValueError):
                return False, "invalid_gps_timestamp"
            if not math.isfinite(gps_t) or abs(gps_t - sim_t) > 2.0:
                return False, "gps_timestamp_mismatch"
    if require_corners:
        corners = ev.get("source_provenance", {}).get("corners")
        if not isinstance(corners, list) or len(corners) != 4:
            return False, "invalid_corners"
        for point in corners:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                return False, "invalid_corners"
            try:
                x, y = float(point[0]), float(point[1])
            except (TypeError, ValueError):
                return False, "invalid_corners"
            if not (math.isfinite(x) and math.isfinite(y)):
                return False, "invalid_corners"
            if image_size is not None:
                w, h = image_size
                if not (0 <= x <= w and 0 <= y <= h):
                    return False, "corners_out_of_bounds"
    return True, None


def cbba_consume(ms, events, aruco_to_roi, engine, mission_id, activation,
                 battery_store=None, now=None, sim_now=None,
                 max_observation_age_s=MAX_OBSERVATION_AGE_S,
                 seen_event_ids=None, strict_evidence=False):
    """Run CBBA only from accepted camera observations.

    Ground truth supplies identity/activation metadata and the known mission map,
    but an ROI becomes an assignable task only after a genuine associated event.
    Duplicate, malformed, pre-activation and stale observations are rejected.
    """
    from swarm.task_allocation import CBBATaskAllocator

    battery_store = battery_store or {}
    excluded = set()
    for uid in ms.uavs:
        bat = fresh_value(battery_store, uid, now=now)
        if battery_state(bat, now=now) in ("RECOVERY_REQUIRED", "SAFE_RETURN_ELIGIBLE",
                                           "LANDING_REQUIRED", "TELEMETRY_INVALID"):
            excluded.add(uid)
            ms.uavs[uid].role = UAVRole.CHARGING

    accepted_events = []
    rejected_events = []
    if seen_event_ids is None:
        seen_event_ids = set()
    event_ids_by_aruco = {}
    events_by_aruco = {}
    first_detection_time = {}

    def reject(ev, reason):
        rejected_events.append({"event_id": ev.get("event_id") if isinstance(ev, dict) else None,
                                "aruco_id": ev.get("aruco_id") if isinstance(ev, dict) else None,
                                "reason": reason})

    for ev in events:
        event_id = ev.get("event_id") if isinstance(ev, dict) else None
        if isinstance(event_id, str) and event_id and event_id in seen_event_ids:
            reject(ev, "duplicate_event_id")
            continue
        image_size = None
        if strict_evidence and isinstance(ev, dict):
            image = ev.get("original_image") or {}
            image_size = (image.get("width"), image.get("height"))
        valid, reason = validate_observation(
            ev, activation, sim_now=sim_now,
            max_observation_age_s=max_observation_age_s,
            aruco_to_roi=aruco_to_roi, require_gps=strict_evidence,
            require_corners=strict_evidence, image_size=image_size,
            strict_evidence=strict_evidence)
        if not valid:
            reject(ev, reason)
            continue
        aruco = int(ev["aruco_id"])
        if aruco not in ms.pois:
            reject(ev, "unknown_aruco_id")
            continue
        if isinstance(event_id, str) and event_id:
            seen_event_ids.add(event_id)
        sim_t = float(ev["simulation_time_s"])
        accepted_events.append(ev)
        event_ids_by_aruco.setdefault(aruco, []).append(event_id)
        events_by_aruco.setdefault(aruco, []).append(ev)
        previous = first_detection_time.get(aruco)
        if previous is None or sim_t < previous:
            first_detection_time[aruco] = sim_t

    # Critical provenance gate: never allocate ground-truth-only POIs.
    # Keep the known map intact so later genuine detections can be consumed.
    known_pois = ms.pois
    detected_ids = set(first_detection_time)
    ms.pois = {aruco: poi for aruco, poi in known_pois.items()
               if aruco in detected_ids}
    for aruco, sim_t in first_detection_time.items():
        ms.pois[aruco].discovery_time = sim_t

    if not accepted_events:
        ms.pois = known_pois
        return {"winners": {}, "bids": {}, "consumed": [],
                "excluded_uavs": sorted(excluded),
                "rejected_events": rejected_events,
                "retryable_event_ids": [],
                "detection_derived": True}

    try:
        allocator = CBBATaskAllocator(ms, max_bundle_size=4)
        allocator.run_cbba_allocation()
    finally:
        ms.pois = known_pois

    mission = engine._missions.get(mission_id)
    if mission is None:
        raise RuntimeError("mission not found in engine")

    consumed = []
    consumed_arucos = set()
    retryable_event_ids = []
    for aruco, uid in sorted(allocator.winning_agents.items()):
        if uid is None or uid < 0 or uid in excluded:
            retryable_event_ids.extend(event_ids_by_aruco.get(aruco, []))
            continue
        roi_id = aruco_to_roi.get(aruco, "aruco_%d" % aruco)
        task_id = roi_id if str(roi_id).startswith("roi_") else "roi_%s" % roi_id
        provenance = events_by_aruco.get(aruco, [])
        event_ids = event_ids_by_aruco.get(aruco, [])
        existing = next((t for t in mission.tasks if t.task_id == task_id), None)
        start_required = False
        if existing is None:
            poi = ms.pois[aruco]
            engine.add_task(mission_id, MissionTask(
                task_id=task_id, task_type="survey_roi",
                payload={"aruco_id": aruco, "roi_id": roi_id,
                         "activation_s": activation.get(aruco),
                         "observation_event_ids": event_ids,
                         "observations": provenance,
                         "execution_mode": "BOOKKEEPING_ONLY",
                         "task_execution_verified": False,
                         "survey_plan": {"roi_id": roi_id,
                                         "target_enu": [poi.position.x, poi.position.y],
                                         "survey_duration_s": poi.survey_duration,
                                         "sequence": len(mission.tasks),
                                         "executable": False}}))
            existing = next(t for t in mission.tasks if t.task_id == task_id)
            ok = engine.assign_task(mission_id, task_id, int(uid))
            action = "ASSIGNED" if ok else "ASSIGN_REJECTED"
            start_required = ok
        else:
            known_ids = set(existing.payload.get("observation_event_ids", []))
            merged = [e for e in provenance if e.get("event_id") not in known_ids]
            existing.payload.setdefault("observations", []).extend(merged)
            existing.payload["observation_event_ids"] = list(
                dict.fromkeys(existing.payload.get("observation_event_ids", []) + event_ids))
            if existing.status == TaskStatus.READY and existing.vehicle_id is None:
                ok = engine.assign_task(mission_id, task_id, int(uid))
                action = "ASSIGN_RETRIED" if ok else "ASSIGN_REJECTED"
                start_required = ok
            elif existing.vehicle_id == int(uid) and existing.status == TaskStatus.ASSIGNED:
                ok, action, start_required = True, "EXISTING_ASSIGNED", True
            elif existing.vehicle_id == int(uid) and existing.status == TaskStatus.RUNNING:
                ok, action, start_required = True, "EXISTING_RUNNING", False
            elif existing.vehicle_id == int(uid) and existing.status == TaskStatus.COMPLETED:
                ok, action, start_required = True, "EXISTING_COMPLETED", False
            elif existing.status == TaskStatus.FAILED:
                ok, action = False, "FAILED_REQUIRES_REASSIGNMENT"
            else:
                ok, action = False, "TASK_CONFLICT"
        if ok:
            consumed_arucos.add(aruco)
        else:
            retryable_event_ids.extend(event_ids)
        consumed.append({"task_id": task_id, "aruco_id": aruco, "uav_id": int(uid),
                         "accepted": bool(ok), "action": action,
                         "start_required": start_required,
                         "attempt": existing.payload.get("attempt"),
                         "detection_derived": True,
                         "observation_event_ids": event_ids,
                         "observation_provenance": provenance})
    for aruco in first_detection_time:
        if aruco not in consumed_arucos:
            retryable_event_ids.extend(event_ids_by_aruco.get(aruco, []))
    return {"winners": dict(allocator.winning_agents),
            "bids": dict(allocator.winning_bids),
            "consumed": consumed,
            "retryable_event_ids": list(dict.fromkeys(retryable_event_ids)),
            "excluded_uavs": sorted(excluded),
            "rejected_events": rejected_events,
            "detection_derived": True}


def reassign_task(engine, mission_id: str, task_id: str, new_vehicle_id: int,
                  reason: str, now: float | None = None,
                  failure_evidence: dict | None = None,
                  eligible_vehicle_ids=None) -> dict:
    """Fence a failed owner and reassign through the guarded SS engine."""
    now = time.time() if now is None else float(now)
    if not math.isfinite(now):
        return {"status": "REASSIGNMENT_REJECTED", "reason": "invalid_timestamp"}
    mission = engine._missions.get(mission_id)
    task = next((t for t in mission.tasks if t.task_id == task_id), None) if mission else None

    def rejected(why):
        if hasattr(engine, "_audit"):
            engine._audit(mission_id, task_id, "REASSIGN_TASK", False, reason=why,
                          from_uav=task.vehicle_id if task else None,
                          to_uav=int(new_vehicle_id))
        return {"status": "REASSIGNMENT_REJECTED", "reason": why}

    if mission is None or task is None:
        return rejected("task_or_mission_not_found")
    if not isinstance(engine, GuardedMissionExecutionEngine):
        return rejected("guarded_engine_required")
    if engine.get_state(mission_id) != EngineMissionState.RUNNING:
        return rejected("mission_not_running")
    if task.status == TaskStatus.COMPLETED:
        return rejected("completed_task_cannot_be_reassigned")
    if task.vehicle_id is None:
        return rejected("missing_previous_owner")
    if (not isinstance(failure_evidence, dict)
            or not isinstance(failure_evidence.get("source"), str)
            or not failure_evidence.get("source")
            or not isinstance(failure_evidence.get("reason"), str)
            or not failure_evidence.get("reason")):
        return rejected("failure_evidence_required")
    provenance = list(task.payload.get("observations", []))
    if not provenance:
        return rejected("missing_observation_provenance")
    if (int(new_vehicle_id) not in mission.vehicle_ids
            or int(new_vehicle_id) in engine.failed_uavs
            or (eligible_vehicle_ids is not None
                and int(new_vehicle_id) not in set(eligible_vehicle_ids))):
        return rejected("ineligible_vehicle")
    completed_ids = {t.task_id for t in mission.tasks if t.status == TaskStatus.COMPLETED}
    if any(dep not in completed_ids for dep in task.dependencies):
        return rejected("dependencies_not_completed")
    previous_owner = task.vehicle_id
    previous_status = task.status
    previous_attempt = task.payload.get("attempt")
    previous_generation = task.payload.get("assignment_generation")
    engine.mark_uav_failed(previous_owner, reason, failure_evidence)
    task.vehicle_id = None
    task.status = TaskStatus.READY
    try:
        accepted = engine.assign_task(mission_id, task_id, int(new_vehicle_id))
    except Exception as exc:
        task.vehicle_id = previous_owner
        task.status = TaskStatus.FAILED
        task.payload["attempt"] = previous_attempt
        task.payload["assignment_generation"] = previous_generation
        return rejected("engine_exception:%s" % type(exc).__name__)
    if not accepted:
        task.vehicle_id = previous_owner
        task.status = TaskStatus.FAILED
        task.payload["attempt"] = previous_attempt
        task.payload["assignment_generation"] = previous_generation
        return rejected("engine_rejected")
    history = task.payload.setdefault("reassignment_history", [])
    history.append({"from_uav": previous_owner, "to_uav": int(new_vehicle_id),
                    "from_status": previous_status.value, "from_attempt": previous_attempt,
                    "to_attempt": task.payload.get("attempt"), "reason": reason,
                    "failure_evidence": failure_evidence,
                    "timestamp": now, "clock_domain": "WALL_TIME",
                    "observation_event_ids": [e.get("event_id") for e in provenance]})
    engine._audit(mission_id, task_id, "REASSIGN_TASK", True,
                  from_uav=previous_owner, to_uav=int(new_vehicle_id),
                  from_attempt=previous_attempt, to_attempt=task.payload.get("attempt"))
    return {"status": "REASSIGNED", "task_id": task_id,
            "from_uav": previous_owner, "to_uav": int(new_vehicle_id),
            "from_attempt": previous_attempt, "to_attempt": task.payload.get("attempt"),
            "reason": reason, "timestamp": now,
            "observation_event_ids": [e.get("event_id") for e in provenance],
            "provenance_preserved": True, "previous_owner_fenced": True}


def build_network_nodes(positions_enu, gcs_enu):
    """Use live ENU positions; return None if no valid data (fail-closed)."""
    nodes = {}
    for uid, p in positions_enu.items():
        if p is None:
            continue
        nodes["uav%d" % uid] = (float(p[0]), float(p[1]))
    if gcs_enu:
        nodes["GCS"] = (float(gcs_enu[0]), float(gcs_enu[1]))
    if len(nodes) < 2:
        return None
    return nodes
