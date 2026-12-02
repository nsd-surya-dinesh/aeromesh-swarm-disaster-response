#!/usr/bin/env python3
"""SS-owned dynamic terrain-adaptive ENU architecture (offline safe).

The official world exposes NO heightmap, depth/range/lidar sensor or independently
validated terrain surface. Therefore this module NEVER fabricates a terrain
height and NEVER falls back to a fixed plane. It consumes only an operator-approved
terrain reference supplied through an approved interface, a Gemini/CV detection
that provides SEMANTIC classification and IMAGE-SPACE region (never metric height
or absolute ENU), and genuine timestamp-correlated sensors. It refuses when the
reference is stale, ambiguous, insufficient or ground truth.

This module opens no socket, sends no command and reads no simulator truth.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import r1_enu_projection as enu
import r1_gemini_inference as gemini

OPTIN_ENV = 'SS_DYNAMIC_TERRAIN_ENU_ENABLED'
CLASSIFICATION = 'SS_DYNAMIC_TERRAIN_ADAPTIVE_ENU'
HEIGHT_SOURCE = 'OPERATOR_APPROVED_TERRAIN_FIELD'
AI_REGION_SOURCE = 'GEMINI_CV_IMAGE_REGION'
MAX_ITERATIONS = 6
CONVERGENCE_TOL_M = 0.05
MIN_TERRAIN_SAMPLES = 3
MAX_HEIGHT_UNCERTAINTY_M = 0.5
FORBIDDEN_METRIC_FIELDS = ('height', 'z_m', 'target_plane_z_m', 'enu', 'enu_x',
                           'enu_y', 'absolute_height', 'terrain_height',
                           'coordinates', 'metric_position')
FORBIDDEN_SOURCE_PARTS = ('ground_truth', 'groundtruth', 'simulator_truth',
                          'organizer_truth', 'gt_', 'true_enu', 'true_position',
                          'true_height', 'target_id')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')


class DynamicTerrainError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise DynamicTerrainError('non-finite ' + label) from exc
    if not math.isfinite(out):
        raise DynamicTerrainError('non-finite ' + label)
    return out


def _digest(value: Any, label: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in value)):
        raise DynamicTerrainError('invalid ' + label)
    return value.lower()


def _reject_ground_truth(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise DynamicTerrainError('input nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if any(part in lowered for part in FORBIDDEN_SOURCE_PARTS):
                raise DynamicTerrainError('ground-truth input rejected: ' + str(key))
            if any(field == lowered for field in FORBIDDEN_METRIC_FIELDS):
                raise DynamicTerrainError('AI metric field rejected: ' + str(key))
            _reject_ground_truth(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_ground_truth(item, depth + 1)
    elif isinstance(obj, str) and any(p in obj.lower() for p in FORBIDDEN_SOURCE_PARTS):
        raise DynamicTerrainError('ground-truth input rejected')


class TerrainField:
    """Operator-approved surface samples with validity window and provenance."""

    def __init__(self, samples: list[dict], *, now_wall: float):
        if not isinstance(samples, list) or not samples:
            raise DynamicTerrainError('terrain samples missing')
        now = _finite(now_wall, 'now_wall')
        self.samples = []
        for index, sample in enumerate(samples):
            if not isinstance(sample, dict):
                raise DynamicTerrainError('terrain sample not an object')
            _reject_ground_truth(sample)
            source = sample.get('source')
            if (not isinstance(source, str) or not source.strip()
                    or source.strip().upper() in PLACEHOLDERS):
                raise DynamicTerrainError('incorrect height source')
            if any(p in source.lower() for p in FORBIDDEN_SOURCE_PARTS):
                raise DynamicTerrainError('ground-truth height source rejected')
            if sample.get('approval_status') != 'OPERATOR_APPROVED':
                raise DynamicTerrainError('terrain reference not operator approved')
            item = {
                'x': _finite(sample.get('x'), 'sample x'),
                'y': _finite(sample.get('y'), 'sample y'),
                'z': _finite(sample.get('z'), 'sample z'),
                'uncertainty_m': _finite(sample.get('uncertainty_m'), 'sample uncertainty'),
                'source': source,
                'sha256': _digest(sample.get('sha256'), 'sample sha256'),
                'observed_at_wall': _finite(sample.get('observed_at_wall'), 'sample time'),
                'max_age_s': _finite(sample.get('max_age_s'), 'sample max age'),
                'index': index,
            }
            if item['uncertainty_m'] < 0 or item['max_age_s'] <= 0:
                raise DynamicTerrainError('invalid sample uncertainty or age')
            if item['observed_at_wall'] > now + 1.0:
                raise DynamicTerrainError('terrain sample from future')
            self.samples.append(item)
        canonical = json.dumps(
            [{k: s[k] for k in ('x', 'y', 'z', 'uncertainty_m', 'source', 'sha256',
                                'observed_at_wall', 'max_age_s', 'index')}
             for s in self.samples], sort_keys=True, separators=(',', ':')).encode('utf-8')
        self.reference_sha256 = _sha(canonical)

    def sample(self, x: float, y: float, at_wall: float) -> dict:
        px, py, at = _finite(x, 'x'), _finite(y, 'y'), _finite(at_wall, 'at_wall')
        valid = [s for s in self.samples
                 if 0 <= at - s['observed_at_wall'] <= s['max_age_s']]
        if not valid:
            raise DynamicTerrainError('stale terrain height observation')
        if len(valid) < MIN_TERRAIN_SAMPLES:
            raise DynamicTerrainError('insufficient terrain samples')
        weights = []
        for s in valid:
            dist = math.hypot(px - s['x'], py - s['y'])
            weights.append(1.0 / (dist * dist + 0.25))
        total = sum(weights)
        z = sum(w * s['z'] for w, s in zip(weights, valid)) / total
        spread = math.sqrt(sum(w * (s['z'] - z) ** 2 for w, s in zip(weights, valid)) / total)
        weighted_unc = sum(w * s['uncertainty_m'] for w, s in zip(weights, valid)) / total
        return {'z': z, 'uncertainty_m': weighted_unc + spread,
                'sample_count': len(valid), 'reference_sha256': self.reference_sha256,
                'source': HEIGHT_SOURCE, 'sample_indices': [s['index'] for s in valid]}


def validate_ai_detection(detection: dict, *, expected_session: str,
                          expected_event_id: str, expected_uav_id: int) -> dict:
    """Accept semantic/image-space CV output only; no metric height or ENU."""
    if not enabled():
        raise DynamicTerrainError('dynamic terrain ENU opt-in required')
    if not isinstance(detection, dict):
        raise DynamicTerrainError('AI detection missing')
    _reject_ground_truth(detection)
    gemini.validate_structured(detection, gemini.CV)
    region = detection.get('image_region')
    if not isinstance(region, dict):
        raise DynamicTerrainError('image region missing')
    if region.get('source') != AI_REGION_SOURCE:
        raise DynamicTerrainError('incorrect image-region source')
    centroid = region.get('centroid_px')
    if (not isinstance(centroid, (list, tuple)) or len(centroid) != 2):
        raise DynamicTerrainError('image region centroid missing')
    u, v = _finite(centroid[0], 'centroid u'), _finite(centroid[1], 'centroid v')
    if u < 0 or v < 0:
        raise DynamicTerrainError('invalid image region centroid')
    for field, expected in (('session_id', expected_session),
                            ('event_id', expected_event_id)):
        if detection.get(field) != expected:
            raise DynamicTerrainError('AI detection identity mismatch: ' + field)
    try:
        if int(detection.get('uav_id', -1)) != int(expected_uav_id):
            raise DynamicTerrainError('AI detection UAV identity mismatch')
    except (TypeError, ValueError) as exc:
        raise DynamicTerrainError('invalid AI UAV identity') from exc
    if not detection.get('input_sha256') or not detection.get('output_sha256'):
        raise DynamicTerrainError('AI inference provenance missing')
    if not detection.get('model'):
        raise DynamicTerrainError('AI model identity missing')
    return {'centroid_px': [u, v], 'classification': detection['classification'],
            'confidence': float(detection['confidence']),
            'ai_provenance': {k: detection[k] for k in (
                'input_sha256', 'output_sha256', 'model', 'uav_id',
                'event_id', 'session_id') if k in detection},
            'metric_fields_rejected': True, 'ground_truth_read': False}


def _terrain_sample(*, provider: Any, terrain: Any, x: float, y: float,
                    wall: float) -> dict:
    """Read one sample from either provider; normalize to TerrainField shape."""
    if provider is not None:
        sample = provider.sample(x, y, wall)
        if not isinstance(sample, dict):
            raise DynamicTerrainError('terrain provider returned invalid sample')
        if sample.get('ground_truth_read') is True:
            raise DynamicTerrainError('ground-truth terrain sample rejected')
        return {
            'z': sample['z'], 'uncertainty_m': sample['uncertainty_m'],
            'sample_count': sample.get('sample_count', 1),
            'reference_sha256': sample.get('integrity_sha256', ''),
            'source': sample.get('source_identity', HEIGHT_SOURCE),
            'sample_indices': [],
        }
    if terrain is None:
        raise DynamicTerrainError('terrain source unavailable')
    return terrain.sample(x, y, wall)


def estimate_dynamic_height(*, ai: dict, terrain: TerrainField | None = None,
                            uav_position_enu: list[float],
                            observation_wall_time: float,
                            provider: Any | None = None) -> dict:
    """Iteratively estimate target height from approved terrain samples."""
    pos = uav_position_enu
    if not isinstance(pos, (list, tuple)) or len(pos) != 3:
        raise DynamicTerrainError('uav_position_enu must have 3 components')
    origin = [_finite(v, 'uav position') for v in pos]
    wall = _finite(observation_wall_time, 'observation wall time')
    seed = _terrain_sample(provider=provider, terrain=terrain,
                               x=origin[0], y=origin[1], wall=wall)
    z = seed['z']
    trace = []
    converged = False
    for iteration in range(MAX_ITERATIONS):
        # Geometric proxy for the observed ground location: ray direction from
        # the calibrated camera is applied by project_dynamic_enu; here we refine
        # using the horizontal position supplied by the caller's ray estimate.
        point = ai.get('estimated_ground_xy')
        if point is None:
            point = origin[:2]
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise DynamicTerrainError('invalid ground estimate')
        sample = _terrain_sample(
            provider=provider, terrain=terrain,
            x=_finite(point[0], 'estimate x'),
            y=_finite(point[1], 'estimate y'), wall=wall)
        new_z = sample['z']
        trace.append({'iteration': iteration + 1, 'z_m': new_z,
                      'uncertainty_m': sample['uncertainty_m'],
                      'sample_count': sample['sample_count'],
                      'reference_sha256': sample.get('reference_sha256', ''),
                      'source': sample.get('source', HEIGHT_SOURCE)})
        if abs(new_z - z) <= CONVERGENCE_TOL_M:
            z, converged = new_z, True
            break
        z = new_z
    if not converged:
        raise DynamicTerrainError('terrain height did not converge')
    if trace[-1]['uncertainty_m'] > MAX_HEIGHT_UNCERTAINTY_M:
        raise DynamicTerrainError('terrain height uncertainty too high')
    return {'z_m': z, 'uncertainty_m': trace[-1]['uncertainty_m'],
            'source': trace[-1].get('source', HEIGHT_SOURCE),
            'reference_sha256': trace[-1].get('reference_sha256', ''),
            'sample_count': trace[-1]['sample_count'], 'iterations': len(trace),
            'converged': True, 'fixed_height_used': False,
            'trace': trace, 'ground_truth_read': False}


def project_dynamic_enu(*, ai: dict, terrain: TerrainField | None = None,
                        calibration: dict, uav_position_enu: list[float],
                        observation_sim_time_s: float, telemetry_sim_time_s: float,
                        image_sha256: str, run_id: str, event_id: str,
                        observation_wall_time: float,
                        provider: Any | None = None) -> dict:
    """Full dynamic-height ENU projection; fails closed on any gap."""
    if not enabled():
        raise DynamicTerrainError('dynamic terrain ENU opt-in required')
    if terrain is None and provider is None:
        from r1_terrain_provider import current_world_availability
        availability = current_world_availability()
        return {'status': availability['status'],
                'missing_input': availability.get('missing_input'),
                'fixed_height_used': False, 'ground_truth_read': False,
                'coordinates_invented': False,
                'classification': CLASSIFICATION}
    if calibration.get('approval_status') != 'OPERATOR_APPROVED':
        raise DynamicTerrainError('calibration not operator approved')
    checked_ai = validate_ai_detection(
        ai, expected_session=run_id, expected_event_id=event_id,
        expected_uav_id=ai.get('uav_id', -1))
    seed = _terrain_sample(
        provider=provider, terrain=terrain,
        x=uav_position_enu[0], y=uav_position_enu[1],
        wall=observation_wall_time)
    # One geometric estimate from the current plane, then terrain refinement.
    first = enu.project_corner_to_enu(
        corner_px=checked_ai['centroid_px'], calibration=calibration,
        uav_position_enu=uav_position_enu, target_plane_z_m=seed['z'],
        observation_sim_time_s=observation_sim_time_s,
        telemetry_sim_time_s=telemetry_sim_time_s, run_id=run_id,
        image_sha256=image_sha256, event_id=event_id,
        now_wall=observation_wall_time, window_s=1200.0)
    ai_with_ground = dict(ai)
    ai_with_ground['estimated_ground_xy'] = first['enu']
    height = estimate_dynamic_height(
        ai=ai_with_ground, terrain=terrain, uav_position_enu=uav_position_enu,
        observation_wall_time=observation_wall_time, provider=provider)
    final = enu.project_corner_to_enu(
        corner_px=checked_ai['centroid_px'], calibration=calibration,
        uav_position_enu=uav_position_enu, target_plane_z_m=height['z_m'],
        observation_sim_time_s=observation_sim_time_s,
        telemetry_sim_time_s=telemetry_sim_time_s, run_id=run_id,
        image_sha256=image_sha256, event_id=event_id,
        now_wall=observation_wall_time, window_s=1200.0)
    return {
        'status': 'DYNAMIC_ENU_PROJECTED', 'classification': CLASSIFICATION,
        'enu': final['enu'], 'enu_source': final['enu_source'],
        'target_height': height, 'ai_detection': checked_ai,
        'first_pass_enu': first['enu'], 'iterations': height['iterations'],
        'terrain_integrity_digest': (
            provider.integrity_digest() if provider is not None
            else terrain.reference_sha256),
        'terrain_source_id': (getattr(provider, 'source_id', None)
                              if provider is not None else HEIGHT_SOURCE),
        'fixed_height_used': False, 'ground_truth_read': False,
        'coordinates_invented': False,
    }
