#!/usr/bin/env python3
"""P0 participant-local wiring for command and telemetry adapters.

Default-disabled and opt-in only. Reuses the existing participant profile,
SimulationCommandBridge and pipeline.passive_telemetry; it does not duplicate
them and never sends a command or claims runtime connectivity.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pipeline
import mission_core
import r1_local_sitl_profile as profile
import r1_participant_simulation_profile as participant
import sim_command_bridge as command_bridge
import r1_telemetry_diagnostics as tdiag

ROOT = Path('/home/surya/pushpak_native')
EVIDENCE = ROOT / 'final_evidence'
OPTIN_ENV = 'SS_PARTICIPANT_P0_ENABLED'
LOOPBACK = re.compile(r'^(?:udp:)?127\.0\.0\.1:(\d+)$')
ALLOWED_TELEMETRY = {'SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT', 'ATTITUDE'}
P0_ENABLED = False
ACTIVE: dict | None = None


class P0IntegrationError(RuntimeError):
    pass


def p0_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _loopback_port(value: Any, label: str) -> int:
    match = LOOPBACK.match(str(value))
    if not match:
        raise P0IntegrationError(f'{label} is not a loopback endpoint')
    port = int(match.group(1))
    if not 1024 < port < 65536:
        raise P0IntegrationError(f'{label} port out of range')
    return port


def discover_routes(fleet: dict) -> dict[int, dict]:
    """Discover the four vehicles strictly from a validated runtime manifest."""
    if not fleet.get('runtime_manifest'):
        raise P0IntegrationError('validated runtime manifest required')
    vehicles = fleet.get('vehicles', [])
    if len(vehicles) != 4:
        raise P0IntegrationError('P0 requires exactly four manifest vehicles')
    routes: dict[int, dict] = {}
    for vehicle in vehicles:
        sysid = int(vehicle.get('sysid', -1))
        if sysid not in (1, 2, 3, 4) or sysid in routes:
            raise P0IntegrationError('manifest SYSID outside 1-4 or duplicate')
        name = str(vehicle.get('name') or '')
        if name != f'ardupilot_iris_gimbal_{sysid - 1}':
            raise P0IntegrationError('manifest vehicle name does not match SYSID')
        endpoints = vehicle.get('endpoints') or {}
        telemetry_value = endpoints.get('mavlink') or vehicle.get('telemetry')
        telemetry = _loopback_port(telemetry_value, f'SYSID {sysid} telemetry')
        extra = endpoints.get('extra_out') or vehicle.get('extra_out') or []
        if not extra and vehicle.get('command'):
            extra = [vehicle.get('command')]
        if not extra:
            raise P0IntegrationError(f'SYSID {sysid} extra_out missing')
        command = _loopback_port(extra[0], f'SYSID {sysid} command')
        if not vehicle.get('camera_topic'):
            raise P0IntegrationError(f'SYSID {sysid} camera topic missing')
        spawn = (vehicle.get('spawn_enu') or [])[:3]
        if len(spawn) != 3:
            raise P0IntegrationError(f'SYSID {sysid} spawn missing')
        routes[sysid] = {'sysid': sysid, 'name': name, 'command_port': command,
                         'telemetry_port': telemetry,
                         'command_endpoint': f'127.0.0.1:{command}',
                         'telemetry_endpoint': f'127.0.0.1:{telemetry}',
                         'camera_topic': str(vehicle['camera_topic']),
                         'spawn_enu': tuple(float(v) for v in spawn)}
    blob = str(fleet)
    for bad in ('0.0.0.0', '192.168', '10.0.0', '/dev/tty'):
        if bad in blob:
            raise P0IntegrationError('physical or external endpoint present in manifest')
    return routes


class TelemetrySourceValidator:
    """Accept only manifest-owned SYSIDs on their manifest loopback ports."""

    def __init__(self, routes: dict[int, dict]):
        self.by_port = {r['telemetry_port']: sid for sid, r in routes.items()}
        self.sysids = set(routes)

    def accept(self, port: int, msg: Any) -> bool:
        expected = self.by_port.get(int(port))
        if expected is None:
            return False
        try:
            return (int(msg.get_srcSystem()) == expected
                    and str(msg.get_type()) in ALLOWED_TELEMETRY)
        except Exception:
            return False

    def purge(self, battery: dict, positions: dict, gps: dict,
              attitude: dict | None = None) -> None:
        for store in (battery, positions, gps) + ((attitude,) if attitude is not None else ()):
            for sid in list(store):
                if int(sid) not in self.sysids:
                    del store[sid]


class ValidatedTelemetry:
    """Runs the existing passive_telemetry adapter behind a source gate."""

    REQUIRED_TYPES = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')

    def __init__(self, routes: dict[int, dict], evidence_dir: Path | None = None):
        self.routes = {int(k): dict(v) for k, v in routes.items()}
        self.validator = TelemetrySourceValidator(routes)
        self.battery: dict = {}
        self.positions: dict = {}
        self.gps: dict = {}
        self.attitude: dict = {}
        self.stop = threading.Event()
        self.ports = [r['telemetry_port'] for r in routes.values()]
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self.thread: threading.Thread | None = None
        self.monitor: threading.Thread | None = None
        self.rejected = 0
        self._diagnostics = {'_lock': threading.Lock(), 'binds': {}, 'ports': {},
                             'post_bind_errors': {}}
        self.recorder = (tdiag.TelemetryRecorder(evidence_dir)
                         if evidence_dir else None)
        self._started_monotonic = time.monotonic()
        self.shutdown_status: dict | None = None

    def _monitor_loop(self) -> None:
        while not self.stop.is_set():
            self.validator.purge(self.battery, self.positions, self.gps, self.attitude)
            time.sleep(0.05)

    def start(self) -> None:
        if self.thread is not None:
            raise P0IntegrationError('telemetry already started')
        self.thread = threading.Thread(
            target=pipeline.passive_telemetry,
            args=(self.battery, self.positions, self.gps, self.stop, self.ports,
                  self._diagnostics, self.attitude),
            daemon=True)
        self.monitor = threading.Thread(target=self._monitor_loop, daemon=True)
        if self.recorder is not None:
            self.recorder.start()
        self.thread.start()
        self.monitor.start()

    def stop_all(self) -> dict:
        receiver = pipeline.stop_passive_telemetry(self.stop, self.thread)
        if self.recorder is not None:
            recorder = self.recorder.shutdown()
        else:
            recorder = {'complete': True, 'timed_out': False, 'counters': {}}
        if self.monitor is not None:
            self.monitor.join(timeout=pipeline.MAX_RECEIVER_JOIN_S)
            monitor_joined = not self.monitor.is_alive()
        else:
            monitor_joined = True
        self.thread = None
        self.monitor = None
        self.shutdown_status = {'receiver': receiver, 'recorder': recorder,
                                'monitor_joined': monitor_joined,
                                'complete': bool(receiver['complete']
                                                 and recorder['complete']
                                                 and monitor_joined)}
        return self.shutdown_status

    def _diagnostics_snapshot(self) -> tuple[dict, dict, dict, dict]:
        with self._diagnostics['_lock']:
            binds = {int(k): dict(v)
                     for k, v in self._diagnostics.get('binds', {}).items()}
            ports = {}
            for key, stats in self._diagnostics.get('ports', {}).items():
                ports[int(key)] = {
                    'sysids': sorted(int(x) for x in stats.get('sysids', set())),
                    'types': sorted(str(x) for x in stats.get('types', set())),
                    'type_counts': {str(k): int(v) for k, v in
                                    (stats.get('type_counts') or {}).items()},
                    'last_received_wall_time': stats.get('last_received_wall_time'),
                    'message_count': int(stats.get('message_count', 0)),
                }
            post_bind_errors = {int(k): [dict(e) for e in v]
                                for k, v in
                                self._diagnostics.get('post_bind_errors', {}).items()}
            watchdog = {
                k: (list(v) if isinstance(v, list) else v)
                for k, v in self._diagnostics.get('watchdog', {}).items()}
        return binds, ports, post_bind_errors, watchdog

    def snapshot(self) -> dict:
        self.validator.purge(self.battery, self.positions, self.gps, self.attitude)
        binds, ports, post_bind_errors, watchdog = self._diagnostics_snapshot()
        now = time.time()
        freshness = {}
        for sid in sorted(self.routes):
            entries = {}
            for kind, store in (('battery', self.battery),
                                ('positions', self.positions),
                                ('gps', self.gps),
                                ('attitude', self.attitude)):
                item = store.get(int(sid))
                age_s = None
                raw_age_s = None
                wall_time = None
                if item and len(item) == 2:
                    try:
                        wall_time = float(item[1])
                        raw_age_s = now - wall_time
                        age_s = round(raw_age_s, 3)
                    except (TypeError, ValueError):
                        raw_age_s = None
                        age_s = None
                entries[kind] = {
                    'present': item is not None,
                    'fresh': pipeline.fresh_value(store, int(sid), now=now) is not None,
                    'age_s': age_s,
                    'raw_age_s': raw_age_s,
                    'wall_time': wall_time,
                }
            freshness[int(sid)] = entries
        snap = {
            'battery': dict(self.battery),
            'positions': dict(self.positions),
            'gps': dict(self.gps),
            'attitude': dict(self.attitude),
            'bound_ports': sorted(p for p, b in binds.items() if b.get('bound')),
            'bind_errors': {p: b.get('error') for p, b in binds.items()
                            if not b.get('bound') and b.get('error')},
            'observed_sysids_per_port': {p: v['sysids'] for p, v in ports.items()},
            'observed_types_per_port': {p: v['types'] for p, v in ports.items()},
            'last_received_wall_time_per_port': {
                p: v['last_received_wall_time'] for p, v in ports.items()},
            'message_counts_per_port': {
                p: v['message_count'] for p, v in ports.items()},
            'per_type_counts_per_port': {
                p: v['type_counts'] for p, v in ports.items()},
            'post_bind_errors': post_bind_errors,
            'receiver_watchdog': watchdog,
            'telemetry_freshness': freshness,
            'freshness_max_age_s': mission_core.MAX_TELEMETRY_AGE_S,
            'freshness_min_age_s': mission_core.MIN_TELEMETRY_AGE_S,
            'elapsed_monotonic_s': round(
                time.monotonic() - self._started_monotonic, 3),
        }
        if self.recorder is not None:
            self.recorder.record(tdiag.diagnostics_row(
                snap, phase='snapshot', routes=self.routes))
        return snap

    def record_heartbeat(self, bridge, sysid: int, *, phase: str = 'dispersal') -> dict:
        """Observe and persist armed/GUIDED heartbeat state, nonblocking."""
        hub = getattr(bridge, 'hub', None)
        state = None
        if hub is not None:
            predicate = lambda m: (m.get_type() == 'HEARTBEAT'
                                   and int(m.get_srcSystem()) == int(sysid))
            msg = hub.wait_for(predicate, 0.2)
            if msg is not None:
                state = tdiag.heartbeat_state(msg)
        if self.recorder is not None:
            self.recorder.record(tdiag.diagnostics_row(
                self.snapshot(), phase=phase, routes=self.routes,
                heartbeat=state))
        return state

    def record_nav(self, event: str, sysid: int, *, phase: str = 'dispersal',
                   **details) -> dict:
        """Persist a navigation command start/end event."""
        nav = {'event': event, 'sysid': int(sysid), **details}
        if self.recorder is not None:
            self.recorder.record(tdiag.diagnostics_row(
                self.snapshot(), phase=phase, routes=self.routes, nav=nav))
        return nav

    def wait_for_telemetry(self, timeout_s: float = 60.0) -> dict:
        """Fail closed until all four manifest SYSIDs are freshly observed.

        A successful UDP bind is not sufficient: every required message type
        must arrive on the SYSID's own manifest-derived telemetry port and be
        fresh inside the ratified telemetry age window.
        """
        try:
            timeout = float(timeout_s)
        except (TypeError, ValueError):
            raise P0IntegrationError('telemetry timeout must be numeric')
        if timeout <= 0:
            raise P0IntegrationError('telemetry timeout must be positive')
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.snapshot()
            details = {}
            missing = []
            for sid in sorted(self.routes):
                port = int(self.routes[sid]['telemetry_port'])
                obs_sysids = last['observed_sysids_per_port'].get(port, [])
                obs_types = last['observed_types_per_port'].get(port, [])
                fresh = last['telemetry_freshness'].get(int(sid), {})
                problems = []
                if int(sid) not in obs_sysids:
                    problems.append('SYSID not observed on expected port')
                absent = [mtype for mtype in self.REQUIRED_TYPES
                          if mtype not in obs_types]
                if absent:
                    problems.append('missing message types: ' + ', '.join(absent))
                for kind in ('battery', 'positions', 'gps'):
                    if not fresh.get(kind, {}).get('fresh'):
                        problems.append(kind + ' missing or stale')
                details[str(sid)] = {
                    'expected_port': port,
                    'observed_sysids_on_expected_port': obs_sysids,
                    'observed_types_on_expected_port': obs_types,
                    'freshness': fresh,
                    'problems': problems,
                }
                if problems:
                    missing.append(int(sid))
            if not missing:
                return {
                    'status': 'TELEMETRY_READY',
                    'checked_utc': datetime.now(timezone.utc).isoformat(),
                    'sysids': sorted(self.routes),
                    'ports': {str(sid): int(self.routes[sid]['telemetry_port'])
                              for sid in sorted(self.routes)},
                    'details': details,
                }
            time.sleep(0.5)
        diagnostics = {
            'status': 'TELEMETRY_READINESS_TIMEOUT',
            'timeout_s': timeout,
            'checked_utc': datetime.now(timezone.utc).isoformat(),
            'missing_sysids': missing,
            'bound_ports': last['bound_ports'] if last else [],
            'bind_errors': last['bind_errors'] if last else {},
            'observed_sysids_per_port': last['observed_sysids_per_port'] if last else {},
            'observed_types_per_port': last['observed_types_per_port'] if last else {},
            'last_received_wall_time_per_port': (
                last['last_received_wall_time_per_port'] if last else {}),
            'telemetry_freshness': last['telemetry_freshness'] if last else {},
            'details': details,
        }
        raise P0IntegrationError('telemetry readiness failed: '
                                 + json.dumps(diagnostics, sort_keys=True, default=str))


def validate_command_identity(bridge: Any, route: dict) -> dict:
    """Validate SYSID, identity and target endpoint without sending anything."""
    if int(bridge.sysid) != int(route.get('sysid', -1)):
        raise P0IntegrationError('bridge SYSID not in manifest routes')
    expected = route
    if getattr(bridge.vehicle, 'get', lambda *_: None)('name') != expected['name']:
        raise P0IntegrationError('bridge vehicle identity does not match manifest')
    endpoint = bridge.vehicle.get('endpoint')
    if endpoint != expected['command_endpoint']:
        raise P0IntegrationError('bridge command endpoint does not match manifest')
    allowed = profile.allows(int(bridge.sysid), endpoint)
    if allowed['scope'] != 'LOCAL_DEV_SITL_ONLY':
        raise P0IntegrationError('bridge target is not scoped to local SITL')
    return {'sysid': int(bridge.sysid), 'name': expected['name'],
            'endpoint': endpoint, 'scope': allowed['scope']}


def validate_command_target(sysid: int, target_enu: tuple[float, float, float] | None,
                            routes: dict[int, dict]) -> dict:
    if int(sysid) not in routes:
        raise P0IntegrationError('command target SYSID not in manifest')
    if target_enu is None:
        return {'sysid': int(sysid), 'target': None}
    x, y, z = (float(v) for v in target_enu)
    if not (-620.0 <= x <= 500.0 and -500.0 <= y <= 500.0 and 0.0 <= z <= 100.0):
        raise P0IntegrationError('command target outside simulation geofence')
    return {'sysid': int(sysid), 'target': (x, y, z)}


def activate_p0(r1_plan: dict, g11_plan: dict, fleet: dict, *,
                evidence_dir: Path | str | None = None, now: datetime | None = None,
                authorization=None) -> dict:
    """Wire guarded adapters with an explicit token; never toggle command flags."""
    global ACTIVE, P0_ENABLED
    if not p0_requested() and not P0_ENABLED:
        raise P0IntegrationError('P0 opt-in required')
    if command_bridge.PHYSICAL_SAFETY != {'enabled': False, 'command_enable': False,
                                          'dry_run': True}:
        raise P0IntegrationError('physical command path must remain fail-closed')
    if command_bridge.SIM_COMMAND_ENABLED or pipeline.MISSION_COMMANDS_ENABLED:
        raise P0IntegrationError('command flags must remain disabled during P0 wiring')
    if authorization is None:
        raise P0IntegrationError('simulation authorization token required')
    auth_verdict = authorization.validate(fleet=fleet)
    routes = discover_routes(fleet)
    safety = participant.validate_g11_plan(g11_plan)
    P0_ENABLED = True
    saved_participant_flag = participant.PARTICIPANT_SIM_ENABLED
    telemetry = None
    try:
        participant.PARTICIPANT_SIM_ENABLED = True
        participant.activate_participant(
            r1_plan, g11_plan, fleet, 'LOCAL_WSL2_SITL_GAZEBO',
            {'sitl_endpoints': [r['telemetry_endpoint'] for r in routes.values()]}, now=now)
        sysids = sorted(routes)
        bridges = pipeline.sim_command_bridges(fleet, safety, sysids,
                                               Path(evidence_dir) if evidence_dir else EVIDENCE,
                                               authorization=authorization)
        if len(bridges) != 4:
            raise P0IntegrationError('P0 requires four command bridges')
        identities = {b.sysid: validate_command_identity(b, routes[b.sysid]) for b in bridges}
        telemetry = ValidatedTelemetry(routes, evidence_dir)
        telemetry.start()
        ACTIVE = {'scope': 'PARTICIPANT_P0_WIRING_ONLY', 'routes': routes,
                  'identities': identities, 'bridges': bridges, 'telemetry': telemetry,
                  'runtime_connectivity_proven': False,
                  'commands_sent': False,
                  'manifest_sha256': hashlib.sha256(str(fleet).encode()).hexdigest(),
                  'authorization': auth_verdict}
        return {k: v for k, v in ACTIVE.items() if k not in ('bridges', 'telemetry')}
    except Exception:
        if telemetry is not None:
            telemetry.stop_all()
        participant.PARTICIPANT_SIM_ENABLED = saved_participant_flag
        participant.deactivate()
        profile.ACTIVE = None
        ACTIVE = None
        raise
    finally:
        participant.PARTICIPANT_SIM_ENABLED = saved_participant_flag


def deactivate_p0() -> None:
    global ACTIVE, P0_ENABLED
    if ACTIVE is None:
        P0_ENABLED = False
        return
    telemetry = ACTIVE.get('telemetry')
    if telemetry is not None:
        telemetry.stop_all()
    participant.deactivate()
    P0_ENABLED = False
    ACTIVE = None


if __name__ == '__main__':
    print('P0 module: import and activate_p0() explicitly; no CLI runtime entry point')
