#!/usr/bin/env python3
"""SS-owned genuine detection-to-completion lifecycle boundary.

No command is sent here. Ground truth, Gazebo truth/pose, world/scene state are
never read. All identity comparisons are exact field equality, never substring
matching. Completion is derived only from verified V2 executor evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import r1_execution_evidence as evidence
import r1_pipeline_integration as integration
import r1_executor_boundary as boundary
import r1_phase5_external_inputs as ext_inputs
from mission_core import MIN_TELEMETRY_AGE_S

OPTIN_ENV = 'SS_GENUINE_LIFECYCLE'
ENABLED = False
FRAME_MAX_AGE_S = 2.0
COMPLETION_MAX_AGE_S = 300.0
PROVENANCE_SOURCE = 'opencv_aruco_image_detection'


class LifecycleError(RuntimeError):
    pass


def lifecycle_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(*values: Any) -> None:
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise LifecycleError('non-numeric evidence field') from exc
        if not math.isfinite(number):
            raise LifecycleError('NaN or infinity in evidence')


def manifest_identity(fleet: Any) -> dict:
    """Exact, manifest-derived SYSID/camera-topic/spawn identity map."""
    if not isinstance(fleet, dict) or fleet.get('runtime_manifest') is not True:
        raise LifecycleError('canonical runtime manifest required')
    vehicles = fleet.get('vehicles')
    if not isinstance(vehicles, list) or len(vehicles) != 4:
        raise LifecycleError('four manifest vehicles required')
    ordered = sorted(vehicles, key=lambda v: int(v.get('sysid', -1)))
    identity = {}
    for index, vehicle in enumerate(ordered):
        sid = int(vehicle.get('sysid', -1))
        name = str(vehicle.get('name') or '')
        topic = str(vehicle.get('camera_topic') or '')
        telemetry = str(vehicle.get('telemetry') or '')
        if sid <= 0 or not name or not topic or not telemetry:
            raise LifecycleError('incomplete manifest identity')
        if sid in identity:
            raise LifecycleError('duplicate manifest SYSID')
        identity[sid] = {'sysid': sid, 'name': name, 'camera_topic': topic,
                         'camera_id': index, 'telemetry': telemetry,
                         'spawn_enu': tuple(float(v) for v in
                                            (vehicle.get('spawn_enu') or [])[:3])}
    return identity


def validate_frame(frame: Any, *, fleet: dict, now_wall: float | None = None,
                   max_age_s: float = FRAME_MAX_AGE_S,
                   known_rois: set[str] | None = None,
                   seen_event_ids: set[str] | None = None) -> dict:
    """Accept only genuine, fresh, identity-matched camera frame evidence."""
    identity = manifest_identity(fleet)
    if not isinstance(frame, dict):
        raise LifecycleError('camera frame evidence missing')
    for key in ('data', 'sha256', 'uav_id', 'camera_id', 'topic', 'wall_time',
                'sim_time_s', 'roi_id', 'corners', 'event_id', 'provenance'):
        if key not in frame:
            raise LifecycleError('missing frame field: ' + key)
    data = frame['data']
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise LifecycleError('original image bytes missing')
    sha = hashlib.sha256(bytes(data)).hexdigest()
    if frame['sha256'] != sha:
        raise LifecycleError('image SHA256 mismatch')
    provided_path = frame.get('original_image_path')
    if provided_path is not None:
        target = Path(provided_path)
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise LifecycleError('retained original image missing or altered')
    sid = int(frame['uav_id'])
    owner = identity.get(sid)
    if owner is None:
        raise LifecycleError('UAV identity not in canonical manifest')
    if int(frame['camera_id']) != int(owner['camera_id']):
        raise LifecycleError('camera/UAV identity mismatch')
    if str(frame['topic']) != owner['camera_topic']:
        raise LifecycleError('camera topic mismatch')
    _finite(frame['wall_time'], frame['sim_time_s'])
    now = time.time() if now_wall is None else float(now_wall)
    age = now - float(frame['wall_time'])
    if (not math.isfinite(age) or age < MIN_TELEMETRY_AGE_S or age > float(max_age_s)):
        raise LifecycleError('stale or future camera frame')
    if float(frame['sim_time_s']) < 0:
        raise LifecycleError('invalid simulation timestamp')
    event_id = str(frame['event_id'])
    if not event_id:
        raise LifecycleError('unique observation ID missing')
    seen = seen_event_ids if seen_event_ids is not None else set()
    if event_id in seen:
        raise LifecycleError('duplicate or replayed observation')
    seen.add(event_id)
    roi_id = str(frame['roi_id'])
    if not roi_id or roi_id == 'unknown':
        raise LifecycleError('ROI identity missing')
    if known_rois is not None and roi_id not in set(known_rois):
        raise LifecycleError('ROI identity mismatch')
    corners = frame['corners']
    if not isinstance(corners, (list, tuple)) or len(corners) < 3:
        raise LifecycleError('malformed detection coordinates')
    flat = []
    for point in corners[:4]:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise LifecycleError('malformed detection coordinate')
        _finite(point[0], point[1])
        flat.append((float(point[0]), float(point[1])))
    if all(x == 0.0 and y == 0.0 for x, y in flat):
        raise LifecycleError('placeholder detection coordinates rejected')
    provenance = frame['provenance']
    if not isinstance(provenance, dict) or provenance.get('source') != PROVENANCE_SOURCE:
        raise LifecycleError('detection provenance missing')
    if not isinstance(provenance.get('detector_parameters'), dict):
        raise LifecycleError('detector parameters missing')
    if any(key in frame for key in ('ground_truth', 'gazebo_pose', 'scene_state', 'world_state')):
        raise LifecycleError('ground truth input prohibited')
    observation = {
        'observation_id': event_id, 'event_id': event_id,
        'uav_id': sid, 'vehicle_name': owner['name'],
        'camera_id': int(owner['camera_id']), 'camera_topic': owner['camera_topic'],
        'roi_id': roi_id, 'simulation_time_s': float(frame['sim_time_s']),
        'raw_image_sha256': sha, 'corners': flat,
        'source_provenance': dict(provenance),
        'received_wall_time': float(frame['wall_time']),
        'validation_status': 'VALID', 'classification': 'GENUINE_FRAME_EVIDENCE',
        'ground_truth_read': False,
    }
    return observation


def guard_assignment(observation: dict, task_id: str, *, engine: Any,
                     mission_id: str, expected_uav_id: int,
                     attempt: int = 1) -> dict:
    """Assign/start only with exact observation identity and valid task state."""
    if not isinstance(observation, dict) or observation.get('validation_status') != 'VALID':
        raise LifecycleError('observation not validated')
    if int(observation.get('uav_id', -1)) != int(expected_uav_id):
        raise LifecycleError('task owner UAV identity mismatch')
    if not task_id or int(attempt) < 0:
        raise LifecycleError('task identity invalid')
    if not engine.assign_task(mission_id, task_id, int(expected_uav_id)):
        raise LifecycleError('assign_task rejected by engine')
    if not engine.start_task(mission_id, task_id, expected_attempt=int(attempt)):
        raise LifecycleError('start_task rejected by engine')
    return {'status': 'ASSIGNED_AND_STARTED', 'mission_id': mission_id,
            'task_id': task_id, 'uav_id': int(expected_uav_id),
            'attempt': int(attempt), 'commands_issued': False}


def validate_attestation(verifier: dict) -> dict:
    """Independent verifier anchor/procedure must be supplied, not inferred."""
    verdict = ext_inputs.validate_verifier(verifier)
    if 'TEST_ONLY' in str(verdict['verifier_id']):
        raise LifecycleError('TEST_ONLY verifier rejected')
    return verdict


def guard_completion(engine: Any, *, mission_id: str, task_id: str,
                     uav_id: int, attempt: int, evidence_path: str | Path,
                     approval: dict, retention_root: str | Path,
                     observed_event_ids: list[str] | None = None,
                     geometry_snapshot: dict | None = None,
                     now: float | None = None,
                     seen_completion: set[str] | None = None,
                     fleet: dict | None = None) -> dict:
    """Complete only through retained V2 evidence with VERIFIED independent verifier."""
    if not lifecycle_requested():
        raise LifecycleError('genuine lifecycle integration disabled')
    key = f'{mission_id}:{task_id}:{int(uav_id)}:{int(attempt)}'
    seen = seen_completion if seen_completion is not None else set()
    if key in seen:
        raise LifecycleError('duplicate completion rejected')
    path = Path(evidence_path)
    if not path.is_file():
        raise LifecycleError('retained executor evidence missing')
    record = evidence.load_execution_evidence(path)
    if record.get('schema_version') != evidence.V2_SCHEMA:
        raise LifecycleError('V2 evidence required')
    if record.get('verifier_status') != 'VERIFIED':
        raise LifecycleError('independent verifier has not approved evidence')
    if record.get('classification') != evidence.V2_PRODUCTION_CLASSIFICATION:
        raise LifecycleError('production evidence classification required')
    for field, expected in (('mission_id', mission_id), ('task_id', task_id),
                            ('uav_id', int(uav_id)), ('attempt', int(attempt))):
        if record.get(field) != expected:
            raise LifecycleError('completion evidence ' + field + ' mismatch')
    stamp = float(record.get('completed_at'))
    _finite(stamp)
    age = (time.time() if now is None else float(now)) - stamp
    if age < MIN_TELEMETRY_AGE_S or age > COMPLETION_MAX_AGE_S:
        raise LifecycleError('stale completion evidence')
    if geometry_snapshot is not None and record.get('geometry_snapshot') != geometry_snapshot:
        raise LifecycleError('completion geometry snapshot mismatch')
    if observed_event_ids is not None:
        refs = set(record.get('observation_event_ids') or [])
        if not set(observed_event_ids).issubset(refs):
            raise LifecycleError('completion evidence not bound to genuine observation')
    seen.add(key)
    context = {'approval': approval, 'approved_retention_root': str(retention_root)}
    saved_boundary = os.environ.get(boundary.OPTIN_ENV)
    os.environ[boundary.OPTIN_ENV] = '1'
    try:
        result = boundary.complete_verified_task(
            engine, context=context, validated_fleet=fleet, executed_fleet=fleet,
            evidence_dir=path.parent, mission_id=mission_id, task_id=task_id,
            uav_id=int(uav_id), attempt=int(attempt),
            evidence_path=path, geometry_snapshot=geometry_snapshot,
            now=now, max_age_s=COMPLETION_MAX_AGE_S)
    finally:
        if saved_boundary is None:
            os.environ.pop(boundary.OPTIN_ENV, None)
        else:
            os.environ[boundary.OPTIN_ENV] = saved_boundary
    if not result.get('completed'):
        raise LifecycleError('guarded completion rejected')
    return {'status': 'COMPLETION_VERIFIED', 'task_id': task_id,
            'uav_id': int(uav_id), 'attempt': int(attempt),
            'evidence_sha256': evidence.v2_digest(record),
            'panel': panel_status(True, 'COMPLETED')}


def panel_status(verified: bool, state: str) -> dict:
    """Never display SUCCESS from an attempted command or detection alone."""
    normalized = str(state).upper()
    if verified and normalized == 'COMPLETED':
        return {'status': 'COMPLETED', 'task_execution_verified': True,
                'success': True, 'commands_issued': False}
    if normalized in ('ABORTED', 'FAILED'):
        return {'status': normalized, 'task_execution_verified': False,
                'success': False, 'commands_issued': False}
    return {'status': 'PENDING', 'task_execution_verified': False,
            'success': False, 'commands_issued': False}


def summary_consistency(summary: dict, panel: dict) -> dict:
    """summary.json must agree with the independently verified panel state."""
    if not isinstance(summary, dict) or not isinstance(panel, dict):
        raise LifecycleError('summary/panel evidence missing')
    summary_flag = bool(summary.get('task_execution_verified'))
    panel_flag = bool(panel.get('task_execution_verified'))
    consistent = summary_flag == panel_flag
    return {'consistent': consistent, 'summary_flag': summary_flag,
            'panel_flag': panel_flag,
            'status': 'PASS' if consistent else 'FAIL'}
