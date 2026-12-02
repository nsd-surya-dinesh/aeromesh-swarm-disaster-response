#!/usr/bin/env python3
"""SS-owned, default-disabled genuine-executor integration boundary.

This module owns the only call to the guarded V2 completion adapter. It is
imported by pipeline.py under a neutral module name so production v6 and the
existing completion-disabled source fences remain unchanged. No command is ever
issued here; physical MAVLink stays fail-closed in sim_command_bridge.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import r1_execution_evidence as evidence
import r1_pipeline_integration as integration

BOUNDARY_ENABLED = False
OPTIN_ENV = 'SS_R1_EXECUTOR_INTEGRATION'
PLACEHOLDER_ENU = (0.0, 0.0)
PLACEHOLDER_APPEAR = 0.0


class BoundaryError(ValueError):
    pass


def boundary_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def canonical_fleet_identity(fleet: Any) -> dict:
    """Derive a hash of manifest-derived identity fields only."""
    if not isinstance(fleet, dict) or fleet.get('runtime_manifest') is not True:
        raise BoundaryError('genuine runtime manifest required')
    vehicles = fleet.get('vehicles')
    if not isinstance(vehicles, list) or len(vehicles) != 4:
        raise BoundaryError('four manifest vehicles required')
    rows = []
    for item in vehicles:
        if not isinstance(item, dict):
            raise BoundaryError('invalid manifest vehicle')
        sid = int(item.get('sysid', 0))
        if sid <= 0:
            raise BoundaryError('invalid manifest sysid')
        rows.append({'sysid': sid, 'name': str(item.get('name', '')),
                     'telemetry': str(item.get('telemetry', '')),
                     'command': str(item.get('command', '')),
                     'spawn_enu': [float(v) for v in (item.get('spawn_enu') or [])[:3]],
                     'camera_topic': str(item.get('camera_topic', ''))})
    if len({row['sysid'] for row in rows}) != 4:
        raise BoundaryError('duplicate manifest sysid')
    canonical = {'vehicles': rows,
                 'gcs_pose_enu': [float(v) for v in (fleet.get('gcs_pose_enu') or [])[:2]]}
    raw = json.dumps(canonical, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return {'sysids': [row['sysid'] for row in rows],
            'sha256': hashlib.sha256(raw).hexdigest(), 'canonical': canonical}


def validate_fleet_identity(validated: Any, executed: Any) -> dict:
    """The fleet validated by the caller must be the fleet the pipeline uses."""
    actual = canonical_fleet_identity(executed)
    if validated is None:
        return actual
    expected = canonical_fleet_identity(validated)
    if expected['sha256'] != actual['sha256']:
        raise BoundaryError('fleet identity mismatch: validated fleet differs from executed fleet')
    return actual


def _placeholder_truth(snapshot: Any) -> bool:
    if not isinstance(snapshot, dict):
        return False
    for roi in snapshot.get('rois', []) or []:
        if not isinstance(roi, dict):
            continue
        enu = roi.get('enu')
        if (isinstance(enu, (list, tuple)) and len(enu) >= 2
                and tuple(float(v) for v in enu[:2]) == PLACEHOLDER_ENU
                and float(roi.get('appear_s', -1.0)) == PLACEHOLDER_APPEAR):
            return True
    return False


def validate_evidence_record(payload: Any, *, mission_id: str, task_id: str,
                             uav_id: int, attempt: int, geometry_snapshot: dict | None,
                             now: float | None, max_age_s: float) -> str:
    """Fail-closed prechecks before the hardened V2 adapter is called."""
    if not isinstance(payload, dict):
        raise BoundaryError('evidence missing or not an object')
    if payload.get('schema_version') != evidence.V2_SCHEMA:
        raise BoundaryError('V2 evidence required')
    if payload.get('verifier_status') != 'VERIFIED':
        raise BoundaryError('verifier status is not VERIFIED')
    if payload.get('classification') != evidence.V2_PRODUCTION_CLASSIFICATION:
        raise BoundaryError('production evidence classification required')
    verifier = str(payload.get('verifier_id', ''))
    if not verifier or 'TEST_ONLY' in verifier:
        raise BoundaryError('independent verifier unavailable')
    if payload.get('result') != 'COMPLETED' or payload.get('arrival_verified') is not True:
        raise BoundaryError('execution or arrival not verified')
    for key, expected in (('mission_id', mission_id), ('task_id', task_id),
                          ('uav_id', int(uav_id)), ('attempt', int(attempt))):
        if payload.get(key) != expected:
            raise BoundaryError(f'evidence {key} mismatch')
    for key in ('raw_camera_refs', 'roi_detection_refs'):
        refs = payload.get(key)
        if not isinstance(refs, list) or not refs or not all(
                isinstance(ref, str) and ref for ref in refs):
            raise BoundaryError(f'{key} missing')
    try:
        stamp = float(payload.get('completed_at'))
    except (TypeError, ValueError) as exc:
        raise BoundaryError('completed_at is not numeric') from exc
    if not math.isfinite(stamp):
        raise BoundaryError('completed_at is not finite')
    age = (time.time() if now is None else float(now)) - stamp
    if not math.isfinite(age) or age < -1.0 or age > float(max_age_s):
        raise BoundaryError('evidence is stale or from the future')
    if geometry_snapshot is not None:
        if _placeholder_truth(geometry_snapshot) or _placeholder_truth(payload.get('geometry_snapshot')):
            raise BoundaryError('placeholder detection truth rejected')
        if payload.get('geometry_snapshot') != geometry_snapshot:
            raise BoundaryError('evidence geometry snapshot mismatch')
    return evidence.v2_digest(payload)


def complete_verified_task(engine: Any, *, context: dict | None,
                           validated_fleet: Any, executed_fleet: Any,
                           evidence_dir: Path, mission_id: str, task_id: str,
                           uav_id: int, attempt: int, evidence_path: Path | None = None,
                           geometry_snapshot: dict | None = None,
                           now: float | None = None, max_age_s: float = 300.0) -> dict:
    """Complete a RUNNING task only through guarded V2 evidence, when opted in."""
    if not boundary_requested() or not isinstance(context, dict):
        return {'status': 'DISABLED', 'completed': False, 'commands_issued': False}
    identity = validate_fleet_identity(validated_fleet, executed_fleet)
    approval_data = context.get('approval')
    if not isinstance(approval_data, dict):
        raise BoundaryError('R1 approval context missing')
    approval = integration.R1ApprovalContext(**approval_data)
    approval.validate()
    root = context.get('approved_retention_root')
    if not isinstance(root, str) or not root:
        raise BoundaryError('approved retention root missing')
    candidate = evidence_path or context.get('evidence_path')
    path = Path(candidate) if candidate else Path(evidence_dir) / (
        f'{mission_id}_{task_id}_{int(uav_id)}_{int(attempt)}.json')
    if not path.is_file():
        raise BoundaryError('execution evidence file missing')
    payload = evidence.load_execution_evidence(path)
    digest = validate_evidence_record(
        payload, mission_id=mission_id, task_id=task_id, uav_id=int(uav_id),
        attempt=int(attempt), geometry_snapshot=geometry_snapshot,
        now=now, max_age_s=max_age_s)
    execution = {'evidence': payload, 'evidence_path': str(path), 'result': 'COMPLETED'}
    result = integration.guarded_v2_evidence(
        engine, execution, approval_context=approval,
        approved_retention_root=root, test_only=False)
    panel = integration.panel_status_adapter(execution, result.get('verification'))
    return {'status': 'COMPLETED' if result.get('accepted') else 'REJECTED',
            'completed': bool(result.get('accepted')),
            'fleet_identity_sha256': identity['sha256'],
            'evidence_sha256': digest,
            'verification': result.get('verification'),
            'panel': panel, 'commands_issued': False,
            'used_complete_task': result.get('used_complete_task', False)}


def maybe_complete(engine: Any, **kwargs: Any) -> dict:
    """Pipeline-safe wrapper: never raises, never completes without valid evidence."""
    try:
        return complete_verified_task(engine, **kwargs)
    except Exception as exc:
        return {'status': 'REJECTED', 'completed': False, 'commands_issued': False,
                'reason': repr(exc)}
