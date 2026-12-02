#!/usr/bin/env python3
"""SS-owned, default-disabled R1 seven-adapter integration module.

No pipeline.py or mission_core.py changes. No commands are issued at import or
when disabled. Each adapter preserves the existing V1/V2 evidence security.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import r1_execution_evidence as evidence
import r1_forest_coverage_planner as forest
import r1_planner_waypoint_assignment as wpa
import r1_reusable_navigation as nav
import r1_survey_executor as executor
import ss_world_geometry as wg

R1_INTEGRATION_ENABLED = False
REQUIRED_GATES = tuple(f"G{i}" for i in range(1, 13))
ALLOWED_APPROVAL_SCOPE = "R1_SIMULATION_ONLY"


class IntegrationError(ValueError):
    pass


@dataclass(frozen=True)
class R1ApprovalContext:
    approval_id: str = ""
    scope: str = ""
    gates: dict[str, bool] = field(default_factory=dict)
    verifier_id: str = ""
    retention_root: str = ""
    timestamp_source: str = ""
    expiry_utc: str = ""

    def validate(self) -> dict:
        if not isinstance(self.approval_id, str) or not self.approval_id:
            raise IntegrationError("R1 approval id missing")
        if self.scope != ALLOWED_APPROVAL_SCOPE:
            raise IntegrationError("approval scope is not R1 simulation only")
        missing = [gate for gate in REQUIRED_GATES if self.gates.get(gate) is not True]
        if missing:
            raise IntegrationError(f"R1 gates not satisfied: {missing}")
        for key, value in (("verifier_id", self.verifier_id),
                           ("retention_root", self.retention_root),
                           ("timestamp_source", self.timestamp_source)):
            if not isinstance(value, str) or not value:
                raise IntegrationError(f"approval field missing: {key}")
        if "TEST_ONLY" in self.verifier_id or "TEST_ONLY" in self.timestamp_source:
            raise IntegrationError("test-only approval value in production context")
        return {"approval_id": self.approval_id, "scope": self.scope,
                "gates": list(REQUIRED_GATES)}


# --- Adapter 1: camera provider ------------------------------------------------
def camera_provider(observation: Any, *, uav_id: int, task_id: str,
                    attempt: int, now: float, max_age_s: float = 2.0) -> dict:
    """Adapt one genuine process_camera_frame observation into V2 camera refs."""
    if not isinstance(observation, dict):
        raise IntegrationError("camera observation missing")
    if observation.get("validation_status") != "VALID":
        raise IntegrationError("camera observation is not VALID")
    if observation.get("association_status") != "ASSOCIATED":
        raise IntegrationError("camera observation is not ASSOCIATED")
    camera_index = observation.get("camera_id")
    if not isinstance(camera_index, int) or camera_index + 1 != int(uav_id):
        raise IntegrationError("camera/UAV correlation mismatch")
    raw_sha = observation.get("raw_observation_sha256")
    image = observation.get("original_image")
    if (not isinstance(raw_sha, str) or len(raw_sha) != 64
            or not isinstance(image, dict) or image.get("sha256") != raw_sha):
        raise IntegrationError("altered image evidence")
    provenance = observation.get("source_provenance")
    if (not isinstance(provenance, dict)
            or provenance.get("source") != "opencv_aruco_image_detection"
            or not isinstance(observation.get("detector_parameters"), dict)):
        raise IntegrationError("detector provenance missing")
    try:
        finished = float(observation.get("detector_completed_wall_time"))
    except (TypeError, ValueError) as exc:
        raise IntegrationError("detector timestamp invalid") from exc
    age = float(now) - finished
    if not math.isfinite(age) or age < -1.0 or age > max_age_s:
        raise IntegrationError("stale or invalid camera frame")
    event_id = observation.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        raise IntegrationError("observation event id missing")
    return {
        "raw_camera_refs": [str(image.get("path") or raw_sha)],
        "roi_detection_refs": [f"{observation.get('roi_id')}:{raw_sha[:12]}"],
        "observation_event_ids": [event_id],
        "gps_refs": [] if observation.get("gps") is None else [f"gps:{uav_id}"],
        "confidence": observation.get("confidence"),
        "confidence_status": observation.get("confidence_status", "NOT_AVAILABLE"),
        "detector_started_wall_time": observation.get("detector_started_wall_time"),
        "detector_completed_wall_time": finished,
        "task_correlation": {"task_id": task_id, "attempt": int(attempt),
                             "uav_id": int(uav_id)},
    }


# --- Adapter 2: pose provider --------------------------------------------------
def pose_provider(telemetry: Any, *, uav_id: int, target_enu: tuple[float, float],
                  now: float, tolerance_m: float = 2.0,
                  max_age_s: float = 2.0) -> dict:
    """Adapt passive_telemetry NED position into a verified ENU pose record."""
    if not isinstance(telemetry, dict):
        raise IntegrationError("telemetry missing")
    entry = telemetry.get(int(uav_id))
    if not isinstance(entry, tuple) or len(entry) != 2:
        raise IntegrationError("pose missing")
    ned, stamp = entry
    if not isinstance(ned, (tuple, list)) or len(ned) < 2:
        raise IntegrationError("invalid pose")
    enu = wg.__dict__.get("ned_to_enu")
    if enu is None:
        import mission_core as mc
        enu = mc.ned_to_enu
    position_enu = (float(enu(ned)[0]), float(enu(ned)[1]))
    try:
        age = float(now) - float(stamp)
    except (TypeError, ValueError) as exc:
        raise IntegrationError("pose timestamp invalid") from exc
    if not math.isfinite(age) or age < -1.0 or age > max_age_s:
        raise IntegrationError("stale pose")
    return {"sysid": int(uav_id), "position_enu": position_enu,
            "timestamp": float(stamp), "valid": True,
            "tolerance_m": float(tolerance_m), "max_age_s": float(max_age_s),
            "target_enu": tuple(float(v) for v in target_enu)}


# --- Adapter 3: CBBA assignment ------------------------------------------------
def cbba_assignment_adapter(consumed_item: Any, *, mission_id: str,
                            immutable_snapshot: dict, geometry_snapshot: dict,
                            gcs_pose: tuple[float, float] | None = None,
                            seen_assignments: set[str] | None = None,
                            planner_waypoints: dict | None = None) -> executor.ExecutionAssignment:
    """Build an ExecutionAssignment only from genuine detection-derived CBBA output."""
    if not isinstance(consumed_item, dict):
        raise IntegrationError("CBBA item missing")
    if consumed_item.get("detection_derived") is not True or consumed_item.get("accepted") is not True:
        raise IntegrationError("assignment is not an accepted detection-derived task")
    observation_ids = consumed_item.get("observation_event_ids")
    provenance = consumed_item.get("observation_provenance")
    if (not isinstance(observation_ids, list) or not observation_ids
            or not isinstance(provenance, list) or not provenance):
        raise IntegrationError("observation provenance missing")
    uav_id = int(consumed_item.get("uav_id", 0))
    attempt = int(consumed_item.get("attempt", -1))
    task_id = consumed_item.get("task_id")
    if not isinstance(task_id, str) or not task_id or uav_id <= 0 or attempt < 0:
        raise IntegrationError("assignment identity invalid")
    key = f"{mission_id}:{task_id}:{uav_id}:{attempt}"
    seen = seen_assignments if seen_assignments is not None else set()
    if key in seen:
        raise IntegrationError("duplicate assignment")
    seen.add(key)
    if planner_waypoints is not None:
        wpa.validate(planner_waypoints, mission_id=mission_id, task_id=task_id,
                     uav_id=uav_id, attempt=attempt,
                     geometry_snapshot=immutable_snapshot, gcs_pose_enu=gcs_pose)
    roi = consumed_item.get("roi_id") or task_id
    point = provenance[0].get("enu") if isinstance(provenance[0], dict) else None
    center = (float(point[0]), float(point[1])) if isinstance(point, list) and len(point) >= 2 else (0.0, 0.0)
    return executor.ExecutionAssignment(
        mission_id=mission_id, task_id=task_id, uav_id=uav_id, attempt=attempt,
        roi_id=str(roi), roi_center=center, roi_radius_m=20.0,
        geometry_snapshot=dict(geometry_snapshot), gcs_pose=gcs_pose,
        immutable_snapshot=dict(immutable_snapshot),
        planner_waypoints=dict(planner_waypoints) if planner_waypoints is not None else None)


# --- Adapter 4: executor authorization gate -----------------------------------
def executor_gate(context: R1ApprovalContext, enabled: bool = R1_INTEGRATION_ENABLED) -> dict:
    """Default-disabled gate; never issues commands when closed."""
    if not enabled:
        return {"authorized": False, "reason": "R1 integration disabled",
                "commands_issued": False}
    validated = context.validate()
    return {"authorized": True, "validation": validated, "commands_issued": False,
            "scope": ALLOWED_APPROVAL_SCOPE}


# --- Adapter 5: guarded V2 evidence -------------------------------------------
def guarded_v2_evidence(engine, execution: dict, *, approval_context: R1ApprovalContext,
                        approved_retention_root: str, test_only: bool = False) -> dict:
    """Forward to the hardened adapter with production verifier status enforced."""
    if test_only:
        raise IntegrationError("test_only evidence cannot complete a production R1 task")
    gate = executor_gate(approval_context, enabled=True)
    if not gate["authorized"]:
        raise IntegrationError("R1 approval gate closed")
    evidence_record = execution.get("evidence") if isinstance(execution, dict) else None
    if not isinstance(evidence_record, dict) or evidence_record.get("schema_version") != evidence.V2_SCHEMA:
        raise IntegrationError("evidence is not authoritative V2")
    if evidence_record.get("verifier_status") != "VERIFIED":
        raise IntegrationError("verifier failure: status is not VERIFIED")
    approval = {
        "approvals_present": True,
        "approval_id": approval_context.approval_id,
        "verifier_id": approval_context.verifier_id,
        "approved_retention_root": approved_retention_root,
        "test_only": False,
    }
    return evidence.complete_task_from_execution_evidence(
        engine, execution["evidence_path"],
        expected_mission_id=evidence_record["mission_id"],
        expected_task_id=evidence_record["task_id"],
        expected_uav_id=evidence_record["uav_id"],
        expected_attempt=evidence_record["attempt"],
        approval=approval, test_only=False,
        expected_geometry_snapshot=evidence_record.get("geometry_snapshot"),
        approved_retention_root=approved_retention_root)


# --- Adapter 6: landing evidence ---------------------------------------------
def landing_evidence_adapter(manifest: dict, telemetry: Any, landing_evidence: Any, *,
                             uav_id: int, now: float, altitude_m: float = 10.0,
                             tolerance_m: float = 5.0, max_age_s: float = 5.0) -> dict:
    """Manifest-derived GCS return; independent landing proof; no RTL."""
    path = forest.build_return_path(manifest, altitude_m=altitude_m)
    if path.rtl_used:
        raise IntegrationError("RTL is not an approved return strategy")
    pose = pose_provider(telemetry, uav_id=uav_id, target_enu=path.final_waypoint_enu,
                         now=now, tolerance_m=tolerance_m, max_age_s=max_age_s)
    distance = math.hypot(pose["position_enu"][0] - path.final_waypoint_enu[0],
                          pose["position_enu"][1] - path.final_waypoint_enu[1])
    at_pad = distance <= tolerance_m
    verified = forest.verify_landing(landing_evidence)
    return {"gcs_pose_enu": path.gcs_pose_enu, "final_waypoint_enu": path.final_waypoint_enu,
            "ned_targets": path.ned_targets(altitude_m), "rtl_used": False,
            "at_spawn_pad": at_pad, "distance_m": round(distance, 3),
            "landing_verified": bool(at_pad and verified["landing_verified"]),
            "reason": None if at_pad and verified["landing_verified"] else "LANDING_EVIDENCE_INCOMPLETE"}


# --- Adapter 7: panel status ----------------------------------------------------
def panel_status_adapter(execution: dict | None, verification: dict | None = None) -> dict:
    """Derive displayed status only from guarded, verified completion."""
    if (not isinstance(execution, dict) or execution.get("result") != "COMPLETED"
            or not isinstance(verification, dict) or verification.get("status") != "PASS"
            or verification.get("schema") != evidence.V2_SCHEMA):
        return {"task_execution_verified": False, "survey_execution_verified": False,
                "mission_state": "NOT_VERIFIED", "completed_count": 0,
                "evidence_ref": None}
    return {"task_execution_verified": True, "survey_execution_verified": True,
            "mission_state": "COMPLETED", "completed_count": 1,
            "evidence_ref": verification.get("evidence_sha256")}
