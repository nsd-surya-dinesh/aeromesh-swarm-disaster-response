#!/usr/bin/env python3
"""SS-owned genuine survey executor with authoritative V2 evidence output.

No runtime, connection or command is issued at import or by offline tests.
Completion evidence is produced only from verified arrivals, retained camera
evidence and operator-supplied timestamp/verifier metadata.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import ss_world_geometry as wg
import r1_planner_waypoint_assignment as wpa
from r1_survey_pattern import SurveyPatternPlanner, SurveyPlan

V2_SCHEMA = "SS_R1_EXECUTION_EVIDENCE_V2"


class ExecutorApprovalError(ValueError):
    pass


class ExecutionError(ValueError):
    pass


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def v2_digest(record: dict) -> str:
    core = {key: item for key, item in record.items()
            if key not in ("canonical_sha256", "computed_sha256")}
    return hashlib.sha256(canonical_json(core)).hexdigest()


@dataclass(frozen=True)
class ExecutionAssignment:
    mission_id: str
    task_id: str
    uav_id: int
    attempt: int
    roi_id: str
    roi_center: tuple[float, float]
    roi_radius_m: float
    geometry_snapshot: dict
    subarea: tuple[float, float, float, float] | None = None
    gcs_pose: tuple[float, float] | None = None
    immutable_snapshot: dict | None = None
    planner_waypoints: dict | None = None


class SurveyExecutor:
    """Execute one authorized survey ROI through fail-closed SS interfaces."""

    def __init__(self, geometry, planner: SurveyPatternPlanner,
                 nav_wrapper, *, executor_id: str,
                 executor_version: str = "SS_R1_EXECUTOR_V0") -> None:
        self.geometry = geometry
        self.planner = planner
        self.nav = nav_wrapper
        self.executor_id = executor_id
        self.executor_version = executor_version

    def _validate_assignment(self, assignment: ExecutionAssignment, engine) -> dict:
        for name in ("mission_id", "task_id", "roi_id"):
            if not isinstance(getattr(assignment, name), str) or not getattr(assignment, name):
                raise ExecutionError(f"{name} missing")
        if not isinstance(assignment.uav_id, int) or assignment.uav_id <= 0:
            raise ExecutionError("uav_id must be a positive integer")
        if not isinstance(assignment.attempt, int) or assignment.attempt < 0:
            raise ExecutionError("attempt must be non-negative")
        if assignment.immutable_snapshot is not None:
            wg.verify_immutable_snapshot(
                assignment.immutable_snapshot, self.geometry,
                mission_id=assignment.mission_id, attempt=assignment.attempt)
        elif assignment.geometry_snapshot.get("immutable") is not True:
            raise ExecutionError("geometry snapshot must be immutable")
        if assignment.planner_waypoints is not None:
            gcs = assignment.gcs_pose or self.geometry.gcs_pose_enu()
            try:
                wpa.validate(
                    assignment.planner_waypoints,
                    mission_id=assignment.mission_id, task_id=assignment.task_id,
                    uav_id=assignment.uav_id, attempt=assignment.attempt,
                    geometry_snapshot=(assignment.immutable_snapshot
                                       or assignment.geometry_snapshot),
                    gcs_pose_enu=gcs)
            except wpa.WaypointAssignmentError as exc:
                raise ExecutionError(f"planner waypoint assignment invalid: {exc}") from exc
        identity = self.geometry.geometry_identity()
        for key in ("world_width_m", "world_height_m", "coordinate_frame",
                    "geometry_version"):
            if assignment.geometry_snapshot.get(key) != identity[key]:
                raise ExecutionError(f"geometry snapshot mismatch: {key}")
        mission = engine._missions.get(assignment.mission_id) if engine else None
        task = next((item for item in mission.tasks
                     if item.task_id == assignment.task_id), None) if mission else None
        if mission is None or task is None:
            raise ExecutionError("mission or task not found")
        if task.vehicle_id != assignment.uav_id:
            raise ExecutionError("UAV ownership mismatch")
        if task.payload.get("attempt") != assignment.attempt:
            raise ExecutionError("stale execution attempt")
        if task.status.value != "running":
            raise ExecutionError("task is not RUNNING")
        return self.nav.validate_assignment(
            mission_id=assignment.mission_id, task_id=assignment.task_id,
            uav_id=assignment.uav_id, attempt=assignment.attempt,
            geometry_snapshot=assignment.geometry_snapshot)

    @staticmethod
    def _timestamp(value: Any, name: str) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise ExecutionError(f"{name} must be numeric") from exc
        if not math.isfinite(result) or result <= 0:
            raise ExecutionError(f"{name} must be finite and positive")
        return result

    @staticmethod
    def _metadata(metadata: dict | None) -> dict:
        if not isinstance(metadata, dict):
            raise ExecutionError("real evidence metadata unavailable")
        required = ("timestamp_source", "clock_domain", "producer_id",
                    "verifier_id", "verifier_status", "classification",
                    "retention_root")
        for key in required:
            value = metadata.get(key)
            if not isinstance(value, str) or not value:
                raise ExecutionError(f"real evidence metadata missing: {key}")
        if metadata["timestamp_source"] != metadata["clock_domain"]:
            raise ExecutionError("timestamp source and clock domain mismatch")
        if metadata["verifier_status"] != "VERIFIED":
            raise ExecutionError("verifier has not approved evidence")
        return dict(metadata)

    def _build_evidence(self, *, assignment: ExecutionAssignment, plan: SurveyPlan,
                        started_at: float, completed_at: float,
                        camera: dict, arrivals: list[dict], retention_dir: Path,
                        metadata: dict, result: str, reason: str | None,
                        now: float) -> tuple[dict, Path]:
        if not (0 < started_at < completed_at <= now):
            raise ExecutionError("invalid execution timestamp ordering")
        snapshot = (assignment.immutable_snapshot
                    if assignment.immutable_snapshot is not None
                    else dict(assignment.geometry_snapshot))
        record = {
            "schema_version": V2_SCHEMA,
            "mission_id": assignment.mission_id,
            "task_id": assignment.task_id,
            "uav_id": assignment.uav_id,
            "attempt": assignment.attempt,
            "executor_id": self.executor_id,
            "executor_version": self.executor_version,
            "result": result,
            "roi_id": assignment.roi_id,
            "started_at": started_at,
            "completed_at": completed_at,
            "timestamp_source": metadata["timestamp_source"],
            "clock_domain": metadata["clock_domain"],
            "raw_camera_refs": list(camera.get("raw_camera_refs", [])),
            "roi_detection_refs": list(camera.get("roi_detection_refs", [])),
            "gps_refs": list(camera.get("gps_refs", [])),
            "evidence_file_path": "",
            "retention_root": metadata["retention_root"],
            "producer_id": metadata["producer_id"],
            "verifier_id": metadata["verifier_id"],
            "verifier_status": metadata["verifier_status"],
            "confidence": camera.get("confidence"),
            "confidence_status": (camera.get("confidence_status")
                                  or "NOT_AVAILABLE"),
            "failure_reason": reason,
            "geometry_snapshot": dict(snapshot),
            "arrival_verified": all(bool(item.get("verified")) for item in arrivals),
            "coverage": {
                "covered_cells": plan.covered_cells,
                "total_cells": plan.total_cells,
                "unvisited_cells": plan.unvisited_cells,
                "claimed_complete_coverage": False,
            },
            "endurance_ok": plan.endurance_ok,
            "return_feasible": bool(plan.return_feasible.get("feasible")),
            "observation_event_ids": list(camera.get("observation_event_ids", [])),
            "pose_arrival_refs": [item.get("evidence_ref", "POSE")
                                  for item in arrivals],
            "classification": metadata["classification"],
        }
        if assignment.planner_waypoints is not None:
            record["extensions"] = {wpa.SCHEMA: dict(assignment.planner_waypoints)}
        retention_dir.mkdir(parents=True, exist_ok=True)
        path = retention_dir / (
            f"{assignment.mission_id}_{assignment.task_id}_attempt{assignment.attempt}.json")
        record["evidence_file_path"] = str(path)
        record["canonical_sha256"] = v2_digest(record)
        path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n",
                        encoding="utf-8")
        return record, path

    def execute(self, assignment: ExecutionAssignment, *, engine,
                pose_provider: Callable[[int, tuple[float, float], float], dict | None],
                camera_provider: Callable[[ExecutionAssignment], dict],
                retention_dir: str | Path,
                started_at: float, now: float,
                evidence_metadata: dict | None) -> dict:
        validation = self._validate_assignment(assignment, engine)
        metadata = self._metadata(evidence_metadata)
        if Path(metadata["retention_root"]).resolve() != Path(retention_dir).resolve():
            raise ExecutionError("retention_root does not match retention directory")
        start = self._timestamp(started_at, "started_at")
        current = self._timestamp(now, "now")
        plan = self.planner.plan(
            mission_id=assignment.mission_id, task_id=assignment.task_id,
            uav_id=assignment.uav_id, attempt=assignment.attempt,
            roi_id=assignment.roi_id, roi_center=assignment.roi_center,
            roi_radius_m=assignment.roi_radius_m,
            geometry_snapshot=assignment.geometry_snapshot,
            subarea=assignment.subarea, gcs_pose=assignment.gcs_pose)
        if not plan.endurance_ok:
            return self._failure(assignment, plan, start, current,
                                 camera_provider, [], retention_dir, metadata,
                                 "ROUTE_EXCEEDS_ENDURANCE")
        if plan.unvisited_cells > 0:
            return self._failure(assignment, plan, start, current,
                                 camera_provider, [], retention_dir, metadata,
                                 "PARTIAL_COVERAGE")

        prepared = [self.nav.prepare_command(
            "POSITION_TARGET", {"target_enu": list(point)},
            mission_id=assignment.mission_id, task_id=assignment.task_id,
            uav_id=assignment.uav_id, attempt=assignment.attempt)
            for point in plan.waypoints]
        assert all(item.get("ack_is_arrival") is False for item in prepared)

        arrivals: list[dict] = []
        for index, point in enumerate(plan.waypoints):
            pose = pose_provider(assignment.uav_id, point, current)
            if not isinstance(pose, dict):
                return self._failure(assignment, plan, start, current,
                                     camera_provider, arrivals, retention_dir,
                                     metadata, "MISSING_POSE_EVIDENCE")
            if pose.get("interrupted") is True:
                return self._failure(assignment, plan, start, current,
                                     camera_provider, arrivals, retention_dir,
                                     metadata, "EXECUTION_INTERRUPTED")
            if pose.get("valid") is not True:
                return self._failure(assignment, plan, start, current,
                                     camera_provider, arrivals, retention_dir,
                                     metadata, "POSE_NOT_VALID")
            arrival = self.nav.verify_arrival(
                target_enu=point, observed_enu=tuple(pose.get("position_enu", ())),
                observed_sysid=pose.get("sysid"), observed_time=pose.get("timestamp"),
                now=current, tolerance_m=pose.get("tolerance_m", 2.0),
                max_age_s=pose.get("max_age_s", 2.0))
            arrivals.append(dict(arrival, evidence_ref=f"POSE_{index}"))
            if not arrival["verified"]:
                return self._failure(assignment, plan, start, current,
                                     camera_provider, arrivals, retention_dir,
                                     metadata, f"ARRIVAL_FAILED_{arrival['reason']}")

        camera = camera_provider(assignment)
        if (not isinstance(camera, dict) or not camera.get("raw_camera_refs")
                or not camera.get("roi_detection_refs")
                or not camera.get("observation_event_ids")):
            return self._failure(assignment, plan, start, current,
                                 lambda _assignment: camera or {}, arrivals,
                                 retention_dir, metadata, "MISSING_CAMERA_EVIDENCE")
        for key in ("raw_camera_refs", "roi_detection_refs", "observation_event_ids",
                    "gps_refs"):
            for reference in camera.get(key, []):
                if not isinstance(reference, str) or not reference:
                    raise ExecutionError(f"invalid camera evidence reference: {key}")

        completed_at = self._timestamp((start + current) / 2.0, "completed_at")
        record, path = self._build_evidence(
            assignment=assignment, plan=plan, started_at=start,
            completed_at=completed_at, camera=camera, arrivals=arrivals,
            retention_dir=retention_dir, metadata=metadata, result="COMPLETED",
            reason=None, now=current)
        return {"status": "COMPLETED", "result": "COMPLETED", "evidence": record,
                "evidence_path": str(path), "plan": plan.summary(),
                "prepared_command_count": len(prepared),
                "ack_is_arrival": False, "task_identity": validation}

    def _failure(self, assignment, plan, started_at, current,
                 camera_provider, arrivals, retention_dir, metadata,
                 reason: str) -> dict:
        camera = camera_provider(assignment) if callable(camera_provider) else {}
        if not isinstance(camera, dict):
            camera = {}
        record, path = self._build_evidence(
            assignment=assignment, plan=plan, started_at=started_at,
            completed_at=(started_at + current) / 2.0, camera=camera,
            arrivals=arrivals, retention_dir=retention_dir, metadata=metadata,
            result="FAILED", reason=reason, now=current)
        return {"status": "FAILED", "result": "FAILED", "evidence": record,
                "evidence_path": str(path), "reason": reason,
                "plan": plan.summary()}

    def submit_completion(self, engine, execution: dict, *, approval: dict,
                          complete_fn=None) -> dict:
        """Only guarded completion, gated by explicit operator approval."""
        if not isinstance(approval, dict) or approval.get("approvals_present") is not True:
            raise ExecutorApprovalError("operator approvals missing")
        if approval.get("verifier_id") != execution["evidence"]["verifier_id"]:
            raise ExecutorApprovalError("verifier identity mismatch")
        if execution.get("result") != "COMPLETED":
            raise ExecutorApprovalError("incomplete execution cannot be submitted")
        evidence_path = Path(execution["evidence_path"])
        if not evidence_path.is_file():
            raise ExecutorApprovalError("retained evidence file unavailable")
        if complete_fn is None:
            import r1_execution_evidence as adapter
            complete_fn = adapter.complete_task_from_execution_evidence
        record = execution["evidence"]
        return complete_fn(
            engine, evidence_path,
            expected_mission_id=record["mission_id"],
            expected_task_id=record["task_id"],
            expected_uav_id=record["uav_id"],
            expected_attempt=record["attempt"],
            approval=approval,
            test_only=bool(approval.get("test_only")),
            expected_geometry_snapshot=record.get("geometry_snapshot"),
            approved_retention_root=approval.get("retention_root"))


def verify_evidence_record(record: dict, path: str | Path) -> dict:
    """Recompute canonical V2 digest from retained bytes; fail closed."""
    target = Path(path)
    if not target.is_file():
        raise ExecutionError("evidence retention file unavailable")
    retained = json.loads(target.read_text(encoding="utf-8"))
    if retained != record:
        raise ExecutionError("loaded record differs from retained bytes")
    digest = v2_digest(retained)
    if record.get("canonical_sha256") != digest:
        raise ExecutionError("evidence SHA256 mismatch")
    return {"status": "PASS", "sha256": digest}
