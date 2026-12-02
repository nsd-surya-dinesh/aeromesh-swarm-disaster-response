#!/usr/bin/env python3
"""SS-owned four-UAV flight coordination (offline-safe, default-disabled).

No command is sent by this module. The existing simulation command bridge remains
the only command path and stays fail-closed for physical MAVLink. Deterministic
state transitions and strict 3-D separation are enforced before any caller may
issue a command; ACK alone is never proof of climb.
"""
from __future__ import annotations

import itertools
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from mission_core import MAX_TELEMETRY_AGE_S, MIN_TELEMETRY_AGE_S, ned_to_enu
from r1_meity_config import (MAX_ALTITUDE_M, MAX_SPEED_MS, MIN_ALTITUDE_M,
                             MIN_SEPARATION_M, UAV_COUNT)

OPTIN_ENV = 'SS_FOUR_UAV_COORDINATION'
ENABLED = False
REQUIRED_TYPES = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')
STATES = ('NEW', 'CLIMBING', 'AIRBORNE', 'NAVIGATING', 'RECOVERING', 'LANDED', 'ABORTED')


class CoordinationError(RuntimeError):
    pass


def coordination_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(*values: Any) -> None:
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise CoordinationError('non-numeric coordinate or limit') from exc
        if not math.isfinite(number):
            raise CoordinationError('NaN or infinity rejected')


def validate_manifest_fleet(fleet: Any) -> dict:
    """Exactly four unique, manifest-derived identities; no hardcoded assumptions."""
    if not isinstance(fleet, dict) or fleet.get('runtime_manifest') is not True:
        raise CoordinationError('canonical runtime manifest required')
    vehicles = fleet.get('vehicles')
    if not isinstance(vehicles, list) or len(vehicles) != UAV_COUNT:
        raise CoordinationError('four manifest vehicles required')
    sysids, names, telemetries, commands, pads = [], set(), set(), set(), set()
    for vehicle in vehicles:
        if not isinstance(vehicle, dict):
            raise CoordinationError('invalid manifest vehicle')
        sid = int(vehicle.get('sysid', -1))
        name = str(vehicle.get('name') or '')
        telemetry = str(vehicle.get('telemetry') or '')
        command = str(vehicle.get('command') or '')
        spawn = vehicle.get('spawn_enu')
        if sid <= 0 or not name or not telemetry or not command:
            raise CoordinationError('incomplete manifest identity')
        if sid in sysids or name in names or telemetry in telemetries or command in commands:
            raise CoordinationError('duplicate manifest identity, SYSID or endpoint')
        if not isinstance(spawn, (list, tuple)) or len(spawn) < 2:
            raise CoordinationError('spawn pad missing')
        _finite(*spawn[:2])
        pad = (round(float(spawn[0]), 3), round(float(spawn[1]), 3))
        if pad in pads:
            raise CoordinationError('duplicate spawn pad assignment')
        pad_key = ' '.join((telemetry, command)).lower()
        for forbidden in ('0.0.0.0', '192.168', '10.0.0', '/dev/tty'):
            if forbidden in pad_key:
                raise CoordinationError('physical or external endpoint in manifest')
        sysids.append(sid)
        names.add(name); telemetries.add(telemetry); commands.add(command); pads.add(pad)
    if len(sysids) != len(set(sysids)):
        raise CoordinationError('duplicate SYSID')
    return {'vehicles': len(vehicles), 'sysids': sorted(sysids),
            'unique_names': len(names), 'unique_telemetry': len(telemetries),
            'unique_commands': len(commands), 'unique_spawn_pads': len(pads)}


def strict_separation(positions_xyz: dict[int, tuple[float, float, float]], *,
                      min_m: float = MIN_SEPARATION_M) -> dict:
    """3-D Euclidean separation; no vertical-layer exemption."""
    _finite(min_m)
    if float(min_m) <= 0:
        raise CoordinationError('separation threshold invalid')
    ids = sorted(int(k) for k in positions_xyz)
    pairs = []
    for a, b in itertools.combinations(ids, 2):
        left, right = positions_xyz[a], positions_xyz[b]
        if len(left) < 3 or len(right) < 3:
            raise CoordinationError('3-D position missing')
        _finite(*left[:3], *right[:3])
        distance = math.dist(tuple(float(v) for v in left[:3]),
                             tuple(float(v) for v in right[:3]))
        pairs.append({'uavs': [a, b], 'distance_m': round(distance, 3)})
        if distance < float(min_m):
            raise CoordinationError(
                '3-D separation %.3f m below %.1f m for UAVs %d and %d'
                % (distance, float(min_m), a, b))
    return {'status': 'PASS', 'pairs': pairs,
            'minimum_m': min((p['distance_m'] for p in pairs), default=float('inf')),
            'vertical_layer_exemption': False}


def validate_waypoint(target_enu: tuple[float, float], altitude_m: float,
                      speed_ms: float, *,
                      max_speed: float = MAX_SPEED_MS,
                      max_altitude: float = MAX_ALTITUDE_M,
                      min_altitude: float = MIN_ALTITUDE_M) -> dict:
    _finite(*target_enu, altitude_m, speed_ms, max_speed, max_altitude, min_altitude)
    if not float(min_altitude) <= float(altitude_m) <= float(max_altitude):
        raise CoordinationError('altitude outside approved envelope')
    if not 0 < float(speed_ms) <= float(max_speed):
        raise CoordinationError('speed above 10 m/s')
    return {'target_enu': (float(target_enu[0]), float(target_enu[1])),
            'altitude_m': float(altitude_m), 'speed_ms': float(speed_ms),
            'max_speed_ms': float(max_speed), 'max_altitude_m': float(max_altitude)}


def ned_to_enu_checked(ned: Any) -> tuple[float, float, float]:
    if not isinstance(ned, (list, tuple)) or len(ned) < 3:
        raise CoordinationError('NED position missing')
    _finite(*ned[:3])
    enu = ned_to_enu(ned[:3])
    _finite(*enu)
    return (float(enu[0]), float(enu[1]), float(enu[2]))


def accepted_sequence(last_seen: int | None, sequence: int) -> bool:
    """Delayed/duplicate/out-of-order messages never regress state."""
    try:
        current = int(sequence)
    except (TypeError, ValueError) as exc:
        raise CoordinationError('invalid telemetry sequence') from exc
    if current < 0:
        raise CoordinationError('negative telemetry sequence')
    if last_seen is None:
        return True
    return current > int(last_seen)


@dataclass
class FlightState:
    sysid: int
    state: str = 'NEW'
    last_sequence: int | None = None
    error: str | None = None
    recovery_target_enu: tuple[float, float, float] | None = None


class FleetCoordinator:
    """Deterministic, per-UAV takeoff/navigation/abort/recovery state machine."""

    def __init__(self, fleet: dict, *, max_age_s: float = MAX_TELEMETRY_AGE_S):
        self.identity = validate_manifest_fleet(fleet)
        self.max_age_s = float(max_age_s)
        self.states = {sid: FlightState(sid) for sid in self.identity['sysids']}
        self.spawns = {int(v['sysid']): tuple(float(c) for c in v['spawn_enu'][:3])
                       for v in fleet['vehicles']}
        self.abort_reason: str | None = None
        self.navigating: set[int] = set()
        self.audit: list[dict] = []

    def _log(self, event: str, sysid: int | None, detail: dict) -> dict:
        row = {'utc': datetime.now(timezone.utc).isoformat(), 'event': event,
               'sysid': sysid, 'abort_reason': self.abort_reason,
               'commands_issued': False, 'detail': detail}
        self.audit.append(row)
        return row

    def _fresh(self, age_s: Any) -> None:
        _finite(age_s)
        age = float(age_s)
        if age < MIN_TELEMETRY_AGE_S or age > self.max_age_s:
            raise CoordinationError('stale or future telemetry rejected')

    def _require_evidence(self, evidence: Any) -> dict:
        if not isinstance(evidence, dict):
            raise CoordinationError('telemetry evidence missing')
        for key in ('position_ned', 'heartbeat', 'battery_ratio', 'telemetry_age_s',
                    'message_types'):
            if key not in evidence:
                raise CoordinationError('missing required telemetry evidence: ' + key)
        types = set(evidence['message_types'])
        absent = [kind for kind in REQUIRED_TYPES if kind not in types]
        if absent:
            raise CoordinationError('required message types absent: ' + ', '.join(absent))
        self._fresh(evidence['telemetry_age_s'])
        _finite(evidence['battery_ratio'])
        if not 0 <= float(evidence['battery_ratio']) <= 1:
            raise CoordinationError('battery ratio invalid')
        heartbeat = evidence['heartbeat']
        if not isinstance(heartbeat, dict) or not heartbeat.get('armed') \
                or not heartbeat.get('guided'):
            raise CoordinationError('armed/GUIDED heartbeat required')
        self._fresh(heartbeat.get('age_s'))
        return evidence

    def authorize_takeoff(self, sysid: int, evidence: dict, *,
                          airborne_positions: dict[int, tuple[float, float, float]] | None = None
                          ) -> dict:
        """Only after fresh telemetry, heartbeat and verified climb (ACK is insufficient)."""
        sid = int(sysid)
        state = self.states.get(sid)
        if state is None:
            raise CoordinationError('SYSID not in canonical manifest')
        if self.abort_reason:
            raise CoordinationError('fleet aborted: ' + self.abort_reason)
        if state.state != 'NEW':
            raise CoordinationError('takeoff already authorized or UAV not NEW')
        proof = self._require_evidence(evidence)
        if not proof.get('verified_climb'):
            raise CoordinationError('ACK without verified climb is not proof of takeoff')
        position = ned_to_enu_checked(proof['position_ned'])
        altitude = position[2]
        if altitude <= 0 or altitude > MAX_ALTITUDE_M:
            raise CoordinationError('verified altitude outside envelope')
        others = dict(airborne_positions or {})
        others.pop(sid, None)
        if others:
            strict_separation({sid: position, **others})
        state.state = 'AIRBORNE'
        return self._log('TAKEOFF_AUTHORIZED', sid,
                         {'position_enu': position, 'airborne': sorted(others),
                          'ack_alone': False, 'verified_climb': True})

    def authorize_navigation(self, sysid: int, target_enu: tuple[float, float],
                             altitude_m: float, speed_ms: float, *,
                             own_position_ned: Any, others: dict[int, tuple[float, float, float]],
                             telemetry_age_s: float, battery_ratio: float) -> dict:
        sid = int(sysid)
        state = self.states.get(sid)
        if state is None or state.state not in ('AIRBORNE', 'NAVIGATING'):
            raise CoordinationError('UAV not airborne for navigation')
        if self.abort_reason:
            raise CoordinationError('fleet aborted: ' + self.abort_reason)
        if self.navigating and any(other != sid for other in self.navigating):
            raise CoordinationError('conflicting simultaneous navigation command')
        waypoint = validate_waypoint(target_enu, altitude_m, speed_ms)
        self._fresh(telemetry_age_s)
        _finite(battery_ratio)
        own = ned_to_enu_checked(own_position_ned)
        peers = {int(k): v for k, v in others.items() if int(k) != sid}
        peers[sid] = (waypoint['target_enu'][0], waypoint['target_enu'][1],
                      waypoint['altitude_m'])
        strict_separation(peers)
        state.state = 'NAVIGATING'
        self.navigating.add(sid)
        return self._log('NAVIGATION_AUTHORIZED', sid,
                         {'waypoint': waypoint, 'independent_per_uav': True})

    def complete_navigation(self, sysid: int) -> dict:
        sid = int(sysid)
        if sid not in self.navigating:
            raise CoordinationError('no active navigation for SYSID')
        self.navigating.discard(sid)
        self.states[sid].state = 'AIRBORNE'
        return self._log('NAVIGATION_COMPLETE', sid, {})

    def check_continuous(self, positions: dict[int, Any], *,
                         speeds: dict[int, float] | None = None,
                         telemetry_ages: dict[int, float] | None = None) -> dict:
        """Continuous 3-D separation, altitude, speed and freshness enforcement."""
        active = [sid for sid, state in self.states.items()
                  if state.state in ('AIRBORNE', 'NAVIGATING', 'RECOVERING')]
        xyz = {}
        for sid in active:
            if sid not in positions:
                return self.abort('telemetry loss during flight', sid)
            try:
                xyz[sid] = ned_to_enu_checked(positions[sid])
            except CoordinationError as exc:
                return self.abort(str(exc), sid)
            if xyz[sid][2] > MAX_ALTITUDE_M:
                return self.abort('altitude above 100 m', sid)
            if speeds is not None and sid in speeds:
                try:
                    _finite(speeds[sid])
                except CoordinationError as exc:
                    return self.abort(str(exc), sid)
                if float(speeds[sid]) > MAX_SPEED_MS:
                    return self.abort('speed above 10 m/s', sid)
            if telemetry_ages is not None and sid in telemetry_ages:
                try:
                    self._fresh(telemetry_ages[sid])
                except CoordinationError as exc:
                    return self.abort(str(exc), sid)
        try:
            result = strict_separation(xyz)
        except CoordinationError as exc:
            return self.abort(str(exc))
        return self._log('CONTINUOUS_SAFETY_PASS', None, result)

    def abort(self, reason: str, sysid: int | None = None) -> dict:
        self.abort_reason = reason
        self.navigating.clear()
        for state in self.states.values():
            if state.state not in ('LANDED', 'NEW'):
                state.state = 'ABORTED'
                state.error = reason
        return self._log('SAFE_ABORT', sysid,
                         {'reason': reason, 'rtl_used': False, 'commands_issued': False})

    def recovery_target(self, sysid: int) -> dict:
        """Explicit manifest spawn-pad destination; RTL is never assumed."""
        sid = int(sysid)
        if sid not in self.spawns:
            raise CoordinationError('SYSID not in canonical manifest')
        spawn = self.spawns[sid]
        _finite(*spawn[:2])
        self.states[sid].state = 'RECOVERING'
        self.states[sid].recovery_target_enu = spawn
        return self._log('RECOVERY_TARGET', sid,
                         {'target_enu': spawn, 'rtl_used': False,
                          'source': 'canonical manifest spawn_enu'})

    def confirm_landing(self, sysid: int, evidence: Any) -> dict:
        sid = int(sysid)
        if not isinstance(evidence, dict) or evidence.get('source') != 'INDEPENDENT':
            return self._log('LANDING_NOT_VERIFIED', sid,
                             {'reason': 'NO_INDEPENDENT_LANDING_EVIDENCE'})
        if evidence.get('rtl_used'):
            return self.abort('RTL prohibited; landing evidence invalid', sid)
        self._fresh(evidence.get('age_s'))
        if not evidence.get('at_pad'):
            return self._log('LANDING_NOT_VERIFIED', sid, {'reason': 'NOT_AT_PAD'})
        self.states[sid].state = 'LANDED'
        return self._log('LANDING_VERIFIED', sid, {'rtl': False})
