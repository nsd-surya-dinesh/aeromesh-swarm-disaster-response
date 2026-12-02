#!/usr/bin/env python3
"""SS-owned verified-climb safety gate (TEST ONLY, participant local simulation).

Centralises the fail-closed takeoff prefix used by the participant runtime,
pipeline and staged flight harness. Never sends a navigation or movement
command; it only verifies genuine P0 telemetry and passes/fails the gate.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

from mission_core import MAX_TELEMETRY_AGE_S
import sim_command_bridge as command_bridge

REQUIRED_TYPES = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')
TYPE_STORE = {'SYS_STATUS': 'battery',
              'LOCAL_POSITION_NED': 'positions',
              'GPS_RAW_INT': 'gps'}
ALTITUDE_TOLERANCE_M = 1.0
MIN_SEPARATION_M = 20.0
# Measured from the 87-sample run 009 climb history: six armed/GUIDED
# heartbeats in 60 s (~9-10 s cadence). One observation window covers
# a full cadence plus margin; freshness uses the same bound.
HEARTBEAT_OBSERVATION_S = 12.0
HEARTBEAT_MAX_AGE_S = 12.0
HEARTBEAT_POLL_S = 0.5


class ClimbGateError(RuntimeError):
    pass


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append(evidence_dir: Path, row: dict) -> None:
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    row['utc'] = _utc()
    with (evidence_dir / 'climb_history.jsonl').open('a') as f:
        f.write(json.dumps(row, sort_keys=True, default=str) + '\n')


class HeartbeatTracker:
    """Observe armed/GUIDED heartbeats with a bounded, cadence-based window.

    MessageHub stores raw MAVLink messages without wall timestamps, so receipt
    freshness is recorded here when a matching heartbeat is actually observed.
    """

    def __init__(self, sysid: int, *, observation_s: float,
                 max_age_s: float, poll_s: float):
        self.sysid = int(sysid)
        self.observation_s = float(observation_s)
        self.max_age_s = float(max_age_s)
        self.poll_s = float(poll_s)
        self.first_deadline = time.monotonic() + self.observation_s
        self.last = None
        self.last_wall_time = None
        self.first_observed_utc = None

    def observe(self, bridge):
        hub = getattr(bridge, 'hub', None)
        if hub is not None:
            predicate = lambda m: (m.get_type() == 'HEARTBEAT'
                                   and int(m.get_srcSystem()) == self.sysid
                                   and (int(m.base_mode) & command_bridge.ARMED_FLAG) != 0
                                   and int(m.custom_mode) == 4)
            msg = hub.wait_for(predicate, self.poll_s)
            if msg is not None:
                if self.first_observed_utc is None:
                    self.first_observed_utc = _utc()
                self.last = {
                    'base_mode': int(msg.base_mode),
                    'custom_mode': int(msg.custom_mode),
                    'armed': True,
                    'guided': True,
                    'time_boot_s': (round(float(msg.time_boot_ms) / 1000.0, 3)
                                    if getattr(msg, 'time_boot_ms', None) is not None else None),
                    'first_observed_utc': self.first_observed_utc,
                }
                self.last_wall_time = time.time()
        if self.last is None:
            if time.monotonic() > self.first_deadline:
                return None, ('armed/GUIDED heartbeat not observed within %.3f s'
                              % self.observation_s)
            return None, None
        age = time.time() - self.last_wall_time
        if age > self.max_age_s:
            return None, ('stale armed/GUIDED heartbeat (age %.3f s, limit %.3f s)'
                          % (age, self.max_age_s))
        observed = dict(self.last)
        observed['age_s'] = round(age, 3)
        return observed, None


def _heartbeat_fields(bridge, sid: int, tracker):
    if tracker is not None:
        heartbeat, problem = tracker.observe(bridge)
        return {'heartbeat': heartbeat, 'heartbeat_problem': problem}
    return {'heartbeat': _heartbeat_legacy(bridge, sid), 'heartbeat_problem': None}


def _heartbeat_legacy(bridge, sysid: int):
    hub = getattr(bridge, 'hub', None)
    if hub is None:
        return None
    predicate = lambda m: (m.get_type() == 'HEARTBEAT'
                           and int(m.get_srcSystem()) == int(sysid)
                           and (int(m.base_mode) & command_bridge.ARMED_FLAG) != 0
                           and int(m.custom_mode) == 4)
    msg = hub.wait_for(predicate, HEARTBEAT_POLL_S)
    if msg is None:
        return None
    return {'base_mode': int(msg.base_mode), 'custom_mode': int(msg.custom_mode),
            'armed': True, 'guided': True,
            'time_boot_s': (round(float(msg.time_boot_ms) / 1000.0, 3)
                            if getattr(msg, 'time_boot_ms', None) is not None else None)}


def _sample(telemetry, bridge, sysid: int, target_altitude_m: float,
            tracker: HeartbeatTracker | None = None) -> dict:
    sid = int(sysid)
    snap = telemetry.snapshot()
    port = int(telemetry.routes[sid]['telemetry_port'])
    freshness = snap['telemetry_freshness'].get(sid, {})
    position_item = snap['positions'].get(sid)
    battery_item = snap['battery'].get(sid)
    altitude_m = None
    if position_item and len(position_item) == 2 and position_item[0] \
            and len(position_item[0]) >= 3:
        try:
            altitude_m = -float(position_item[0][2])
        except (TypeError, ValueError):
            altitude_m = None
    battery_ratio = None
    battery_age_s = None
    if battery_item and len(battery_item) == 2:
        try:
            battery_ratio = float(battery_item[0])
            battery_age_s = round(time.time() - float(battery_item[1]), 3)
        except (TypeError, ValueError):
            pass
    message_ages = {}
    message_fresh = {}
    for msg_type in REQUIRED_TYPES:
        store = TYPE_STORE[msg_type]
        entry = freshness.get(store, {})
        age = entry.get('age_s')
        message_ages[msg_type] = age
        message_fresh[msg_type] = bool(entry.get('fresh')) and (
            age is not None and 0 <= float(age) <= MAX_TELEMETRY_AGE_S)
    return {
        'sysid': sid,
        'telemetry_port': port,
        'target_altitude_m': float(target_altitude_m),
        'measured_altitude_m': altitude_m,
        'battery_ratio': battery_ratio,
        'battery_age_s': battery_age_s,
        'message_ages_s': message_ages,
        'message_freshness': message_fresh,
        'bound_ports': snap.get('bound_ports', []),
        'bind_errors': snap.get('bind_errors', {}),
        'observed_sysids_on_expected_port': snap.get(
            'observed_sysids_per_port', {}).get(port, []),
        'observed_types_on_expected_port': snap.get(
            'observed_types_per_port', {}).get(port, []),
        'last_received_wall_time': snap.get(
            'last_received_wall_time_per_port', {}).get(port),
        **_heartbeat_fields(bridge, sid, tracker),
    }


def _problems(sample: dict) -> list[str]:
    sid = sample['sysid']
    port = sample['telemetry_port']
    problems = []
    if port not in sample['bound_ports']:
        problems.append('expected telemetry port %d not bound' % port)
    if port in sample['bind_errors']:
        problems.append('bind error on port %d: %s' % (port, sample['bind_errors'][port]))
    if sid not in sample['observed_sysids_on_expected_port']:
        problems.append('SYSID %d not observed on port %d' % (sid, port))
    for msg_type in REQUIRED_TYPES:
        if msg_type not in sample['observed_types_on_expected_port']:
            problems.append('missing message type ' + msg_type)
        if not sample['message_freshness'].get(msg_type):
            problems.append('%s stale (age %s s, limit %s s)'
                            % (msg_type, sample['message_ages_s'].get(msg_type),
                               MAX_TELEMETRY_AGE_S))
    altitude = sample['measured_altitude_m']
    if altitude is None:
        problems.append('no LOCAL_POSITION_NED altitude')
    elif altitude < sample['target_altitude_m'] - ALTITUDE_TOLERANCE_M:
        problems.append('altitude %.3f m below threshold %.3f m'
                        % (altitude, sample['target_altitude_m'] - ALTITUDE_TOLERANCE_M))
    if sample['battery_ratio'] is None:
        problems.append('no battery telemetry')
    if sample.get('heartbeat_problem'):
        problems.append(sample['heartbeat_problem'])
    elif sample['heartbeat'] is None:
        problems.append('missing fresh armed/GUIDED heartbeat')
    return problems


def wait_for_verified_climb(telemetry, bridge, sysid: int,
                            target_altitude_m: float, *,
                            evidence_dir: Path,
                            timeout_s: float = 60.0,
                            poll_s: float = 0.5,
                            heartbeat_observation_s: float = HEARTBEAT_OBSERVATION_S,
                            heartbeat_max_age_s: float = HEARTBEAT_MAX_AGE_S,
                            heartbeat_poll_s: float = HEARTBEAT_POLL_S) -> dict:
    """Fail closed until genuine telemetry proves the commanded climb.

    Uses the P0 ValidatedTelemetry object only; never reads ground truth,
    Gazebo truth/pose or sends any command.
    """
    try:
        timeout = float(timeout_s)
    except (TypeError, ValueError):
        raise ClimbGateError('climb gate timeout must be numeric')
    if timeout <= 0:
        raise ClimbGateError('climb gate timeout must be positive')
    deadline = time.monotonic() + timeout
    tracker = HeartbeatTracker(
        sysid, observation_s=heartbeat_observation_s,
        max_age_s=heartbeat_max_age_s, poll_s=heartbeat_poll_s)
    last_sample = None
    last_problems = []
    while time.monotonic() < deadline:
        sample = _sample(telemetry, bridge, sysid, target_altitude_m, tracker)
        last_sample = sample
        last_problems = _problems(sample)
        decision = 'PASS' if not last_problems else 'WAIT'
        _append(evidence_dir, {'event': 'CLIMB_GATE_SAMPLE',
                               'stage': 'WAIT_FOR_VERIFIED_CLIMB',
                               'sysid': sample['sysid'],
                               'telemetry_port': sample['telemetry_port'],
                               'altitude_m': sample['measured_altitude_m'],
                               'battery_ratio': sample['battery_ratio'],
                               'message_freshness': sample['message_freshness'],
                               'message_ages_s': sample['message_ages_s'],
                               'heartbeat': sample['heartbeat'],
                               'heartbeat_problem': sample.get('heartbeat_problem'),
                               'decision': decision,
                               'failure_reason': '; '.join(last_problems) or None})
        if decision == 'PASS':
            # Explicit second verification before the gate releases the sequence.
            confirm = _sample(telemetry, bridge, sysid, target_altitude_m, tracker)
            confirm_problems = _problems(confirm)
            confirmed = not confirm_problems
            _append(evidence_dir, {'event': 'CLIMB_GATE_VERIFY',
                                   'stage': 'VERIFY',
                                   'sysid': sysid,
                                   'telemetry_port': confirm['telemetry_port'],
                                   'altitude_m': confirm['measured_altitude_m'],
                                   'message_freshness': confirm['message_freshness'],
                                   'heartbeat': confirm['heartbeat'],
                                   'heartbeat_problem': confirm.get('heartbeat_problem'),
                                   'decision': 'PASS' if confirmed else 'FAIL',
                                   'failure_reason': '; '.join(confirm_problems) or None})
            if confirmed:
                return {'status': 'PASS', 'sysid': int(sysid),
                        'telemetry_port': confirm['telemetry_port'],
                        'altitude_m': confirm['measured_altitude_m'],
                        'sample': confirm,
                        'timeout_s': timeout}
            last_sample, last_problems = confirm, confirm_problems
        time.sleep(float(poll_s))
    reason = ('climb gate timed out after %.3f s; last failures: %s'
              % (timeout, '; '.join(last_problems) if last_problems else 'no telemetry'))
    _append(evidence_dir, {'event': 'CLIMB_GATE_TIMEOUT',
                           'stage': 'WAIT_FOR_VERIFIED_CLIMB',
                           'sysid': int(sysid),
                           'decision': 'FAIL',
                           'failure_reason': reason,
                           'last_sample': last_sample})
    raise ClimbGateError(reason)


def verify_airborne_separation(telemetry, sysids, *,
                               min_m: float = MIN_SEPARATION_M) -> dict:
    """Require strict 3-D Euclidean separation; no vertical-layer exemption."""
    snap = telemetry.snapshot()
    ids = sorted(int(i) for i in sysids)
    positions = {}
    for sid in ids:
        item = snap['positions'].get(sid)
        if not item or not item[0] or len(item[0]) < 3:
            raise ClimbGateError('no position for SYSID %d; separation cannot be proven' % sid)
        try:
            positions[sid] = tuple(float(v) for v in item[0][:3])
        except (TypeError, ValueError):
            raise ClimbGateError('invalid position for SYSID %d' % sid)
    pairs = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            distance = math.dist(positions[a], positions[b])
            pairs.append({'uavs': [a, b], 'distance_m': round(distance, 3)})
            if distance < float(min_m):
                raise ClimbGateError(
                    '3-D separation %.3f m below %.1f m for UAVs %d and %d'
                    % (distance, float(min_m), a, b))
    return {'status': 'PASS', 'minimum_separation_m':
            min((p['distance_m'] for p in pairs), default=float('inf')),
            'pairs': pairs, 'measurement': '3-D Euclidean',
            'vertical_layer_exemption': False}


def verified_takeoff(bridge, telemetry, sysid: int, target_altitude_m: float,
                     evidence_dir: Path, *, timeout_s: float = 60.0) -> dict:
    """CONNECT → GUIDED → ARM → TAKEOFF → VERIFIED CLIMB → VERIFY → GIMBAL.

    Deliberately does NOT send NAVIGATE_ENU or any movement command.
    """
    commands = []
    bridge.connect(); commands.append('CONNECT')
    bridge.set_guided(); commands.append('GUIDED')
    bridge.arm(); commands.append('ARM')
    bridge.takeoff(float(target_altitude_m)); commands.append('TAKEOFF')
    commands.append('WAIT_FOR_VERIFIED_CLIMB')
    verdict = wait_for_verified_climb(
        telemetry, bridge, sysid, target_altitude_m,
        evidence_dir=evidence_dir, timeout_s=timeout_s)
    if verdict.get('status') != 'PASS':
        raise ClimbGateError('verified climb did not pass')
    commands.append('VERIFY')
    bridge.set_gimbal_nadir(); commands.append('GIMBAL')
    _append(evidence_dir, {'event': 'COMMAND_SEQUENCE',
                           'stage': 'VERIFY',
                           'sysid': int(sysid),
                           'commands': commands,
                           'decision': 'PASS',
                           'failure_reason': None})
    return {'commands': commands, 'verdict': verdict}
