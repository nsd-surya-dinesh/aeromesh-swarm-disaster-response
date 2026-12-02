#!/usr/bin/env python3
"""Explicitly scoped local-development SITL profile.

LOCAL ONLY. This module never launches a process, sends a MAVLink command,
writes a file, or changes production authorization. It is default-disabled and
requires a fresh per-run local operator activation record. It is not an
organizer approval, verifier trust record or signed safety configuration.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

LOCAL_SITL_PROFILE_ENABLED = False
LOCALHOST = re.compile(r'^(?:udp:)?127\.0\.0\.1:(\d+)$')
R_ROOT = Path('/home/surya/pushpak_native')
V6 = R_ROOT / 'final_evidence/ss_meity_r1_authorization_tracking_v6.json'
CORE = R_ROOT / 'ss_diagnostics/ss_meity_mission/mission_core.py'
PRODUCTION_EXPECTATION = {
    'R1_runtime': 'NOT_GRANTED', 'R2': 'NOT_AUTHORIZED', 'R3': 'NOT_AUTHORIZED',
    'G6_closure': 'NOT_CLOSED',
}
ACTIVE: dict | None = None


class LocalProfileError(RuntimeError):
    pass


def verify_production_isolation() -> dict:
    """Read-only check that local activation does not alter production gates."""
    data = json.loads(V6.read_text(encoding='utf-8'))
    observed = {'R1_runtime': data['R1_runtime']['status'], 'R2': data['R2'],
                'R3': data['R3'], 'G6_closure': data['G6']['closure']}
    if observed != PRODUCTION_EXPECTATION:
        raise LocalProfileError('production authorization state differs; local profile refused')
    if 'reason="execution_evidence_required"' not in CORE.read_text(encoding='utf-8'):
        raise LocalProfileError('complete_task guard missing; local profile refused')
    return {'observed': observed, 'complete_task_disabled': True,
            'production_gates_touched': False}


def _endpoint(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise LocalProfileError(f'{label} missing')
    match = LOCALHOST.match(value)
    if not match or not (1024 < int(match.group(1)) < 65536):
        raise LocalProfileError(f'{label} is not a valid localhost endpoint')
    return f'127.0.0.1:{match.group(1)}'


def _validate_fleet(fleet: dict) -> tuple[list[int], dict[int, str]]:
    if not fleet.get('runtime_manifest'):
        raise LocalProfileError('validated runtime manifest required')
    vehicles = fleet.get('vehicles', [])
    if len(vehicles) != 4:
        raise LocalProfileError('local profile requires exactly four vehicles')
    sysids: list[int] = []
    endpoints: dict[int, str] = {}
    for vehicle in vehicles:
        sysid = int(vehicle.get('sysid', -1))
        if sysid not in (1, 2, 3, 4) or sysid in sysids:
            raise LocalProfileError('SYSID outside validated local set 1-4')
        extra = vehicle.get('extra_out') or []
        endpoint = _endpoint(extra[0] if extra else vehicle.get('command'),
                             f'extra_out for SYSID {sysid}')
        _endpoint(vehicle.get('telemetry'), f'telemetry for SYSID {sysid}')
        if not vehicle.get('camera_topic'):
            raise LocalProfileError('manifest camera capability missing')
        if not vehicle.get('spawn_enu'):
            raise LocalProfileError('manifest spawn missing')
        sysids.append(sysid)
        endpoints[sysid] = endpoint
    if sorted(sysids) != [1, 2, 3, 4] or len(set(endpoints.values())) != 4:
        raise LocalProfileError('local fleet identity or endpoints invalid')
    return sorted(sysids), endpoints


def activate_local_sitl(activation: dict, fleet: dict, safety_config, *,
                        now: datetime | None = None) -> dict:
    """Create a per-run local activation context; no side effects."""
    global ACTIVE
    if not LOCAL_SITL_PROFILE_ENABLED:
        raise LocalProfileError('local SITL profile disabled')
    required = ('operator', 'run_id', 'timestamp_utc', 'expiry_utc',
                'local_only', 'physical_disabled', 'production_gates_untouched')
    missing = [key for key in required if activation.get(key) in (None, '', False)]
    if missing:
        raise LocalProfileError('local activation fields missing: ' + ', '.join(missing))
    for key in ('operator', 'run_id'):
        if 'TEST_ONLY' in str(activation[key]):
            raise LocalProfileError(f'TEST_ONLY value rejected for {key}')
    timestamp = str(activation['timestamp_utc'])
    expiry = str(activation['expiry_utc'])
    try:
        start = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        end = datetime.fromisoformat(expiry.replace('Z', '+00:00'))
    except ValueError as exc:
        raise LocalProfileError('activation timestamps invalid') from exc
    reference = now or datetime.now(start.tzinfo)
    if start > reference or end <= reference:
        raise LocalProfileError('activation not currently valid')
    isolation = verify_production_isolation()
    try:
        safety_config.validate()
    except Exception as exc:
        raise LocalProfileError(f'safety configuration invalid: {exc}') from exc
    sysids, endpoints = _validate_fleet(fleet)
    ACTIVE = {
        'scope': 'LOCAL_DEV_SITL_ONLY',
        'activation_id': f'LOCAL_SITL_{activation["run_id"]}',
        'operator': str(activation['operator']),
        'run_id': str(activation['run_id']),
        'timestamp_utc': timestamp, 'expiry_utc': expiry,
        'enabled': True, 'local_only': True, 'physical_disabled': True,
        'sysids': sysids, 'endpoints': endpoints,
        'manifest_source': fleet.get('source'),
        'safety_validated': True,
        'production_gates_touched': False,
        'production_isolation': isolation,
        'approval_claim': False,
    }
    return dict(ACTIVE)


def active_context() -> dict:
    if ACTIVE is None or not ACTIVE.get('enabled'):
        raise LocalProfileError('no active local SITL profile')
    return dict(ACTIVE)


def allows(sysid: int, endpoint: str) -> dict:
    context = active_context()
    sid = int(sysid)
    if sid not in context['sysids']:
        raise LocalProfileError('SYSID outside active local profile')
    if context['endpoints'].get(sid) != endpoint:
        raise LocalProfileError('endpoint differs from active local profile')
    return {'sysid': sid, 'endpoint': endpoint, 'scope': context['scope']}


def deactivate() -> None:
    global ACTIVE
    ACTIVE = None
