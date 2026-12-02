#!/usr/bin/env python3
"""SS-owned R1 evidence adapter with hardened retention containment.

V1 behavior is preserved for legitimate historical fixtures. V2 uses native
validation, explicit field allowlists, operator-approved root binding,
descriptor-relative no-follow traversal, hard-link rejection, resource limits
and fail-closed platform handling.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from pathlib import Path
import time
from typing import Any

SCHEMA = "SS_R1_EXECUTION_EVIDENCE_V1"
V2_SCHEMA = "SS_R1_EXECUTION_EVIDENCE_V2"
RESULT_COMPLETED = "COMPLETED"
V2_SUPPORTED_CLOCKS = frozenset({"WALL_TIME", "ROS_CLOCK"})
V2_PRODUCTION_CLASSIFICATION = "OPERATOR_EXECUTOR_EVIDENCE"
V2_TEST_CLASSIFICATION = "TEST_ONLY_EXECUTOR_EVIDENCE"

# Resource bounds (fail closed before expensive processing).
MAX_EVIDENCE_BYTES = 1_048_576
MAX_SERIALIZED_BYTES = 1_048_576
MAX_PATH_CHARS = 512
MAX_EVIDENCE_REFS = 256
MAX_EXTENSION_KEYS = 64
MAX_EXTENSION_DEPTH = 4
PROC_FD_ROOT = Path("/proc/self/fd")

V1_ALLOWED_FIELDS = frozenset({
    "schema", "mission_id", "task_id", "uav_id", "attempt", "executor_id",
    "source", "source_ref", "result", "execution_verified", "timestamp",
    "clock_domain", "evidence_refs", "observation_event_ids", "computed_sha256",
})
V2_REQUIRED_FIELDS = (
    "schema_version", "mission_id", "task_id", "uav_id", "attempt",
    "executor_id", "executor_version", "result", "roi_id", "started_at",
    "completed_at", "timestamp_source", "clock_domain", "raw_camera_refs",
    "roi_detection_refs", "gps_refs", "evidence_file_path", "retention_root",
    "canonical_sha256", "producer_id", "verifier_id", "verifier_status",
    "confidence", "confidence_status", "failure_reason", "geometry_snapshot",
    "arrival_verified", "coverage", "classification",
)
V2_OPTIONAL_FIELDS = frozenset({
    "approvals_present", "observation_event_ids", "pose_arrival_refs",
    "endurance_ok", "return_feasible", "extensions",
})
V2_ALLOWED_FIELDS = frozenset(V2_REQUIRED_FIELDS) | V2_OPTIONAL_FIELDS
RESERVED_EXTENSION_KEYS = frozenset(V2_REQUIRED_FIELDS) | V2_OPTIONAL_FIELDS | {
    "identity", "digest", "approval", "timestamp", "verifier", "retention",
    "mission_id", "task_id", "uav_id", "attempt", "canonical_sha256",
    "computed_sha256", "verifier_id", "verifier_status", "approved_retention_root",
}
V2_EXCLUSIVE_FIELDS = frozenset({
    "schema_version", "executor_version", "roi_id", "started_at", "completed_at",
    "timestamp_source", "raw_camera_refs", "roi_detection_refs", "gps_refs",
    "evidence_file_path", "retention_root", "canonical_sha256", "producer_id",
    "verifier_id", "verifier_status", "confidence", "confidence_status",
    "failure_reason", "geometry_snapshot", "arrival_verified", "coverage",
    "classification", "extensions",
})


class ExecutionEvidenceError(ValueError):
    pass


def canonical_json(value: Any) -> bytes:
    normalized = json.loads(json.dumps(value, separators=(",", ":")))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")


def evidence_digest(payload: dict) -> str:
    core = {key: value for key, value in payload.items() if key != "computed_sha256"}
    return hashlib.sha256(canonical_json(core)).hexdigest()


def v2_digest(payload: dict) -> str:
    core = {key: value for key, value in payload.items()
            if key not in ("canonical_sha256", "computed_sha256")}
    return hashlib.sha256(canonical_json(core)).hexdigest()


def strict_json(text: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ExecutionEvidenceError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(value):
        raise ExecutionEvidenceError(f"non-finite JSON number: {value}")

    try:
        parsed = json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)
    except ExecutionEvidenceError:
        raise
    except Exception as exc:
        raise ExecutionEvidenceError("evidence is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ExecutionEvidenceError("evidence must be a JSON object")
    return parsed


def _check_allowlist(payload: dict, allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ExecutionEvidenceError(f"unknown {label} field: {unknown[0]}")


def _extension_depth(value: Any, depth: int = 0) -> int:
    if depth > MAX_EXTENSION_DEPTH:
        return depth
    if isinstance(value, dict):
        return max([depth] + [_extension_depth(item, depth + 1) for item in value.values()])
    if isinstance(value, list):
        return max([depth] + [_extension_depth(item, depth + 1) for item in value])
    return depth


def _validate_extensions(extensions: Any) -> None:
    if extensions is None:
        return
    if not isinstance(extensions, dict):
        raise ExecutionEvidenceError("extensions must be an object")
    if len(extensions) > MAX_EXTENSION_KEYS:
        raise ExecutionEvidenceError("too many extension keys")
    if len(canonical_json(extensions)) > MAX_SERIALIZED_BYTES:
        raise ExecutionEvidenceError("extensions exceed serialized size limit")
    if _extension_depth(extensions) > MAX_EXTENSION_DEPTH:
        raise ExecutionEvidenceError("extension nesting too deep")
    for key in extensions:
        if not isinstance(key, str) or not key:
            raise ExecutionEvidenceError("invalid extension key")
        if key in RESERVED_EXTENSION_KEYS:
            raise ExecutionEvidenceError(f"extension key collides with reserved semantics: {key}")


def _check_resource_limits(payload: dict, path: str | Path) -> None:
    if len(str(path)) > MAX_PATH_CHARS:
        raise ExecutionEvidenceError("evidence path too long")
    serialized = canonical_json(payload)
    if len(serialized) > MAX_SERIALIZED_BYTES:
        raise ExecutionEvidenceError("evidence exceeds serialized size limit")
    for key in ("evidence_refs", "raw_camera_refs", "roi_detection_refs",
                "gps_refs", "observation_event_ids", "pose_arrival_refs"):
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ExecutionEvidenceError(f"{key} must be a list")
        if len(value) > MAX_EVIDENCE_REFS:
            raise ExecutionEvidenceError(f"too many evidence references in {key}")
    _validate_extensions(payload.get("extensions"))


def _assert_schema_isolation(payload: dict, expected: str) -> None:
    if expected == "V1":
        if any(key in payload for key in V2_EXCLUSIVE_FIELDS):
            raise ExecutionEvidenceError("schema confusion: V2 field in V1 record")
    else:
        if "schema" in payload or "computed_sha256" in payload:
            raise ExecutionEvidenceError("schema confusion: V1 field in V2 record")


def create_execution_evidence_file(path: str | Path, *, mission_id: str,
                                   task_id: str, uav_id: int, attempt: int,
                                   executor_id: str, source: str,
                                   source_ref: str, evidence_refs: list[str],
                                   timestamp: float | None = None,
                                   observation_event_ids: list[str] | None = None) -> dict:
    """Create a V1 evidence file using only the historical V1 field set."""
    stamp = time.time() if timestamp is None else float(timestamp)
    if not math.isfinite(stamp):
        raise ExecutionEvidenceError("timestamp must be finite")
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise ExecutionEvidenceError("evidence_refs must be a non-empty list")
    if not all(isinstance(ref, str) and ref for ref in evidence_refs):
        raise ExecutionEvidenceError("evidence_refs must contain non-empty strings")
    payload = {
        "schema": SCHEMA,
        "mission_id": mission_id,
        "task_id": task_id,
        "uav_id": int(uav_id),
        "attempt": int(attempt),
        "executor_id": executor_id,
        "source": source,
        "source_ref": source_ref,
        "result": RESULT_COMPLETED,
        "execution_verified": True,
        "timestamp": stamp,
        "clock_domain": "WALL_TIME",
        "evidence_refs": list(evidence_refs),
        "observation_event_ids": list(observation_event_ids or []),
    }
    _check_allowlist(payload, V1_ALLOWED_FIELDS, "V1")
    _check_resource_limits(payload, path)
    payload["computed_sha256"] = evidence_digest(payload)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8")
    return payload


def create_v2_evidence_file(path: str | Path, *, mission_id: str, task_id: str,
                            uav_id: int, attempt: int, executor_id: str,
                            executor_version: str, producer_id: str,
                            verifier_id: str, roi_id: str,
                            started_at: float, completed_at: float,
                            timestamp_source: str, clock_domain: str,
                            raw_camera_refs: list[str],
                            roi_detection_refs: list[str],
                            gps_refs: list[str], evidence_file_path: str,
                            retention_root: str, geometry_snapshot: dict,
                            confidence: float | None = None,
                            confidence_status: str = "NOT_AVAILABLE",
                            failure_reason: str | None = None,
                            classification: str = V2_PRODUCTION_CLASSIFICATION,
                            verifier_status: str = "PENDING",
                            arrival_verified: bool = True,
                            coverage: dict | None = None,
                            result: str = RESULT_COMPLETED,
                            extensions: dict | None = None) -> dict:
    """Write an authoritative V2 record. Metadata must be genuinely supplied."""
    _validate_extensions(extensions)
    payload = {
        "schema_version": V2_SCHEMA,
        "mission_id": mission_id,
        "task_id": task_id,
        "uav_id": int(uav_id),
        "attempt": int(attempt),
        "executor_id": executor_id,
        "executor_version": executor_version,
        "result": result,
        "roi_id": roi_id,
        "started_at": float(started_at),
        "completed_at": float(completed_at),
        "timestamp_source": timestamp_source,
        "clock_domain": clock_domain,
        "raw_camera_refs": list(raw_camera_refs),
        "roi_detection_refs": list(roi_detection_refs),
        "gps_refs": list(gps_refs),
        "evidence_file_path": evidence_file_path,
        "retention_root": retention_root,
        "producer_id": producer_id,
        "verifier_id": verifier_id,
        "verifier_status": verifier_status,
        "confidence": confidence,
        "confidence_status": confidence_status,
        "failure_reason": failure_reason,
        "geometry_snapshot": dict(geometry_snapshot),
        "arrival_verified": bool(arrival_verified),
        "coverage": dict(coverage or {"covered_cells": 0, "total_cells": 0,
                                      "unvisited_cells": 0,
                                      "claimed_complete_coverage": False}),
        "classification": classification,
    }
    if extensions is not None:
        payload["extensions"] = extensions
    _check_allowlist(payload, V2_ALLOWED_FIELDS, "V2")
    _check_resource_limits(payload, path)
    payload["canonical_sha256"] = v2_digest(payload)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8")
    return payload


def load_execution_evidence(path: str | Path) -> dict:
    target = Path(path)
    if not target.is_file():
        raise ExecutionEvidenceError(f"evidence file unavailable: {target}")
    return strict_json(target.read_text(encoding="utf-8"))


def _open_contained(path: str | Path, approved_root: str | Path) -> int:
    """Open evidence with directory-descriptor, no-follow traversal."""
    if approved_root is None or (isinstance(approved_root, str) and not approved_root):
        raise ExecutionEvidenceError("approved retention root required")
    if len(str(path)) > MAX_PATH_CHARS:
        raise ExecutionEvidenceError("evidence path too long")
    if not PROC_FD_ROOT.is_dir():
        raise ExecutionEvidenceError("safe containment unavailable on this platform")
    root = Path(approved_root).resolve(strict=True)
    if not root.is_dir():
        raise ExecutionEvidenceError("approved retention root is not a directory")
    candidate = Path(path)
    if ".." in candidate.parts:
        raise ExecutionEvidenceError("parent traversal in evidence path")
    if candidate.is_symlink():
        raise ExecutionEvidenceError("symlink evidence path rejected")
    for parent in candidate.parents:
        if parent == root:
            break
        if parent.is_symlink():
            raise ExecutionEvidenceError("symlink in evidence parent path")
    absolute = candidate.absolute()
    try:
        relative = absolute.relative_to(root)
    except ValueError as exc:
        raise ExecutionEvidenceError("evidence resolves outside approved retention root") from exc
    parts = relative.parts
    if not parts:
        raise ExecutionEvidenceError("evidence path has no file component")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd_dir = os.open(root, dir_flags)
    try:
        for component in parts[:-1]:
            if component in ("", "."):
                continue
            try:
                next_fd = os.open(component, dir_flags, dir_fd=fd_dir)
            except OSError as exc:
                raise ExecutionEvidenceError("contained directory traversal failed") from exc
            os.close(fd_dir)
            fd_dir = next_fd
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            return os.open(parts[-1], file_flags, dir_fd=fd_dir)
        except OSError as exc:
            raise ExecutionEvidenceError("contained evidence open failed") from exc
    except Exception:
        os.close(fd_dir)
        raise


def _read_retained_file(path: str | Path, approved_root: str | Path) -> tuple[str, tuple, str]:
    """Read retained bytes with no-follow, hard-link and containment checks."""
    fd = _open_contained(path, approved_root)
    try:
        first = os.fstat(fd)
        if not stat.S_ISREG(first.st_mode):
            raise ExecutionEvidenceError("evidence path is not a regular file")
        if first.st_nlink != 1:
            raise ExecutionEvidenceError("hard-linked evidence file rejected")
        if first.st_size > MAX_EVIDENCE_BYTES:
            raise ExecutionEvidenceError("evidence file too large")
        proc_fd = PROC_FD_ROOT / str(fd)
        try:
            target = Path(os.readlink(proc_fd)).resolve(strict=True)
        except OSError as exc:
            raise ExecutionEvidenceError("descriptor target resolution failed") from exc
        root = Path(approved_root).resolve(strict=True)
        if not target.is_relative_to(root):
            raise ExecutionEvidenceError("evidence resolves outside approved retention root")
        with os.fdopen(os.dup(fd), "r", encoding="utf-8") as handle:
            text = handle.read(MAX_EVIDENCE_BYTES + 1)
        if len(text) > MAX_EVIDENCE_BYTES:
            raise ExecutionEvidenceError("evidence file too large")
        second = os.fstat(fd)
        identity = (first.st_dev, first.st_ino, first.st_size)
        if identity != (second.st_dev, second.st_ino, second.st_size):
            raise ExecutionEvidenceError("evidence file changed during read")
        fd2 = _open_contained(path, approved_root)
        try:
            third = os.fstat(fd2)
        finally:
            os.close(fd2)
        if (third.st_dev, third.st_ino) != (first.st_dev, first.st_ino):
            raise ExecutionEvidenceError("evidence file replaced after read")
        return text, identity, hashlib.sha256(text.encode("utf-8")).hexdigest()
    finally:
        os.close(fd)


def _verify_v1(payload: dict, *, path: Path, expected_mission_id: str,
               expected_task_id: str, expected_uav_id: int,
               expected_attempt: int, now: float, max_age_s: float) -> dict:
    if payload.get("schema") != SCHEMA:
        raise ExecutionEvidenceError("unsupported execution evidence schema")
    _assert_schema_isolation(payload, "V1")
    _check_allowlist(payload, V1_ALLOWED_FIELDS, "V1")
    _check_resource_limits(payload, path)
    for key in ("mission_id", "task_id", "executor_id", "source", "source_ref"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise ExecutionEvidenceError(f"{key} missing")
    expected = {
        "mission_id": expected_mission_id,
        "task_id": expected_task_id,
        "uav_id": int(expected_uav_id),
        "attempt": int(expected_attempt),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise ExecutionEvidenceError(f"{key} mismatch")
    if payload.get("result") != RESULT_COMPLETED:
        raise ExecutionEvidenceError("executor did not report completion")
    if payload.get("execution_verified") is not True:
        raise ExecutionEvidenceError("execution_verified is not true")
    if payload.get("clock_domain") != "WALL_TIME":
        raise ExecutionEvidenceError("evidence clock domain must be WALL_TIME")
    try:
        stamp = float(payload.get("timestamp"))
    except (TypeError, ValueError) as exc:
        raise ExecutionEvidenceError("timestamp must be numeric") from exc
    if not math.isfinite(stamp):
        raise ExecutionEvidenceError("timestamp must be finite")
    age = now - stamp
    if age < -1.0 or age > max_age_s:
        raise ExecutionEvidenceError("evidence timestamp stale or future")
    refs = payload.get("evidence_refs")
    if not isinstance(refs, list) or not refs:
        raise ExecutionEvidenceError("evidence_refs missing")
    if not all(isinstance(ref, str) and ref for ref in refs):
        raise ExecutionEvidenceError("invalid evidence reference")
    observations = payload.get("observation_event_ids", [])
    if not isinstance(observations, list) or not all(
            isinstance(item, str) and item for item in observations):
        raise ExecutionEvidenceError("invalid observation_event_ids")
    if Path(payload["source_ref"]).name != path.name:
        raise ExecutionEvidenceError("source_ref does not identify retained evidence file")
    retained = strict_json(path.read_text(encoding="utf-8"))
    if retained != payload:
        raise ExecutionEvidenceError("loaded evidence differs from retained file")
    digest = evidence_digest(payload)
    if not isinstance(payload.get("computed_sha256"), str) or len(payload["computed_sha256"]) != 64:
        raise ExecutionEvidenceError("invalid computed_sha256")
    if payload["computed_sha256"] != digest:
        raise ExecutionEvidenceError("evidence SHA256 mismatch")
    return {"status": "PASS", "schema": SCHEMA, "evidence_sha256": digest,
            "source_ref": payload["source_ref"], "executor_id": payload["executor_id"],
            "age_s": age, "mission_id": payload["mission_id"],
            "task_id": payload["task_id"], "uav_id": payload["uav_id"],
            "attempt": payload["attempt"]}


def _verify_v2(payload: dict, *, path: Path, expected_mission_id: str,
               expected_task_id: str, expected_uav_id: int,
               expected_attempt: int, now: float, max_age_s: float,
               approval: dict | None, test_only: bool,
               expected_geometry_snapshot: dict | None,
               approved_retention_root: str | Path | None) -> dict:
    for field in V2_REQUIRED_FIELDS:
        if field not in payload:
            raise ExecutionEvidenceError(f"missing V2 field: {field}")
    _check_allowlist(payload, V2_ALLOWED_FIELDS, "V2")
    _assert_schema_isolation(payload, "V2")
    _check_resource_limits(payload, path)
    if payload["schema_version"] != V2_SCHEMA:
        raise ExecutionEvidenceError("unsupported schema version")
    expected = {
        "mission_id": expected_mission_id,
        "task_id": expected_task_id,
        "uav_id": int(expected_uav_id),
        "attempt": int(expected_attempt),
    }
    for key, value in expected.items():
        if payload[key] != value:
            raise ExecutionEvidenceError(f"{key} mismatch")
    for key in ("executor_id", "executor_version", "producer_id", "verifier_id",
                "roi_id", "timestamp_source", "clock_domain", "evidence_file_path",
                "retention_root", "classification"):
        if not isinstance(payload[key], str) or not payload[key]:
            raise ExecutionEvidenceError(f"{key} missing")

    if not isinstance(approval, dict) or approval.get("approvals_present") is not True:
        raise ExecutionEvidenceError("operator approvals missing")
    if approval.get("verifier_id") != payload["verifier_id"]:
        raise ExecutionEvidenceError("verifier identity mismatch")
    approval_id = approval.get("approval_id")
    if not isinstance(approval_id, str) or not approval_id:
        raise ExecutionEvidenceError("approval identity missing")
    if not test_only and approval.get("test_only") is True:
        raise ExecutionEvidenceError("test-only approval in production path")
    expected_class = V2_TEST_CLASSIFICATION if test_only else V2_PRODUCTION_CLASSIFICATION
    if payload["classification"] != expected_class:
        raise ExecutionEvidenceError("evidence classification invalid")
    if test_only and "TEST_ONLY" not in payload["verifier_id"]:
        raise ExecutionEvidenceError("test-only verifier identity required")
    if not test_only and "TEST_ONLY" in payload["verifier_id"]:
        raise ExecutionEvidenceError("verifier identity unavailable")
    if payload["verifier_status"] != "VERIFIED":
        raise ExecutionEvidenceError("independent verifier has not approved evidence")

    if approved_retention_root is None or (isinstance(approved_retention_root, str)
                                           and not approved_retention_root):
        raise ExecutionEvidenceError("approved retention root required")
    root = Path(approved_retention_root).resolve(strict=True)
    if approval.get("approved_retention_root") is None:
        raise ExecutionEvidenceError("approval retention root missing")
    if Path(approval["approved_retention_root"]).resolve(strict=True) != root:
        raise ExecutionEvidenceError("approval retention root mismatch")
    if Path(payload["retention_root"]).resolve(strict=True) != root:
        raise ExecutionEvidenceError("declared retention root differs from approved root")

    source = payload["timestamp_source"]
    if payload["clock_domain"] != source:
        raise ExecutionEvidenceError("clock-domain mismatch")
    if test_only:
        if not source.startswith("TEST_ONLY_"):
            raise ExecutionEvidenceError("test-only timestamp source required")
    elif source not in V2_SUPPORTED_CLOCKS:
        raise ExecutionEvidenceError("timestamp source unavailable or unsupported")

    try:
        started = float(payload["started_at"])
        completed = float(payload["completed_at"])
    except (TypeError, ValueError) as exc:
        raise ExecutionEvidenceError("execution timestamps must be numeric") from exc
    if not math.isfinite(started) or not math.isfinite(completed):
        raise ExecutionEvidenceError("execution timestamps must be finite")
    if not (0 < started < completed):
        raise ExecutionEvidenceError("invalid timestamp ordering")
    age = now - completed
    if age < -1.0 or age > max_age_s:
        raise ExecutionEvidenceError("evidence timestamp stale or future")

    if payload["result"] != RESULT_COMPLETED:
        raise ExecutionEvidenceError("executor did not report completion")
    if payload["failure_reason"] is not None:
        raise ExecutionEvidenceError("completed evidence has a failure reason")
    if payload["arrival_verified"] is not True:
        raise ExecutionEvidenceError("arrival not verified")
    coverage = payload["coverage"]
    if not isinstance(coverage, dict) or coverage.get("unvisited_cells", 1) != 0:
        raise ExecutionEvidenceError("partial survey cannot complete")
    if coverage.get("claimed_complete_coverage") is not False:
        raise ExecutionEvidenceError("coverage claim requires independent verification")

    for key in ("raw_camera_refs", "roi_detection_refs"):
        refs = payload[key]
        if (not isinstance(refs, list) or not refs
                or not all(isinstance(ref, str) and ref for ref in refs)):
            raise ExecutionEvidenceError(f"{key} invalid")
    gps_refs = payload["gps_refs"]
    if not isinstance(gps_refs, list) or not all(
            isinstance(ref, str) and ref for ref in gps_refs):
        raise ExecutionEvidenceError("invalid GPS evidence references")
    if payload["confidence"] is not None:
        if payload["confidence_status"] != "COMPUTED":
            raise ExecutionEvidenceError("confidence without genuine computation")
    elif payload["confidence_status"] != "NOT_AVAILABLE":
        raise ExecutionEvidenceError("invalid confidence status")

    snapshot = payload["geometry_snapshot"]
    if not isinstance(snapshot, dict) or snapshot.get("immutable") is not True:
        raise ExecutionEvidenceError("geometry snapshot must be immutable")
    snap_digest = snapshot.get("snapshot_sha256")
    if not isinstance(snap_digest, str) or len(snap_digest) != 64:
        raise ExecutionEvidenceError("geometry snapshot digest missing")
    snap_core = {key: value for key, value in snapshot.items()
                 if key != "snapshot_sha256"}
    if hashlib.sha256(canonical_json(snap_core)).hexdigest() != snap_digest:
        raise ExecutionEvidenceError("geometry snapshot digest mismatch")
    if snapshot.get("mission_id") != expected_mission_id or snapshot.get("attempt") != int(expected_attempt):
        raise ExecutionEvidenceError("geometry snapshot task/attempt binding mismatch")
    if expected_geometry_snapshot is not None:
        for key, value in expected_geometry_snapshot.items():
            if snapshot.get(key) != value:
                raise ExecutionEvidenceError(f"geometry snapshot changed: {key}")
    elif not test_only:
        raise ExecutionEvidenceError("expected geometry snapshot required")

    declared_path = Path(payload["evidence_file_path"])
    if ".." in declared_path.parts:
        raise ExecutionEvidenceError("parent traversal in evidence path")
    if declared_path.name != path.name:
        raise ExecutionEvidenceError("evidence_file_path does not identify retained file")
    retained_text, identity, retained_digest = _read_retained_file(path, root)
    retained = strict_json(retained_text)
    if retained != payload:
        raise ExecutionEvidenceError("loaded evidence differs from retained bytes")
    digest = v2_digest(payload)
    if payload["canonical_sha256"] != digest:
        raise ExecutionEvidenceError("evidence SHA256 mismatch")
    return {"status": "PASS", "schema": V2_SCHEMA, "evidence_sha256": digest,
            "geometry_snapshot_sha256": snap_digest,
            "executor_id": payload["executor_id"], "producer_id": payload["producer_id"],
            "verifier_id": payload["verifier_id"], "age_s": age,
            "mission_id": payload["mission_id"], "task_id": payload["task_id"],
            "uav_id": payload["uav_id"], "attempt": payload["attempt"],
            "approved_root": str(root), "approval_id": approval_id,
            "retained_identity": identity, "retained_digest": retained_digest}


def verify_execution_evidence(payload: dict, *, path: str | Path,
                              expected_mission_id: str, expected_task_id: str,
                              expected_uav_id: int, expected_attempt: int,
                              now: float | None = None,
                              max_age_s: float = 300.0,
                              approval: dict | None = None,
                              test_only: bool = False,
                              expected_geometry_snapshot: dict | None = None,
                              approved_retention_root: str | Path | None = None) -> dict:
    """Fail-closed verification with single unambiguous schema dispatch."""
    current = time.time() if now is None else float(now)
    if not math.isfinite(current) or max_age_s <= 0:
        raise ExecutionEvidenceError("invalid verification time or policy")
    target = Path(path)
    if not target.is_file():
        raise ExecutionEvidenceError("evidence file unavailable")
    if not isinstance(payload, dict):
        raise ExecutionEvidenceError("evidence must be an object")
    has_v1 = "schema" in payload
    has_v2 = "schema_version" in payload
    if has_v1 and has_v2:
        raise ExecutionEvidenceError("conflicting V1/V2 schema markers")
    if has_v1:
        if payload["schema"] != SCHEMA:
            raise ExecutionEvidenceError("unsupported V1 schema identifier")
        return _verify_v1(payload, path=target, expected_mission_id=expected_mission_id,
                          expected_task_id=expected_task_id,
                          expected_uav_id=expected_uav_id,
                          expected_attempt=expected_attempt, now=current,
                          max_age_s=max_age_s)
    if has_v2:
        if payload["schema_version"] != V2_SCHEMA:
            raise ExecutionEvidenceError("unsupported schema version")
        return _verify_v2(payload, path=target, expected_mission_id=expected_mission_id,
                          expected_task_id=expected_task_id,
                          expected_uav_id=expected_uav_id,
                          expected_attempt=expected_attempt, now=current,
                          max_age_s=max_age_s, approval=approval, test_only=test_only,
                          expected_geometry_snapshot=expected_geometry_snapshot,
                          approved_retention_root=approved_retention_root)
    raise ExecutionEvidenceError("missing schema discriminator")


def complete_task_from_execution_evidence(engine, path: str | Path, *,
                                          expected_mission_id: str,
                                          expected_task_id: str,
                                          expected_uav_id: int,
                                          expected_attempt: int,
                                          now: float | None = None,
                                          max_age_s: float = 300.0,
                                          approval: dict | None = None,
                                          test_only: bool = False,
                                          expected_geometry_snapshot: dict | None = None,
                                          approved_retention_root: str | Path | None = None) -> dict:
    """Complete a RUNNING task only through complete_task_with_evidence()."""
    payload = load_execution_evidence(path)
    verification = verify_execution_evidence(
        payload, path=path, expected_mission_id=expected_mission_id,
        expected_task_id=expected_task_id, expected_uav_id=expected_uav_id,
        expected_attempt=expected_attempt, now=now, max_age_s=max_age_s,
        approval=approval, test_only=test_only,
        expected_geometry_snapshot=expected_geometry_snapshot,
        approved_retention_root=approved_retention_root)

    mission = engine._missions.get(expected_mission_id)
    task = next((item for item in mission.tasks
                 if item.task_id == expected_task_id), None) if mission else None
    if mission is None or task is None:
        raise ExecutionEvidenceError("mission or task not found")
    if task.vehicle_id != int(expected_uav_id):
        raise ExecutionEvidenceError("task ownership mismatch")
    if task.payload.get("attempt") != int(expected_attempt):
        raise ExecutionEvidenceError("task attempt mismatch")
    if task.status.value != "running":
        raise ExecutionEvidenceError("task is not RUNNING")

    if verification["schema"] == V2_SCHEMA:
        # Final immutable-bind check immediately before guarded completion.
        _, identity, digest = _read_retained_file(path, approved_retention_root)
        if identity != verification["retained_identity"] or digest != verification["retained_digest"]:
            raise ExecutionEvidenceError("evidence file replaced between validation and use")
        engine_evidence = dict(payload)
        engine_evidence["source"] = payload["producer_id"]
        engine_evidence["evidence_refs"] = (list(payload["raw_camera_refs"])
                                             + list(payload["roi_detection_refs"]))
        engine_evidence["timestamp"] = payload["completed_at"]
        engine_evidence["execution_verified"] = True
    else:
        engine_evidence = payload

    accepted = engine.complete_task_with_evidence(
        expected_mission_id, expected_task_id, int(expected_uav_id),
        int(expected_attempt), engine_evidence)
    return {
        "accepted": bool(accepted),
        "engine_result": bool(accepted),
        "verification": verification,
        "used_complete_task": False,
        "completion_path": "complete_task_with_evidence",
        "bookkeeping_status_unchanged": True,
    }
