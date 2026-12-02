#!/usr/bin/env python3
"""SS-owned terrain/ENU mission integration (default-disabled, offline safe).

Connects approved TerrainProvider samples and dynamic ENU projection to the
live coordinate path. It never substitutes flat terrain, guesses elevations or
reads simulator ground truth. All outputs are fail-closed and carry frame
identity, coordinate provenance and integrity hashes.
"""
from __future__ import annotations

import math
import os
from typing import Any

import r1_dynamic_terrain_enu as dyn
import ss_world_geometry as wg
import r1_meity_config as meity

OPTIN_ENV = 'SS_TERRAIN_ENU_MISSION_ENABLED'
UNAVAILABLE = 'TERRAIN_INPUT_UNAVAILABLE'
CLASSIFICATION = 'SS_TERRAIN_ENU_MISSION_INTEGRATION'
GT_MARKERS = ('ground_truth', 'groundtruth', 'gt_', 'true_enu', 'organizer_truth')


class TerrainENUError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise TerrainENUError('invalid ' + label) from exc
    if not math.isfinite(out):
        raise TerrainENUError('invalid ' + label)
    return out


def _reject_gt(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise TerrainENUError('input nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key != 'ground_truth_read' and any(m in str(key).lower() for m in GT_MARKERS):
                raise TerrainENUError('ground-truth input rejected: ' + str(key))
            _reject_gt(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_gt(item, depth + 1)
    elif isinstance(obj, str) and any(m in obj.lower() for m in GT_MARKERS):
        raise TerrainENUError('ground-truth input rejected')


def validate_frame_identity(geometry: wg.WorldGeometry) -> dict:
    """Validate the authoritative ENU origin, units and world identity."""
    if geometry is None:
        raise TerrainENUError('world geometry missing')
    identity = geometry.geometry_identity()
    frame = identity.get('coordinate_frame')
    if frame not in wg.KNOWN_FRAMES:
        raise TerrainENUError('coordinate frame mismatch')
    if identity.get('units') != 'metres':
        raise TerrainENUError('unit mismatch')
    if (_finite(identity.get('origin_x_m'), 'origin_x') != 0.0
            or _finite(identity.get('origin_y_m'), 'origin_y') != 0.0):
        raise TerrainENUError('invalid coordinate origin')
    if (_finite(identity.get('world_width_m'), 'width') != 1000.0
            or _finite(identity.get('world_height_m'), 'height') != 1000.0):
        raise TerrainENUError('official world geometry mismatch')
    return {'frame': frame, 'units': 'metres', 'origin_enu': [0.0, 0.0],
            'identity': identity}


class TerrainENUContext:
    """Approved terrain provider + calibration + geometry for one run."""

    def __init__(self, *, provider: Any, calibration: dict, geometry: wg.WorldGeometry,
                 run_id: str, now_wall: float):
        if not enabled():
            raise TerrainENUError('terrain ENU integration disabled')
        if provider is None or not hasattr(provider, 'sample'):
            raise TerrainENUError('terrain provider unavailable')
        if not isinstance(calibration, dict) or calibration.get('approval_status') != 'OPERATOR_APPROVED':
            raise TerrainENUError('approved calibration required')
        if not isinstance(run_id, str) or not run_id:
            raise TerrainENUError('run id required')
        self.provider = provider
        self.calibration = calibration
        self.geometry = geometry
        self.frame_identity = validate_frame_identity(geometry)
        self.run_id = run_id
        self.now_wall = _finite(now_wall, 'now_wall')
        self.terrain_z: float | None = None
        self.climb_feasible = True

    def terrain_altitude(self, x: float, y: float, at_wall: float) -> dict:
        sample = self.provider.sample(float(x), float(y), float(at_wall))
        if not isinstance(sample, dict):
            raise TerrainENUError('terrain sample invalid')
        z = _finite(sample.get('z'), 'terrain elevation')
        uncertainty = _finite(sample.get('uncertainty_m'), 'terrain uncertainty')
        if uncertainty < 0 or uncertainty > 0.5:
            raise TerrainENUError('terrain uncertainty unacceptable')
        if sample.get('ground_truth_read') is True:
            raise TerrainENUError('ground-truth terrain sample rejected')
        return {'z_m': z, 'uncertainty_m': uncertainty,
                'frame': self.frame_identity['frame'],
                'integrity_sha256': sample.get('integrity_sha256'),
                'source': sample.get('source_identity', sample.get('source'))}

    def resolve_target(self, *, detection: dict, telemetry: dict,
                       sim_time: float, wall_time: float, image_sha256: str) -> dict:
        """Project one genuine detection to ENU using approved dynamic terrain."""
        _reject_gt(detection)
        _reject_gt(telemetry)
        if detection.get('session_id') != self.run_id:
            raise TerrainENUError('detection session mismatch')
        ai = dict(detection)
        pos = telemetry.get('uav_position_enu')
        if not isinstance(pos, (list, tuple)) or len(pos) != 3:
            raise TerrainENUError('UAV origin missing')
        origin = [_finite(v, 'uav origin') for v in pos]
        if not self.geometry.contains(origin[0], origin[1]):
            raise TerrainENUError('UAV origin outside mission boundary')
        result = dyn.project_dynamic_enu(
            ai=ai, provider=self.provider, calibration=self.calibration,
            uav_position_enu=origin,
            observation_sim_time_s=_finite(sim_time, 'sim time'),
            telemetry_sim_time_s=_finite(telemetry.get('sim_time_s', sim_time), 'telemetry time'),
            image_sha256=image_sha256, run_id=self.run_id,
            event_id=str(detection.get('event_id')),
            observation_wall_time=_finite(wall_time, 'wall time'))
        enu = result['enu']
        if not self.geometry.contains(float(enu[0]), float(enu[1])):
            raise TerrainENUError('projected target outside mission boundary')
        terrain = self.terrain_altitude(enu[0], enu[1], wall_time)
        result.update({'coordinate_frame': self.frame_identity['frame'],
                       'origin_enu': self.frame_identity['origin_enu'],
                       'world_geometry': self.frame_identity['identity'],
                       'terrain_sample': terrain,
                       'provenance': {'classification': CLASSIFICATION,
                                      'run_id': self.run_id,
                                      'terrain_integrity_digest': result.get(
                                          'terrain_integrity_digest'),
                                      'ground_truth_read': False}})
        self.terrain_z = terrain['z_m']
        self.climb_feasible = bool(
            meity.MIN_ALTITUDE_M <= origin[2] - terrain['z_m'] <= meity.MAX_ALTITUDE_M)
        return result

    def validate_target(self, target_enu: Any, origin_enu: Any,
                        at_wall: float) -> dict:
        """Validate an ENU target against approved terrain and world geometry."""
        if not isinstance(target_enu, (list, tuple)) or len(target_enu) < 2:
            raise TerrainENUError('target ENU missing')
        tx, ty = _finite(target_enu[0], 'target x'), _finite(target_enu[1], 'target y')
        if not self.geometry.contains(tx, ty):
            raise TerrainENUError('target outside mission boundary')
        if not isinstance(origin_enu, (list, tuple)) or len(origin_enu) < 3:
            raise TerrainENUError('UAV origin ENU missing')
        ox, oy, oz = [_finite(v, 'origin') for v in origin_enu[:3]]
        if not self.geometry.contains(ox, oy):
            raise TerrainENUError('UAV origin outside mission boundary')
        terrain = self.terrain_altitude(tx, ty, at_wall)
        self.terrain_z = terrain['z_m']
        self.climb_feasible = bool(
            meity.MIN_ALTITUDE_M <= oz - terrain['z_m'] <= meity.MAX_ALTITUDE_M)
        return {'enu': [tx, ty], 'terrain_sample': terrain,
                'coordinate_frame': self.frame_identity['frame'],
                'origin_enu': [0.0, 0.0], 'ground_truth_read': False}

    def install_on_command(self, cmd: Any) -> None:
        """Install terrain-aware altitude/climb facts on the unchanged safety gate."""
        if hasattr(cmd, 'set_terrain_height') and self.terrain_z is not None:
            cmd.set_terrain_height(self.terrain_z)
        if hasattr(cmd, 'set_climb_feasible'):
            cmd.set_climb_feasible(self.climb_feasible)
