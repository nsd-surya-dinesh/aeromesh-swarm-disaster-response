#!/usr/bin/env python3
"""SS-owned default-disabled four-instance SITL orchestration.

Builds per-UAV launch/health/shutdown commands from the runtime manifest. No
process is started while disabled; no MAVLink command is sent by this module.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SITL_ORCHESTRATION_ENABLED = False
SS_SIM_VEHICLE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission/sim_vehicle.py')


class SITLOrchestrationError(RuntimeError):
    pass


def build_instance_configs(manifest: dict, evidence_dir: str | Path) -> list[dict]:
    vehicles = manifest.get('vehicles', [])
    if len(vehicles) != 4:
        raise SITLOrchestrationError('four manifest vehicles required')
    evidence = Path(evidence_dir)
    configs = []
    for index, vehicle in enumerate(vehicles):
        sysid = int(vehicle['sysid'])
        telemetry = str(vehicle.get('telemetry') or '')
        extra = vehicle.get('extra_out') or [vehicle.get('command')]
        if not telemetry or not extra:
            raise SITLOrchestrationError('manifest endpoints missing')
        spawn = vehicle.get('spawn_enu')
        if not isinstance(spawn, (list, tuple)) or len(spawn) < 3:
            raise SITLOrchestrationError('manifest spawn missing')
        camera_topic = vehicle.get('camera_topic')
        if not isinstance(camera_topic, str) or not camera_topic:
            raise SITLOrchestrationError('manifest camera capability missing')
        configs.append({
            'instance': index, 'sysid': sysid, 'name': str(vehicle['name']),
            'vehicle_type': vehicle.get('type'),
            'telemetry': telemetry, 'extra_out': list(extra),
            'spawn_enu': tuple(float(v) for v in spawn[:3]),
            'camera_topic': camera_topic,
            'gps_interface': vehicle.get('gps_interface'),
            'gimbal_interface': vehicle.get('gimbal_interface'),
            'log_dir': str(evidence / f'sitl_{sysid}'),
            'rtl': False,
            'launch_cmd': [sys.executable, str(SS_SIM_VEHICLE),
                           '--instance', str(index), '--sysid', str(sysid),
                           '--model', str(vehicle.get('type') or 'iris')],
        })
    return configs


def launch(manifest: dict, evidence_dir: str | Path) -> dict:
    configs = build_instance_configs(manifest, evidence_dir)
    if not SITL_ORCHESTRATION_ENABLED:
        raise SITLOrchestrationError('four-instance SITL orchestration disabled')
    raise SITLOrchestrationError('runtime launch requires explicit R1/G11 authorization')


def health_check(manifest: dict, evidence_dir: str | Path) -> dict:
    configs = build_instance_configs(manifest, evidence_dir)
    if not SITL_ORCHESTRATION_ENABLED:
        raise SITLOrchestrationError('four-instance SITL orchestration disabled')
    return {'instances': len(configs), 'checks': 'PENDING_AUTHORIZED_RUNTIME'}


def shutdown(manifest: dict, evidence_dir: str | Path) -> dict:
    configs = build_instance_configs(manifest, evidence_dir)
    if not SITL_ORCHESTRATION_ENABLED:
        raise SITLOrchestrationError('four-instance SITL orchestration disabled')
    return {'instances': len(configs), 'shutdown': 'PENDING_AUTHORIZED_RUNTIME'}
