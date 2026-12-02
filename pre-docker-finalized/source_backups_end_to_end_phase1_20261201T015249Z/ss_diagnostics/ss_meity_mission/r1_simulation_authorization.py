#!/usr/bin/env python3
"""Explicit participant-local simulation command authorization.

This capability replaces legacy global command-flag toggling. It is a
participant-owned, validated token bound to one runtime manifest and one
bounded UTC window. It never enables a physical command path, never grants
organizer approval and never authorizes an external MAVLink endpoint.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import sim_command_bridge as bridge

SCOPE = 'PARTICIPANT_LOCAL_SIMULATION_ONLY'
CLASSIFICATION = 'SS_PARTICIPANT_SIMULATION_AUTHORIZATION'
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
PHYSICAL_SAFETY_REQUIRED = {"enabled": False, "command_enable": False, "dry_run": True}


class SimulationAuthorizationError(RuntimeError):
    pass


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _utc(value: Any, label: str) -> float:
    if not isinstance(value, str) or not value.strip():
        raise SimulationAuthorizationError(label + ' missing')
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError as exc:
        raise SimulationAuthorizationError(label + ' invalid') from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SimulationAuthorizationError(label + ' missing')
    upper = value.strip().upper()
    if any(marker in upper for marker in PLACEHOLDERS):
        raise SimulationAuthorizationError(label + ' placeholder rejected')
    return value.strip()


@dataclass(frozen=True)
class SimulationAuthorization:
    """Explicit, bounded authorization for simulation-only command bridges."""

    run_id: str
    fleet_sha256: str
    sysids: tuple[int, ...]
    issued_utc: str
    expires_utc: str
    scope: str = SCOPE
    local_only: bool = True
    physical_disabled: bool = True
    seed: int | None = None

    def token_sha256(self) -> str:
        return canonical_sha256({
            'run_id': self.run_id, 'fleet_sha256': self.fleet_sha256,
            'sysids': list(self.sysids), 'issued_utc': self.issued_utc,
            'expires_utc': self.expires_utc, 'scope': self.scope,
            'local_only': self.local_only, 'physical_disabled': self.physical_disabled,
            'seed': self.seed})

    def validate(self, *, fleet: dict, sysids: Any | None = None,
                 now_wall: float | None = None) -> dict:
        if bridge.PHYSICAL_SAFETY != PHYSICAL_SAFETY_REQUIRED:
            raise SimulationAuthorizationError('physical command path must remain fail-closed')
        _text(self.run_id, 'run_id')
        if self.scope != SCOPE:
            raise SimulationAuthorizationError('authorization scope mismatch')
        if self.local_only is not True or self.physical_disabled is not True:
            raise SimulationAuthorizationError('authorization is not local-only and physical-disabled')
        if not isinstance(fleet, dict) or fleet.get('runtime_manifest') is not True:
            raise SimulationAuthorizationError('validated runtime manifest required')
        if canonical_sha256(fleet) != self.fleet_sha256:
            raise SimulationAuthorizationError('fleet identity mismatch')
        expected = tuple(int(v.get('sysid')) for v in fleet.get('vehicles', []))
        if tuple(int(s) for s in self.sysids) != expected:
            raise SimulationAuthorizationError('SYSID set mismatch')
        if sysids is not None and tuple(int(s) for s in sysids) != expected:
            raise SimulationAuthorizationError('requested SYSID set mismatch')
        issued = _utc(self.issued_utc, 'issued_utc')
        expires = _utc(self.expires_utc, 'expires_utc')
        now = time.time() if now_wall is None else float(now_wall)
        if not math.isfinite(now) or now < issued or now > expires:
            raise SimulationAuthorizationError('authorization outside validity window')
        return {'classification': CLASSIFICATION, 'run_id': self.run_id,
                'token_sha256': self.token_sha256(), 'scope': self.scope,
                'sysids': list(expected), 'fleet_sha256': self.fleet_sha256,
                'physical_safety': dict(bridge.PHYSICAL_SAFETY)}


def issue(*, r1_plan: dict, g11_plan: dict, fleet: dict,
          now_wall: float | None = None, lifetime_s: float = 1080.0) -> SimulationAuthorization:
    """Issue a bounded participant-local authorization from validated plans."""
    if bridge.PHYSICAL_SAFETY != PHYSICAL_SAFETY_REQUIRED:
        raise SimulationAuthorizationError('physical command path must remain fail-closed')
    if not isinstance(r1_plan, dict) or not isinstance(g11_plan, dict):
        raise SimulationAuthorizationError('participant plans required')
    run_id = _text(r1_plan.get('run_id'), 'run_id')
    if r1_plan.get('scope') != 'LOCAL_DEV_SITL_ONLY':
        raise SimulationAuthorizationError('plan scope is not local SITL')
    if r1_plan.get('local_only') is not True or r1_plan.get('physical_disabled') is not True:
        raise SimulationAuthorizationError('plan is not local-only and physical-disabled')
    if r1_plan.get('production_gates_untouched') is not True:
        raise SimulationAuthorizationError('plan does not preserve production gates')
    if g11_plan.get('plan_class') != 'PART2_PARTICIPANT_DELIVERABLE':
        raise SimulationAuthorizationError('G11 participant plan class required')
    if not isinstance(fleet, dict) or fleet.get('runtime_manifest') is not True:
        raise SimulationAuthorizationError('validated runtime manifest required')
    vehicles = fleet.get('vehicles')
    if not isinstance(vehicles, list) or len(vehicles) != 4:
        raise SimulationAuthorizationError('four manifest vehicles required')
    sysids = tuple(int(v.get('sysid')) for v in vehicles)
    if sorted(sysids) != [1, 2, 3, 4]:
        raise SimulationAuthorizationError('manifest SYSIDs must be 1-4')
    now = time.time() if now_wall is None else float(now_wall)
    if not math.isfinite(now) or float(lifetime_s) <= 0:
        raise SimulationAuthorizationError('invalid authorization window')
    issued = datetime.fromtimestamp(now, timezone.utc).replace(microsecond=0)
    plan_expiry = _utc(r1_plan.get('expiry_utc'), 'expiry_utc')
    expiry = min(issued.timestamp() + float(lifetime_s), plan_expiry)
    if expiry <= issued.timestamp():
        raise SimulationAuthorizationError('authorization already expired')
    seed = r1_plan.get('seed')
    if seed is not None:
        seed = int(seed)
    return SimulationAuthorization(
        run_id=run_id, fleet_sha256=canonical_sha256(fleet), sysids=sysids,
        issued_utc=issued.isoformat().replace('+00:00', 'Z'),
        expires_utc=datetime.fromtimestamp(expiry, timezone.utc).isoformat().replace('+00:00', 'Z'),
        scope=SCOPE, local_only=True, physical_disabled=True, seed=seed)
