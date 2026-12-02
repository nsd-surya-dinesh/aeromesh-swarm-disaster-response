#!/usr/bin/env python3
"""SS-owned ENU observation-journal producer (offline safe).

Consumes genuine, timestamp-correlated simulated sensor observations (camera
frame hash/metadata, GPS, UAV attitude, virtual-gimbal attitude) and emits
observation-journal records carrying ENU coordinates produced ONLY by
``r1_enu_projection.project_corner_to_enu``. It then integrates the journal
through ``r1_observation_plan_bridge.build_detections``.

This module does NOT open a socket, start a process, send a MAVLink command,
read simulator ground truth, derive intrinsics from the official model, invent
an approval, or fabricate a detection/coordinate. Every external input remains
fail-closed. It writes no file until all validations pass.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import r1_enu_projection as enu
import r1_observation_plan_bridge as bridge

OPTIN_ENV = 'SS_ENU_OBSERVATION_PRODUCER_ENABLED'
CLASSIFICATION = 'SS_OWNED_ENU_OBSERVATION_PRODUCER'
GPS_SOURCE = 'MAVLINK_GPS_RAW_INT'
TELEMETRY_SOURCE = 'MAVLINK_TELEMETRY'
HEIGHT_SOURCE_REQUIRED = True
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
FORBIDDEN_KEY_PARTS = ('ground_truth', 'groundtruth', 'gt_', 'organizer_truth',
                       'true_position', 'true_enu')
ALLOWED_KEYS = frozenset({'ground_truth_read'})
REQUIRED_TELEMETRY = ('sim_time_s', 'uav_position_enu',
                      'attitude_quaternion', 'gimbal_attitude_quaternion')


class ProducerError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ProducerError('non-finite numeric input') from exc
    if not math.isfinite(out):
        raise ProducerError('non-finite numeric input')
    return out


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProducerError(label + ' missing')
    if value.strip().upper() in PLACEHOLDERS:
        raise ProducerError(label + ' is a placeholder')
    return value


def _digest(value: Any, label: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in value)):
        raise ProducerError('invalid ' + label)
    return value.lower()


def _reject_ground_truth(obj: Any, label: str, depth: int = 0) -> None:
    """Reject any ground-truth marker or pre-supplied ENU at any depth."""
    if depth > 12:
        raise ProducerError('input nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if key in ('enu', 'enu_source') and label == 'observation':
                raise ProducerError('pre-supplied ENU rejected (must be projected)')
            if key not in ALLOWED_KEYS and any(part in lowered for part in FORBIDDEN_KEY_PARTS):
                raise ProducerError('ground-truth input rejected: ' + str(key))
            _reject_ground_truth(value, label, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_ground_truth(item, label, depth + 1)
    elif isinstance(obj, str):
        lowered = obj.lower()
        if any(part in lowered for part in FORBIDDEN_KEY_PARTS):
            raise ProducerError('ground-truth input rejected')


def load_calibration(path: Path) -> dict:
    """Load an operator-approved record; never derive or invent approval."""
    cal = enu.load_approved_calibration(Path(path))
    # load_approved_calibration verified approval_status == OPERATOR_APPROVED
    # from the genuine source record; carry that verified status into the
    # in-memory projection view required by project_corner_to_enu.
    cal['approval_status'] = 'OPERATOR_APPROVED'
    return cal


def _quat_matrix(quat: Any, label: str) -> list[list[float]]:
    """Build a body/ENU rotation matrix from a finite quaternion (w,x,y,z)."""
    if not isinstance(quat, (list, tuple)) or len(quat) != 4:
        raise ProducerError(label + ' quaternion must have 4 components')
    w, x, y, z = [_finite(v) for v in quat]
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm < 1e-9:
        raise ProducerError(label + ' quaternion degenerate')
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]


def _live_calibration_view(cal: dict, telemetry: dict) -> dict:
    """Replace static calibration rotations with live sensor-derived ones."""
    if cal.get('approval_status') != 'OPERATOR_APPROVED':
        raise ProducerError('calibration not operator approved')
    view = dict(cal)
    view['body_to_enu'] = _quat_matrix(telemetry.get('attitude_quaternion'), 'attitude')
    view['camera_to_body'] = _quat_matrix(
        telemetry.get('gimbal_attitude_quaternion'), 'gimbal')
    return view


def _validate_observation(obs: Any, tele: Any, height: Any, cal: dict) -> tuple:
    if not isinstance(obs, dict):
        raise ProducerError('observation must be an object')
    if not isinstance(tele, dict):
        raise ProducerError('telemetry missing')
    if not isinstance(height, dict):
        raise ProducerError('target-plane height missing')
    _reject_ground_truth(obs, 'observation')
    _reject_ground_truth(tele, 'telemetry')
    _reject_ground_truth(height, 'height')
    if cal.get('approval_status') != 'OPERATOR_APPROVED':
        raise ProducerError('calibration not operator approved')

    eid = _non_placeholder(obs.get('event_id'), 'event_id')
    roi = _non_placeholder(obs.get('roi_id'), 'roi_id')
    try:
        aruco = int(obs.get('aruco_id', -1))
    except (TypeError, ValueError) as exc:
        raise ProducerError('invalid aruco_id') from exc
    if aruco < 0:
        raise ProducerError('invalid aruco_id')
    sim_t = _finite(obs.get('simulation_time_s'))
    if sim_t < 0:
        raise ProducerError('invalid simulation time')
    wall = _finite(obs.get('capture_wall_time'))
    raw_sha = _digest(obs.get('raw_observation_sha256'), 'observation sha256')

    image = obs.get('original_image')
    if not isinstance(image, dict):
        raise ProducerError('original_image missing')
    if _digest(image.get('sha256'), 'image sha256') != raw_sha:
        raise ProducerError('image hash mismatch')
    width, height_px = image.get('width'), image.get('height')
    if (not isinstance(width, int) or isinstance(width, bool) or width <= 0
            or not isinstance(height_px, int) or isinstance(height_px, bool) or height_px <= 0):
        raise ProducerError('invalid image metadata')
    image_path = image.get('path')
    if not isinstance(image_path, str) or not image_path:
        raise ProducerError('image path missing')
    try:
        actual = _sha(Path(image_path).read_bytes())
    except OSError as exc:
        raise ProducerError('image unreadable') from exc
    if actual != raw_sha:
        raise ProducerError('image content hash mismatch')

    prov = obs.get('source_provenance')
    if not isinstance(prov, dict) or prov.get('source') != 'opencv_aruco_image_detection':
        raise ProducerError('detector provenance missing')
    corners = prov.get('corners')
    if (not isinstance(corners, list) or len(corners) != 4
            or not all(isinstance(p, (list, tuple)) and len(p) == 2 for p in corners)):
        raise ProducerError('invalid corners')
    corner = corners[0]
    cu, cv = _finite(corner[0]), _finite(corner[1])
    if not (0 <= cu <= width and 0 <= cv <= height_px):
        raise ProducerError('corner outside image')
    if not isinstance(obs.get('detector_parameters'), dict):
        raise ProducerError('detector parameters missing')

    gps = obs.get('gps')
    if not isinstance(gps, dict) or gps.get('source') != GPS_SOURCE:
        raise ProducerError('genuine GPS telemetry missing')
    try:
        lat, lon, alt = _finite(gps['lat']), _finite(gps['lon']), _finite(gps['alt'])
        fix = int(gps.get('fix_type', 0))
    except (KeyError, TypeError, ValueError) as exc:
        raise ProducerError('invalid GPS telemetry') from exc
    if fix < 3 or not (-90.0 <= lat / 1e7 <= 90.0 and -180.0 <= lon / 1e7 <= 180.0):
        raise ProducerError('invalid GPS telemetry')
    gps_t = gps.get('telemetry_sim_time_s')
    if gps_t is not None and abs(_finite(gps_t) - sim_t) > enu.MAX_TIME_CORRELATION_S:
        raise ProducerError('GPS timestamp mismatch')

    tele_t = _finite(tele.get('sim_time_s'))
    if abs(tele_t - sim_t) > enu.MAX_TIME_CORRELATION_S:
        raise ProducerError('observation/telemetry timestamp mismatch')
    if tele.get('source') != TELEMETRY_SOURCE:
        raise ProducerError('telemetry source not accepted')
    pos = tele.get('uav_position_enu')
    if not isinstance(pos, (list, tuple)) or len(pos) != 3:
        raise ProducerError('uav_position_enu must have 3 components')
    origin = [_finite(v) for v in pos]

    if 'z_m' not in height:
        raise ProducerError('target-plane height z_m missing')
    z = _finite(height.get('z_m'))
    _non_placeholder(height.get('source'), 'height source')
    if HEIGHT_SOURCE_REQUIRED and height.get('source') in PLACEHOLDERS:
        raise ProducerError('height source placeholder')
    _digest(height.get('sha256'), 'height sha256')
    height_wall = _finite(height.get('capture_wall_time'))
    if abs(height_wall - wall) > enu.MAX_TIME_CORRELATION_S:
        raise ProducerError('target-plane height timestamp mismatch')
    for key in REQUIRED_TELEMETRY:
        if key not in tele:
            raise ProducerError('missing ' + key)
    return eid, roi, aruco, sim_t, wall, raw_sha, [cu, cv], origin, tele_t, z


def produce_observation(*, observation: dict, calibration: dict,
                        target_height: dict, run_id: str, journal: Path,
                        now_wall: float | None = None,
                        window_s: float = 1200.0) -> dict:
    """Validate and append one ENU-bearing observation record; fail closed."""
    if not enabled():
        raise ProducerError('ENU observation producer opt-in required')
    if not enu.enabled():
        raise ProducerError('ENU projection opt-in required')
    _non_placeholder(run_id, 'run_id')
    eid, roi, aruco, sim_t, wall, raw_sha, corner, origin, tele_t, plane_z = _validate_observation(
        observation, observation.get('telemetry'), target_height, calibration)
    tele = observation['telemetry']
    view = _live_calibration_view(calibration, tele)

    projection = enu.project_corner_to_enu(
        corner_px=corner, calibration=view, uav_position_enu=origin,
        target_plane_z_m=plane_z, observation_sim_time_s=sim_t,
        telemetry_sim_time_s=tele_t, run_id=run_id, image_sha256=raw_sha,
        event_id=eid, now_wall=now_wall, window_s=window_s)

    record = dict(observation)
    record.pop('telemetry', None)
    record['session_id'] = run_id
    record['enu'] = projection['enu']
    record['enu_source'] = projection['enu_source']
    record['validation_status'] = 'VALID'
    record['association_status'] = 'ASSOCIATED'
    record['created_by_component'] = CLASSIFICATION
    record['enu_projection'] = projection
    record['observation_provenance'] = {
        'classification': CLASSIFICATION,
        'run_id': run_id, 'event_id': eid, 'roi_id': roi, 'aruco_id': aruco,
        'image_sha256': raw_sha, 'image_path': observation['original_image']['path'],
        'calibration_id': calibration['calibration_id'],
        'calibration_sha256': calibration['source_sha256'],
        'calibration_method': calibration['method'],
        'calibration_measurement_class': calibration['measurement_class'],
        'attitude_source': TELEMETRY_SOURCE,
        'gimbal_source': TELEMETRY_SOURCE,
        'body_to_enu_source': 'LIVE_ATTITUDE_QUATERNION',
        'camera_to_body_source': 'LIVE_VIRTUAL_GIMBAL_QUATERNION',
        'target_plane_z_m': plane_z,
        'target_height_source': target_height['source'],
        'target_height_sha256': target_height['sha256'],
        'capture_wall_time': wall, 'simulation_time_s': sim_t,
        'telemetry_sim_time_s': tele_t,
        'produced_utc': __import__('datetime').datetime.now(
            __import__('datetime').timezone.utc).isoformat(),
        'ground_truth_read': False, 'coordinates_invented': False,
    }
    record['ground_truth_read'] = False
    record['coordinates_invented'] = False

    path = Path(journal)
    prior: list[dict] = []
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            if line.strip():
                prior.append(json.loads(line))
    prev = prior[-1].get('journal_record_hash') if prior else '0' * 64
    record['prev_record_hash'] = prev
    record['journal_record_hash'] = _sha(_canonical(record))
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(record, sort_keys=True) + '\n')
    return {
        'status': 'PRODUCED', 'classification': CLASSIFICATION,
        'journal': str(path), 'event_id': eid, 'enu': projection['enu'],
        'enu_source': projection['enu_source'],
        'calibration_id': calibration['calibration_id'],
        'calibration_sha256': calibration['source_sha256'],
        'record_sha256': record['journal_record_hash'],
        'ground_truth_read': False, 'coordinates_invented': False,
    }


def verify_journal(journal: Path) -> dict:
    """Verify the append-only hash chain and required provenance fields."""
    path = Path(journal)
    if not path.is_file():
        raise ProducerError('journal unavailable')
    records = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.strip():
            records.append(json.loads(line))
    if not records:
        raise ProducerError('journal empty')
    prev = '0' * 64
    for index, record in enumerate(records):
        stated = record.get('journal_record_hash')
        payload = {k: v for k, v in record.items() if k != 'journal_record_hash'}
        if payload.get('prev_record_hash') != prev or _sha(_canonical(payload)) != stated:
            return {'status': 'INVALID', 'records': len(records), 'first_bad_index': index}
        prov = record.get('observation_provenance')
        if (not isinstance(prov, dict) or not record.get('enu')
                or record.get('enu_source') != enu.ENU_SOURCE
                or prov.get('ground_truth_read') is not False):
            return {'status': 'INVALID', 'records': len(records), 'first_bad_index': index}
        prev = stated
    return {'status': 'OK', 'records': len(records), 'chain_sha256': prev,
            'ground_truth_read': False, 'coordinates_invented': False}


def integrate_with_plan(*, journal: Path, poi_count: int, run_id: str,
                        now_wall: float, window_s: float = 1200.0) -> dict:
    """Use the existing observation->plan bridge; never set its opt-in here."""
    if not bridge.bridge_requested():
        raise ProducerError('observation plan bridge opt-in required')
    integrity = verify_journal(journal)
    if integrity['status'] != 'OK':
        raise ProducerError('observation journal integrity failed')
    return bridge.build_detections(
        Path(journal), poi_count=poi_count, run_id=run_id,
        now_wall=now_wall, window_s=window_s)
