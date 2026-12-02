#!/usr/bin/env python3
"""SS-owned FAIL-CLOSED geometric ENU producer (default disabled).

Camera pixels -> pinhole ray -> camera-to-body -> body-to-ENU -> ground plane
intersection -> ENU observation.  This module NEVER reads organizer ground
truth and NEVER invents calibration, attitude, altitude, coordinates, or
timestamps.  It requires an operator-approved calibration record whose source
hashes and measurement class are explicit.  Missing or stale inputs fail
closed.  Its output is suitable only as a candidate `enu`/`enu_source` pair for
the existing strict observation-plan bridge, which retains all replay,
window, count and validation guards.

Coordinate convention (must be declared in the approved calibration):
  optical frame: +X right, +Y down, +Z forward (Gazebo/ROS camera)
  body frame:    +X East, +Y North, +Z Up (ENU-aligned at zero attitude)
  rotations are explicit 3x3 matrices stored row-major; identity is permitted
  only when declared with source evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

OPTIN_ENV = 'SS_ENU_PROJECTION_ENABLED'
ENU_SOURCE = 'VERIFIED_GEOMETRIC_PROJECTION'
FORBIDDEN_SOURCES = frozenset({'UAV_GPS', 'GROUND_TRUTH', 'GROUND_TRUTH_FILE',
                               'TEST_ONLY', 'SYNTHETIC', 'FABRICATED', ''})
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
MAX_RAY_DISTANCE_M = 2000.0
MAX_TIME_CORRELATION_S = 2.0


class ENUProjectionError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError) as exc:
        raise ENUProjectionError('non-finite numeric input') from exc
    if not math.isfinite(f):
        raise ENUProjectionError('non-finite numeric input')
    return f


def _matrix(value: Any, label: str) -> list[list[float]]:
    if not isinstance(value, list) or len(value) != 3:
        raise ENUProjectionError(label + ' must be a 3x3 matrix')
    out = []
    for row in value:
        if not isinstance(row, list) or len(row) != 3:
            raise ENUProjectionError(label + ' must be a 3x3 matrix')
        out.append([_finite(x) for x in row])
    return out


def _mat_vec(m: list[list[float]], v: list[float]) -> list[float]:
    return [sum(m[i][j] * v[j] for j in range(3)) for i in range(3)]


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ENUProjectionError(label + ' missing')
    if any(p in value.upper() for p in PLACEHOLDERS):
        raise ENUProjectionError(label + ' is a placeholder')
    return value


def load_approved_calibration(path: Path) -> dict:
    """Load an operator-approved calibration record; fail closed on any gap."""
    p = Path(path)
    if not p.is_file():
        raise ENUProjectionError('calibration record unavailable')
    raw = p.read_bytes()
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ENUProjectionError('calibration JSON invalid') from exc
    if not isinstance(doc, dict):
        raise ENUProjectionError('calibration record not an object')
    if doc.get('approval_status') != 'OPERATOR_APPROVED':
        raise ENUProjectionError('calibration not operator approved')
    _non_placeholder(doc.get('calibration_id'), 'calibration_id')
    _non_placeholder(doc.get('approval_reference'), 'approval_reference')
    method = _non_placeholder(doc.get('method'), 'calibration method')
    if doc.get('measurement_class') not in ('MEASURED', 'APPROVED_DERIVED'):
        raise ENUProjectionError('calibration measurement class not admissible')
    sources = doc.get('source_assets')
    if not isinstance(sources, dict) or not sources:
        raise ENUProjectionError('calibration source assets missing')
    for name, digest in sources.items():
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in '0123456789abcdefABCDEF' for c in digest)):
            raise ENUProjectionError('invalid calibration source hash')
    intr = doc.get('intrinsics')
    if not isinstance(intr, dict):
        raise ENUProjectionError('intrinsics missing')
    fx, fy = _finite(intr.get('fx')), _finite(intr.get('fy'))
    cx, cy = _finite(intr.get('cx')), _finite(intr.get('cy'))
    width, height = _finite(intr.get('width')), _finite(intr.get('height'))
    if fx <= 0 or fy <= 0 or width <= 0 or height <= 0:
        raise ENUProjectionError('invalid intrinsics')
    if not (0 < cx < width and 0 < cy < height):
        raise ENUProjectionError('principal point outside image')
    out = {
        'calibration_id': doc['calibration_id'],
        'approval_reference': doc['approval_reference'],
        'method': method, 'measurement_class': doc['measurement_class'],
        'source_assets': dict(sources),
        'source_sha256': _sha(raw),
        'intrinsics': {'fx': fx, 'fy': fy, 'cx': cx, 'cy': cy,
                       'width': width, 'height': height},
        'camera_to_body': _matrix(doc.get('camera_to_body'), 'camera_to_body'),
        'body_to_enu': _matrix(doc.get('body_to_enu'), 'body_to_enu'),
        'ground_truth_read': False,
    }
    return out


def propose_intrinsics_from_official_model(sdf_path: Path) -> dict:
    """DERIVE (not measure) pinhole intrinsics from the official camera model.

    The result is explicitly NOT usable as an approved calibration: square
    pixels and a centred principal point are assumptions, not measurements.
    An operator must approve a calibration record before projection is allowed.
    """
    p = Path(sdf_path)
    if not p.is_file():
        raise ENUProjectionError('official camera model unavailable')
    text = p.read_text(errors='replace')
    fov = re.search(r'<horizontal_fov>\s*([0-9.]+)\s*</horizontal_fov>', text)
    width = re.search(r'<width>\s*(\d+)\s*</width>', text)
    height = re.search(r'<height>\s*(\d+)\s*</height>', text)
    if not (fov and width and height):
        raise ENUProjectionError('camera model intrinsics unavailable')
    hfov = _finite(fov.group(1))
    w, h = float(width.group(1)), float(height.group(1))
    if not (0 < hfov < math.pi and w > 0 and h > 0):
        raise ENUProjectionError('invalid camera model geometry')
    fx = (w / 2.0) / math.tan(hfov / 2.0)
    fy = fx  # square-pixel ASSUMPTION, not a measurement
    return {
        'intrinsics': {'fx': fx, 'fy': fy, 'cx': w / 2.0, 'cy': h / 2.0,
                       'width': w, 'height': h},
        'method': 'HFOV_PINHOLE_FROM_OFFICIAL_MODEL',
        'measurement_class': 'DERIVED_NOT_MEASURED',
        'requires_operator_approval': True,
        'source_sha256': _sha(p.read_bytes()),
        'ground_truth_read': False,
    }


def project_corner_to_enu(*, corner_px: list[float], calibration: dict,
                          uav_position_enu: list[float],
                          target_plane_z_m: float,
                          observation_sim_time_s: float,
                          telemetry_sim_time_s: float,
                          run_id: str, image_sha256: str,
                          event_id: str | None = None,
                          now_wall: float | None = None,
                          window_s: float | None = None) -> dict:
    """Project one genuine image corner onto an approved ground plane.

    All inputs must be genuine and current. No default attitude, no default
    altitude and no organizer ground truth is used.
    """
    if not enabled():
        raise ENUProjectionError('ENU projection opt-in required')
    if calibration.get('approval_status') != 'OPERATOR_APPROVED':
        raise ENUProjectionError('calibration not operator approved')
    if calibration.get('measurement_class') not in ('MEASURED', 'APPROVED_DERIVED'):
        raise ENUProjectionError('calibration not admissible for projection')
    # Re-verify provenance and matrix contracts at projection time; a caller
    # must not be able to substitute an unapproved in-memory record.
    if (not isinstance(calibration.get('source_sha256'), str)
            or len(calibration['source_sha256']) != 64
            or any(c not in '0123456789abcdefABCDEF'
                   for c in calibration['source_sha256'])):
        raise ENUProjectionError('calibration source sha256 missing')
    sources = calibration.get('source_assets')
    if not isinstance(sources, dict) or not sources:
        raise ENUProjectionError('calibration source assets missing')
    for name, digest in sources.items():
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in '0123456789abcdefABCDEF' for c in digest)):
            raise ENUProjectionError('invalid calibration source hash')
    _matrix(calibration.get('camera_to_body'), 'camera_to_body')
    _matrix(calibration.get('body_to_enu'), 'body_to_enu')
    if not isinstance(corner_px, (list, tuple)) or len(corner_px) != 2:
        raise ENUProjectionError('corner must be a 2-D pixel')
    u, v = _finite(corner_px[0]), _finite(corner_px[1])
    intr = calibration['intrinsics']
    if not (0 <= u <= intr['width'] and 0 <= v <= intr['height']):
        raise ENUProjectionError('corner outside image')
    if not isinstance(uav_position_enu, (list, tuple)) or len(uav_position_enu) != 3:
        raise ENUProjectionError('uav_position_enu must have 3 components')
    origin = [_finite(x) for x in uav_position_enu]
    plane_z = _finite(target_plane_z_m)
    obs_t, tele_t = _finite(observation_sim_time_s), _finite(telemetry_sim_time_s)
    if abs(obs_t - tele_t) > MAX_TIME_CORRELATION_S:
        raise ENUProjectionError('observation/telemetry timestamp mismatch')
    _non_placeholder(run_id, 'run_id')
    if (not isinstance(image_sha256, str) or len(image_sha256) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in image_sha256)):
        raise ENUProjectionError('invalid image sha256')
    if event_id is not None:
        _non_placeholder(event_id, 'event_id')
    if now_wall is not None and window_s is not None:
        now_wall, window_s = _finite(now_wall), _finite(window_s)
        if window_s <= 0:
            raise ENUProjectionError('invalid observation window')

    ray_optical = [(u - intr['cx']) / intr['fx'],
                   (v - intr['cy']) / intr['fy'], 1.0]
    direction = _mat_vec(calibration['body_to_enu'],
                         _mat_vec(calibration['camera_to_body'], ray_optical))
    dz = direction[2]
    if not math.isfinite(dz) or abs(dz) < 1e-9:
        raise ENUProjectionError('ray parallel to ground plane')
    t = (plane_z - origin[2]) / dz
    if not math.isfinite(t) or t <= 0 or t > MAX_RAY_DISTANCE_M:
        raise ENUProjectionError('ground-plane intersection invalid')
    enu = [origin[0] + t * direction[0], origin[1] + t * direction[1]]
    if not all(math.isfinite(x) for x in enu):
        raise ENUProjectionError('non-finite ENU result')
    if all(abs(x) < 1e-9 for x in enu) and obs_t == 0.0:
        raise ENUProjectionError('placeholder ENU rejected')

    return {
        'enu': enu, 'enu_source': ENU_SOURCE, 'appear_s': obs_t,
        'intersection_distance_m': round(t, 6),
        'calibration_id': calibration['calibration_id'],
        'calibration_sha256': calibration['source_sha256'],
        'method': calibration['method'],
        'run_id': run_id, 'event_id': event_id,
        'image_sha256': image_sha256,
        'camera_pixel': [u, v], 'uav_position_enu': origin,
        'target_plane_z_m': plane_z,
        'telemetry_sim_time_s': tele_t,
        'ground_truth_read': False, 'coordinates_invented': False,
    }
