#!/usr/bin/env python3
"""SS-owned four-UAV telemetry→GCS integration adapter (offline safe).

This module does NOT open a socket, start a process, send a MAVLink command or
create synthetic telemetry. It derives a four-stream contract from a validated
runtime manifest and delegates reception/validation to the EXISTING
`r1_participant_p0_integration.ValidatedTelemetry` and the EXISTING
`external_gcs_receiver.py` evidence path. Its purpose is to prevent duplicate
listeners and to document which SYSID/port belongs to which UAV before runtime.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

ROOT = Path('/home/surya/pushpak_native')
GCS_HOST = '127.0.0.1'
GCS_PORT = 15000
EXPECTED_PORTS = {1: 14650, 2: 14660, 3: 14670, 4: 14680}
REQUIRED_TYPES = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')
TRANSPORT = 'UDP_MAVPROXY_OUTPUT'
CLASSIFICATION = 'EXISTING_RECEIVER_FOUR_STREAM_CONTRACT'


class GCSFourUAVIntegrationError(RuntimeError):
    pass


def build_four_stream_config(fleet: dict, *, evidence_dir: Path | None = None) -> dict:
    """Derive four receive streams from the genuine runtime manifest only."""
    if not isinstance(fleet, dict) or not fleet.get('runtime_manifest'):
        raise GCSFourUAVIntegrationError('validated runtime manifest required')
    import r1_participant_p0_integration as p0
    routes = p0.discover_routes(fleet)
    if sorted(routes) != [1, 2, 3, 4]:
        raise GCSFourUAVIntegrationError('four SYSIDs 1-4 required')
    ports = [int(routes[sid]['telemetry_port']) for sid in sorted(routes)]
    if len(set(ports)) != 4 or ports != [EXPECTED_PORTS[s] for s in sorted(routes)]:
        raise GCSFourUAVIntegrationError('telemetry port map conflict')
    if GCS_PORT in ports:
        raise GCSFourUAVIntegrationError('GCS evidence port collides with telemetry')
    vehicles = []
    for sid in sorted(routes):
        route = routes[sid]
        vehicles.append({
            **dict(route),
            'port': int(route['telemetry_port']), 'transport': TRANSPORT,
        })
    return {
        'classification': CLASSIFICATION,
        'receiver': 'EXISTING_VALIDATED_TELEMETRY',
        'gcs_evidence_receiver': {'host': GCS_HOST, 'port': GCS_PORT,
                                  'transport': 'udp'},
        'listener_count': 4, 'duplicate_listener': False,
        'expected_sysids': [1, 2, 3, 4],
        'expected_ports': dict(EXPECTED_PORTS),
        'vehicles': vehicles,
        'required_types': list(REQUIRED_TYPES),
        'freshness_window_s': 5.0,
        'evidence_dir': str(evidence_dir) if evidence_dir else None,
        'manifest_digest': hashlib.sha256(
            repr(sorted((int(k), str(v)) for k, v in routes.items())).encode()).hexdigest(),
        'ground_truth_read': False,
        'runtime_connectivity_proven': False,
    }


def validate_stream_identity(config: dict, port: int, msg: Any) -> dict:
    """Validate one received MAVLink message against its manifest-owned port."""
    import r1_participant_p0_integration as p0
    if not isinstance(config, dict) or config.get('classification') != CLASSIFICATION:
        raise GCSFourUAVIntegrationError('invalid four-stream config')
    try:
        port_value = int(port)
    except (TypeError, ValueError) as exc:
        raise GCSFourUAVIntegrationError('invalid port') from exc
    routes = {int(v['sysid']): dict(v) for v in config.get('vehicles', [])}
    by_port = {int(r['telemetry_port']): sid for sid, r in routes.items()}
    expected = by_port.get(port_value)
    if expected is None:
        return {'accepted': False, 'reason': 'unknown_port', 'port': port_value}
    validator = p0.TelemetrySourceValidator(routes)
    accepted = validator.accept(port_value, msg)
    try:
        observed = int(msg.get_srcSystem())
    except Exception:
        observed = None
    return {'accepted': bool(accepted and observed == expected),
            'port': port_value, 'expected_sysid': expected,
            'observed_sysid': observed, 'reason': None if accepted else 'identity_mismatch'}


def prepare_existing_receiver(config: dict) -> dict:
    """Return a lifecycle descriptor for the EXISTING receiver, without starting it."""
    import r1_participant_p0_integration as p0
    if not isinstance(config, dict) or config.get('classification') != CLASSIFICATION:
        raise GCSFourUAVIntegrationError('invalid four-stream config')
    if config.get('duplicate_listener') is not False or config.get('listener_count') != 4:
        raise GCSFourUAVIntegrationError('duplicate listener guard failed')
    routes = {int(v['sysid']): dict(v) for v in config['vehicles']}
    telemetry = p0.ValidatedTelemetry(routes, Path(config['evidence_dir'])
                                      if config.get('evidence_dir') else None)
    return {
        'status': 'READY_FOR_LIVE_START',
        'receiver_class': telemetry.__class__.__name__,
        'ports': sorted(int(v['telemetry_port']) for v in telemetry.routes.values()),
        'required_types': list(REQUIRED_TYPES),
        'started': False, 'commands_sent': False,
        'runtime_connectivity_proven': False,
    }


def assess_lifecycle(status: dict | None) -> dict:
    """Fail closed unless the existing receiver shut down cleanly."""
    if not isinstance(status, dict) or not status.get('complete'):
        return {'status': 'SHUTDOWN_NOT_CLEAN', 'accepted': False}
    receiver = status.get('receiver') or {}
    recorder = status.get('recorder') or {}
    ok = (bool(receiver.get('complete')) and bool(recorder.get('complete'))
          and bool(status.get('monitor_joined')))
    return {'status': 'SHUTDOWN_CLEAN' if ok else 'SHUTDOWN_NOT_CLEAN',
            'accepted': ok,
            'counters': recorder.get('counters', {})}


def correlation_contract(*, sysid: int, event_id: str, wall_time: float,
                         gcs_host: str = GCS_HOST, gcs_port: int = GCS_PORT) -> dict:
    """Validate fields needed to correlate one telemetry event with GCS receipt."""
    import math
    try:
        sid = int(sysid); port = int(gcs_port); wall = float(wall_time)
    except (TypeError, ValueError) as exc:
        raise GCSFourUAVIntegrationError('invalid correlation input') from exc
    if sid not in EXPECTED_PORTS or not (1024 < port < 65536) or not math.isfinite(wall):
        raise GCSFourUAVIntegrationError('invalid correlation input')
    if not isinstance(event_id, str) or not event_id.strip():
        raise GCSFourUAVIntegrationError('event_id required')
    if gcs_host != GCS_HOST:
        raise GCSFourUAVIntegrationError('non-loopback endpoint requires trust bundle')
    return {'correlation_status': 'CONTRACT_VALID', 'sysid': sid,
            'event_id': event_id, 'gcs_endpoint': f'{gcs_host}:{port}',
            'wall_time': wall, 'receipt_verified': False}
