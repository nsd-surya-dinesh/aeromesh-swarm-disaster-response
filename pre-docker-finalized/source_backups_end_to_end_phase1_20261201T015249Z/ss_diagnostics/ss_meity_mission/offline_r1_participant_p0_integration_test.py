#!/usr/bin/env python3
"""TEST ONLY P0 participant command/telemetry wiring tests."""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
import r1_participant_p0_integration as p0
import r1_simulation_authorization as auth
import sim_command_bridge as bridge
import pipeline

RESULTS = []
OUT = ROOT / 'final_evidence/ss_meity_p0_integration_results.json'


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason):
    try:
        fn()
    except p0.P0IntegrationError as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def fleet_fixture():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
            'spawn_enu': [-606.0, -15.0 + 6.0 * i, 0.195],
            'spawn': {'enu': [-606.0, -15.0 + 6.0 * i, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb',
                 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}}]},
        })
    return {'runtime_manifest': True, 'vehicles': vehicles,
            'gcs': {'pose_enu': [-615.0, 0.0]}}


def routes():
    return p0.discover_routes(fleet_fixture())


def authorization_fixture():
    plan = {'run_id': 'SS_P0_TEST', 'scope': 'LOCAL_DEV_SITL_ONLY',
            'expiry_utc': __import__('datetime').datetime.fromtimestamp(
                __import__('time').time() + 3600,
                tz=__import__('datetime').timezone.utc).isoformat().replace('+00:00', 'Z'),
            'local_only': True, 'physical_disabled': True,
            'production_gates_untouched': True,
            'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'}
    return auth.issue(r1_plan=plan, g11_plan={'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'},
                      fleet=fleet_fixture(), lifetime_s=1800)


class FakeVehicle(dict):
    pass


class FakeBridge:
    def __init__(self, sysid, name=None, endpoint=None):
        self.sysid = sysid
        self.vehicle = FakeVehicle({'name': name or f'ardupilot_iris_gimbal_{sysid - 1}',
                                    'endpoint': endpoint or f'127.0.0.1:{14651 + 10 * (sysid - 1)}'})


class FakeMsg:
    def __init__(self, sysid, kind='SYS_STATUS'):
        self.sysid, self.kind = sysid, kind

    def get_srcSystem(self):
        return self.sysid

    def get_type(self):
        return self.kind


@contextmanager
def local_allows():
    saved = p0.profile.allows
    p0.profile.allows = lambda sid, ep: {'sysid': int(sid), 'endpoint': ep,
                                          'scope': 'LOCAL_DEV_SITL_ONLY'}
    try:
        yield
    finally:
        p0.profile.allows = saved


def reset():
    p0.deactivate_p0()
    p0.P0_ENABLED = False
    os.environ.pop(p0.OPTIN_ENV, None)
    bridge.SIM_COMMAND_ENABLED = False
    pipeline.MISSION_COMMANDS_ENABLED = False


def t_default_disabled():
    reset()
    assert p0.P0_ENABLED is False and p0.ACTIVE is None
    assert os.environ.get(p0.OPTIN_ENV) is None
    return {'optin': False}


def t_discover_routes_exact():
    r = routes()
    assert sorted(r) == [1, 2, 3, 4]
    assert r[1]['name'] == 'ardupilot_iris_gimbal_0'
    assert r[1]['telemetry_port'] == 14650 and r[1]['command_port'] == 14651
    assert r[4]['telemetry_port'] == 14680 and r[4]['command_port'] == 14681
    return {'sysids': sorted(r), 'sample': r[1]}


def t_discover_runtime_manifest_shape():
    """r1_runtime_manifest.load_runtime_manifest uses telemetry/command fields."""
    fleet = {'runtime_manifest': True, 'vehicles': []}
    for i in range(4):
        sid = i + 1
        fleet['vehicles'].append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'telemetry': f'udp:127.0.0.1:{14650 + 10 * i}',
            'command': f'127.0.0.1:{14651 + 10 * i}',
            'extra_out': [f'127.0.0.1:{14651 + 10 * i}'],
            'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
            'spawn_enu': [-606.0, -15.0 + 6.0 * i, 0.195]})
    r = p0.discover_routes(fleet)
    assert r[1]['telemetry_port'] == 14650 and r[4]['command_port'] == 14681
    return {'adapter_shape': True, 'sysids': sorted(r)}


def t_reject_non_loopback():
    fleet = fleet_fixture()
    fleet['vehicles'][0]['endpoints']['mavlink'] = 'udp:0.0.0.0:14650'
    return expect_error(lambda: p0.discover_routes(fleet), 'not a loopback endpoint')


def t_reject_wrong_sysid():
    fleet = fleet_fixture()
    fleet['vehicles'][2]['sysid'] = 9
    return expect_error(lambda: p0.discover_routes(fleet), 'SYSID outside 1-4')


def t_reject_duplicate_sysid():
    fleet = fleet_fixture()
    fleet['vehicles'][1]['sysid'] = 1
    return expect_error(lambda: p0.discover_routes(fleet), 'duplicate')


def t_reject_missing_manifest_flag():
    fleet = fleet_fixture()
    fleet['runtime_manifest'] = False
    return expect_error(lambda: p0.discover_routes(fleet), 'validated runtime manifest required')


def t_reject_physical_endpoint_blob():
    fleet = fleet_fixture()
    fleet['vehicles'][3]['endpoints']['extra_out'] = ['udp:0.0.0.0:14681']
    return expect_error(lambda: p0.discover_routes(fleet), 'not a loopback endpoint')


def t_command_identity_valid():
    r = routes()
    with local_allows():
        result = p0.validate_command_identity(FakeBridge(2), r[2])
    assert result['sysid'] == 2 and result['scope'] == 'LOCAL_DEV_SITL_ONLY'
    return result


def t_command_identity_wrong_name():
    r = routes()
    bad = FakeBridge(2, name='other_vehicle')
    return expect_error(lambda: p0.validate_command_identity(bad, r[2]),
                        'identity does not match manifest')


def t_command_identity_wrong_endpoint():
    r = routes()
    bad = FakeBridge(2, endpoint='127.0.0.1:49999')
    return expect_error(lambda: p0.validate_command_identity(bad, r[2]),
                        'endpoint does not match manifest')


def t_command_target_valid():
    r = routes()
    result = p0.validate_command_target(3, (0.0, 0.0, 100.0), r)
    assert result['sysid'] == 3
    return result


def t_command_target_unknown_sysid():
    r = routes()
    return expect_error(lambda: p0.validate_command_target(9, (0.0, 0.0, 10.0), r),
                        'not in manifest')


def t_command_target_outside_geofence():
    r = routes()
    return expect_error(lambda: p0.validate_command_target(1, (9999.0, 0.0, 10.0), r),
                        'outside simulation geofence')


def t_telemetry_source_valid():
    validator = p0.TelemetrySourceValidator(routes())
    assert validator.accept(14650, FakeMsg(1)) is True
    assert validator.accept(14680, FakeMsg(4, 'GPS_RAW_INT')) is True
    return {'accepted': True}


def t_telemetry_source_wrong_sysid():
    validator = p0.TelemetrySourceValidator(routes())
    assert validator.accept(14650, FakeMsg(2)) is False
    return {'accepted': False}


def t_telemetry_source_wrong_type():
    validator = p0.TelemetrySourceValidator(routes())
    assert validator.accept(14650, FakeMsg(1, 'COMMAND_ACK')) is False
    return {'accepted': False}


def t_telemetry_source_wrong_port():
    validator = p0.TelemetrySourceValidator(routes())
    assert validator.accept(49999, FakeMsg(1)) is False
    return {'accepted': False}


def t_telemetry_purge_unknown():
    validator = p0.TelemetrySourceValidator(routes())
    battery = {1: (0.5, 1), 9: (0.4, 1)}
    positions = {2: ((1, 2, 3), 1), 8: ((4, 5, 6), 1)}
    gps = {3: ({}, 1), 7: ({}, 1)}
    validator.purge(battery, positions, gps)
    assert sorted(battery) == [1] and sorted(positions) == [2] and sorted(gps) == [3]
    return {'purged': True}


def t_activation_requires_optin():
    reset()
    return expect_error(lambda: p0.activate_p0({}, {}, fleet_fixture()),
                        'P0 opt-in required')


class FakeTelemetry:
    def __init__(self, *a, **k):
        self.started = False

    def start(self):
        self.started = True

    def stop_all(self):
        self.started = False

    def snapshot(self):
        return {'battery': {}, 'positions': {}, 'gps': {}}


def t_activation_wiring():
    reset()
    os.environ[p0.OPTIN_ENV] = '1'
    p0.P0_ENABLED = True
    saved_participant = p0.participant.activate_participant
    saved_g11 = p0.participant.validate_g11_plan
    saved_bridges = p0.pipeline.sim_command_bridges
    saved_telemetry = p0.ValidatedTelemetry
    try:
        p0.participant.activate_participant = lambda *a, **k: {'scope': 'LOCAL_DEV_SITL_ONLY'}
        p0.participant.validate_g11_plan = lambda plan: object()
        p0.pipeline.sim_command_bridges = lambda fleet, safety, sysids, evidence, authorization=None: [
            FakeBridge(s) for s in sysids]
        p0.ValidatedTelemetry = FakeTelemetry
        with local_allows():
            result = p0.activate_p0({}, {}, fleet_fixture(), now=datetime.now(timezone.utc),
                            authorization=authorization_fixture())
        assert result['runtime_connectivity_proven'] is False
        assert result['commands_sent'] is False
        assert sorted(result['identities']) == [1, 2, 3, 4]
        assert bridge.SIM_COMMAND_ENABLED is False
        assert pipeline.MISSION_COMMANDS_ENABLED is False
        assert p0.participant.PARTICIPANT_SIM_ENABLED is False
        assert p0.ACTIVE is not None
        return {'scope': result['scope'], 'identities': len(result['identities'])}
    finally:
        p0.participant.activate_participant = saved_participant
        p0.participant.validate_g11_plan = saved_g11
        p0.pipeline.sim_command_bridges = saved_bridges
        p0.ValidatedTelemetry = saved_telemetry
        reset()


def t_activation_failure_restores():
    reset()
    os.environ[p0.OPTIN_ENV] = '1'
    p0.P0_ENABLED = True
    saved_participant = p0.participant.activate_participant
    saved_g11 = p0.participant.validate_g11_plan
    saved_bridges = p0.pipeline.sim_command_bridges
    saved_deactivate = p0.participant.deactivate
    try:
        p0.participant.activate_participant = lambda *a, **k: {}
        p0.participant.validate_g11_plan = lambda plan: object()
        p0.participant.deactivate = lambda: None
        p0.pipeline.sim_command_bridges = lambda *a, **k: (_ for _ in ()).throw(
            p0.P0IntegrationError('bridge construction failed'))
        expect_error(lambda: p0.activate_p0({}, {}, fleet_fixture(),
                                               authorization=authorization_fixture()),
                      'bridge construction failed')
        assert bridge.SIM_COMMAND_ENABLED is False
        assert pipeline.MISSION_COMMANDS_ENABLED is False
        assert p0.ACTIVE is None
        return {'restored': True}
    finally:
        p0.participant.activate_participant = saved_participant
        p0.participant.validate_g11_plan = saved_g11
        p0.pipeline.sim_command_bridges = saved_bridges
        p0.participant.deactivate = saved_deactivate
        reset()


def t_no_commands_in_module():
    src = (BASE / 'r1_participant_p0_integration.py').read_text()
    for marker in ('.arm(', '.takeoff(', '.navigate_enu(', '.land(', 'send_long'):
        assert marker not in src, marker
    return {'commands_sent_by_module': False}


def t_official_files_unchanged():
    files = [ROOT/'uavsim/uavsim/supervisor.py', ROOT/'uavsim/uavsim/cli.py',
             ROOT/'uavsim/scenarios/forest_rescue.yaml',
             ROOT/'uavsim/worlds/fragments/roi_forest.yaml',
             ROOT/'uavsim/uavsim/runlog.py',
             ROOT/'final_evidence/ss_meity_r1_authorization_tracking_v6.json']
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    reset()
    routes()
    after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    assert before == after
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'files': len(files), 'unchanged': True, 'physical': 'blocked'}


def t_no_command_flag_writes():
    src = (BASE / 'r1_participant_p0_integration.py').read_text()
    tree = ast.parse(src)

    def dotted(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return '.'.join(reversed(parts))

    forbidden = {'SIM_COMMAND_ENABLED', 'MISSION_COMMANDS_ENABLED'}
    writes = []
    run_live_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        else:
            targets = []
        for target in targets:
            name = dotted(target)
            if name.split('.')[-1] in forbidden:
                writes.append(name)
        if isinstance(node, ast.Call) and dotted(node.func).endswith('run_live'):
            run_live_calls.append(dotted(node.func))
    assert not writes, writes
    assert not run_live_calls, run_live_calls
    return {'flag_writes': writes, 'run_live_calls': run_live_calls}


def t_command_execution_disabled_by_default():
    reset()
    assert bridge.SIM_COMMAND_ENABLED is False
    assert pipeline.MISSION_COMMANDS_ENABLED is False
    assert p0.P0_ENABLED is False and p0.ACTIVE is None
    return {'sim_commands': False, 'mission_commands': False, 'p0': False}


def t_activation_rejects_enabled_command_flags():
    reset()
    os.environ[p0.OPTIN_ENV] = '1'
    bridge.SIM_COMMAND_ENABLED = True
    try:
        return expect_error(lambda: p0.activate_p0({}, {}, fleet_fixture()),
                            'command flags must remain disabled')
    finally:
        reset()


CASES = [
 ('default_disabled', t_default_disabled),
 ('discover_routes_exact', t_discover_routes_exact),
 ('discover_runtime_manifest_shape', t_discover_runtime_manifest_shape),
 ('reject_non_loopback', t_reject_non_loopback),
 ('reject_wrong_sysid', t_reject_wrong_sysid),
 ('reject_duplicate_sysid', t_reject_duplicate_sysid),
 ('reject_missing_manifest_flag', t_reject_missing_manifest_flag),
 ('reject_physical_endpoint_blob', t_reject_physical_endpoint_blob),
 ('command_identity_valid', t_command_identity_valid),
 ('command_identity_wrong_name', t_command_identity_wrong_name),
 ('command_identity_wrong_endpoint', t_command_identity_wrong_endpoint),
 ('command_target_valid', t_command_target_valid),
 ('command_target_unknown_sysid', t_command_target_unknown_sysid),
 ('command_target_outside_geofence', t_command_target_outside_geofence),
 ('telemetry_source_valid', t_telemetry_source_valid),
 ('telemetry_source_wrong_sysid', t_telemetry_source_wrong_sysid),
 ('telemetry_source_wrong_type', t_telemetry_source_wrong_type),
 ('telemetry_source_wrong_port', t_telemetry_source_wrong_port),
 ('telemetry_purge_unknown', t_telemetry_purge_unknown),
 ('activation_requires_optin', t_activation_requires_optin),
 ('activation_wiring', t_activation_wiring),
 ('activation_failure_restores', t_activation_failure_restores),
 ('no_commands_in_module', t_no_commands_in_module),
 ('no_command_flag_writes', t_no_command_flag_writes),
 ('command_execution_disabled_by_default', t_command_execution_disabled_by_default),
 ('activation_rejects_enabled_command_flags', t_activation_rejects_enabled_command_flags),
 ('official_files_unchanged', t_official_files_unchanged),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
