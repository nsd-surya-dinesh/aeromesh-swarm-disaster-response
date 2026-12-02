#!/usr/bin/env python3
"""TEST ONLY simulation-only MAVLink command path. No runtime, no network."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import sim_command_bridge as bridge
import r1_simulation_authorization as auth
import r1_runtime_manifest as runtime_manifest
import r1_sitl_orchestration as sitl
import r1_runtime_safety as rs
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_sim_flight_control')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_sim_flight_control_results.json')
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=Exception):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


class FakeMsg:
    def __init__(self, kind, sysid=1, **attrs):
        self.kind = kind
        self.sysid = sysid
        self.__dict__.update(attrs)

    def get_type(self):
        return self.kind

    def get_srcSystem(self):
        return self.sysid


class FakeMav:
    def __init__(self):
        self.long = []
        self.position = []
        self.ack = 0

    def command_long_send(self, sysid, compid, cmd, confirmation, *args):
        self.long.append({'sysid': sysid, 'compid': compid, 'cmd': cmd, 'args': args})

    def set_position_target_local_ned_send(self, *args):
        self.position.append(args)


class FakeConn:
    def __init__(self, *, sysid=1, ack=0, heartbeat_sysid=None, disconnect=False,
                 no_heartbeat=False, mode=None):
        self.target_system = sysid
        self.mav = FakeMav()
        self.mav.ack = ack
        self.mode = mode
        self.closed = False
        self.heartbeat_sysid = heartbeat_sysid or sysid
        hb = FakeMsg('HEARTBEAT', self.heartbeat_sysid, base_mode=128, custom_mode=4)
        hb2 = FakeMsg('HEARTBEAT', self.heartbeat_sysid, base_mode=128, custom_mode=4)
        self.queue = [] if no_heartbeat else [hb, hb2]
        self.disconnect = disconnect

    def recv_msg(self):
        if self.disconnect:
            raise ConnectionError('disconnected')
        return self.queue.pop(0) if self.queue else None

    def wait_heartbeat(self, timeout=5):
        return self

    def set_mode(self, mode):
        self.mode = mode

    def close(self):
        self.closed = True


def fixture_manifest(**changes):
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'type': 'ardupilot_iris_gimbal',
            'spawn': {'enu': [-606.0, -15.0 + i * 6.0, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}},
                {'kind': 'gps', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gps'}},
                {'kind': 'gimbal.3axis', 'id': 'gimbal_cam'}]},
        })
    data = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0, 0.0, 0.0, 0.0]}, 'vehicles': vehicles}
    data.update(changes)
    path = ROOT / ('manifest_fc_%d.json' % len(list(ROOT.glob('manifest_fc_*.json'))))
    path.write_text(json.dumps(data), encoding='utf-8')
    return runtime_manifest.load_runtime_manifest(path)


def safety():
    return rs.RuntimeSafetyConfig(
        separation_m=20.0, tree_clearance_m=5.0, vertical_layer_m=5.0,
        telemetry_age_s=5.0, link_loss_timeout_s=10.0,
        abort_owner='SS_SIM_OPERATOR', estop_owner='SS_SIM_OPERATOR',
        landing_distance_m=2.0)




def authorization_fixture(fleet=None):
    plan = {'run_id': 'SS_AUTH_TEST', 'scope': 'LOCAL_DEV_SITL_ONLY',
            'expiry_utc': __import__('datetime').datetime.fromtimestamp(
                __import__('time').time() + 3600,
                tz=__import__('datetime').timezone.utc).isoformat().replace('+00:00', 'Z'),
            'local_only': True, 'physical_disabled': True,
            'production_gates_untouched': True,
            'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'}
    return auth.issue(r1_plan=plan, g11_plan={'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'},
                      fleet=fleet or fixture_manifest(), lifetime_s=1800)


def make_bridge(conn, *, sysid=1, enabled=True, simulate=True, fleet=None, config=None):
    fleet_doc = fleet or fixture_manifest()
    created = []

    def factory(endpoint):
        created.append(endpoint)
        return conn

    b = bridge.SimulationCommandBridge(fleet_doc, sysid=sysid,
                                       safety_config=config or safety(),
                                       simulate=simulate,
                                       authorization=authorization_fixture(fleet_doc),
                                       transport_factory=factory,
                                       evidence_dir=ROOT / 'evidence')
    b.factory_endpoints = created
    b.restore = lambda: None
    return b


def with_acks(conn, cmds):
    for cmd in cmds:
        conn.queue.append(FakeMsg('COMMAND_ACK', conn.target_system, command=cmd, result=0))
    return conn


def t_default_disabled():
    return expect_error(lambda: bridge.SimulationCommandBridge(
        fixture_manifest(), sysid=1, safety_config=safety(), simulate=True,
        ), 'simulation authorization token required', bridge.SimulationCommandError)


def t_module_default_disabled():
    assert bridge.SIM_COMMAND_ENABLED is False
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'enabled': False, 'physical_safety': 'fail_closed'}


def t_simulate_required():
    fleet_doc = fixture_manifest()
    return expect_error(lambda: bridge.SimulationCommandBridge(
        fleet_doc, sysid=1, safety_config=safety(), simulate=False,
        authorization=authorization_fixture(fleet_doc)), 'simulate flag required',
        bridge.SimulationCommandError)


def t_runtime_manifest_required():
    return expect_error(lambda: bridge.SimulationCommandBridge(
        {'runtime_manifest': False, 'vehicles': []}, sysid=1,
        safety_config=safety(), simulate=True, authorization=authorization_fixture()),
        'validated runtime manifest required', auth.SimulationAuthorizationError)


def t_wrong_sysid_rejected():
    fleet_doc = fixture_manifest()
    return expect_error(lambda: bridge.SimulationCommandBridge(
        fleet_doc, sysid=5, safety_config=safety(), simulate=True,
        authorization=authorization_fixture(fleet_doc)), 'SYSID not authorized',
        bridge.SimulationCommandError)


def t_four_sysids_endpoints():
    fleet = fixture_manifest()
    endpoints = []
    for sid in range(1, 5):
        v = bridge.manifest_vehicle(fleet, sid)
        endpoints.append(v['endpoint'])
    assert endpoints == [f'127.0.0.1:{14651 + 10 * i}' for i in range(4)]
    return {'endpoints': endpoints}


def t_wrong_endpoint_rejected():
    data = {'gcs': {'pose_enu': [-615.0, 0.0]}, 'vehicles': []}
    for i in range(4):
        extra = 'udp:0.0.0.0:14651' if i == 0 else f'127.0.0.1:{14651 + 10 * i}'
        data['vehicles'].append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': i + 1,
            'spawn': {'enu': [-606.0, -15.0 + i * 6.0, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [extra]},
            'capabilities': {'sensors': [{'kind': 'camera.rgb',
                                          'ros': {'topic': f'/bad_{i}/image_raw'}}]},
        })
    p = ROOT / 'bad_endpoint.json'
    p.write_text(json.dumps(data), encoding='utf-8')
    return expect_error(lambda: runtime_manifest.load_runtime_manifest(p),
                        'valid localhost endpoint', runtime_manifest.RuntimeManifestError)


def t_heartbeat_and_endpoint():
    conn = FakeConn(sysid=1)
    b = make_bridge(conn)
    try:
        result = b.connect()
        assert b.factory_endpoints == ['127.0.0.1:14651']
        assert result['heartbeat_sysid'] == 1
        return {'endpoint': b.factory_endpoints[0], 'heartbeat': 1}
    finally:
        b.restore()


def t_heartbeat_wrong_sysid_rejected():
    conn = FakeConn(sysid=1, heartbeat_sysid=2)
    b = make_bridge(conn)
    try:
        return expect_error(lambda: b.connect(),
                            'heartbeat timeout or wrong SYSID', bridge.SimulationCommandError)
    finally:
        b.restore()


def t_heartbeat_timeout_rejected():
    conn = FakeConn(sysid=1, no_heartbeat=True)
    b = make_bridge(conn)
    try:
        return expect_error(lambda: b.connect(),
                            'heartbeat timeout or wrong SYSID', bridge.SimulationCommandError)
    finally:
        b.restore()


def t_disconnect_rejected():
    conn = FakeConn(sysid=1, disconnect=True)
    b = make_bridge(conn)
    try:
        return expect_error(lambda: b.connect(),
                            'heartbeat timeout or wrong SYSID', bridge.SimulationCommandError)
    finally:
        b.restore()


def t_guided_command():
    conn = FakeConn(sysid=1)
    b = make_bridge(conn)
    try:
        b.connect()
        result = b.set_guided()
        assert conn.mode == 'GUIDED' and result['mode'] == 'GUIDED'
        return {'guided': True}
    finally:
        b.restore()


def t_arm_command():
    cmd = bridge.mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM
    conn = with_acks(FakeConn(sysid=2), [cmd])
    b = make_bridge(conn, sysid=2)
    try:
        b.connect()
        result = b.arm()
        assert conn.mav.long[0]['sysid'] == 2 and result['armed'] is True
        return {'sysid': 2, 'armed': True}
    finally:
        b.restore()


def t_takeoff_command():
    cmd = bridge.mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
    conn = with_acks(FakeConn(sysid=3), [cmd])
    b = make_bridge(conn, sysid=3)
    try:
        b.connect()
        result = b.takeoff(15.0)
        assert conn.mav.long[0]['sysid'] == 3 and result['result'] == 0
        return {'altitude_m': 15.0, 'sysid': 3}
    finally:
        b.restore()


def t_altitude_limit_rejected():
    b = make_bridge(FakeConn())
    try:
        return expect_error(lambda: b.takeoff(101.0),
                            'altitude outside approved envelope', bridge.SimulationCommandError)
    finally:
        b.restore()


def t_gimbal_nadir_command():
    cmd = bridge.mavutil.mavlink.MAV_CMD_DO_MOUNT_CONTROL
    conn = with_acks(FakeConn(sysid=4), [cmd])
    b = make_bridge(conn, sysid=4)
    try:
        b.connect()
        result = b.set_gimbal_nadir()
        assert result['event'] == 'GIMBAL_NADIR_SIM' and conn.mav.long[0]['sysid'] == 4
        return {'sysid': 4, 'nadir': -90.0}
    finally:
        b.restore()


def t_waypoint_navigation():
    conn = FakeConn(sysid=1)
    b = make_bridge(conn)
    try:
        b.connect()
        result = b.navigate_enu(100.0, 50.0, 15.0)
        assert conn.mav.position and result['target_enu'] == (100.0, 50.0, 15.0)
        args = conn.mav.position[0]
        assert args[5] == float(50.0) and args[6] == float(100.0) and args[7] == -15.0
        return {'target_enu': result['target_enu'], 'ned': [args[5], args[6], args[7]]}
    finally:
        b.restore()


def t_velocity_control():
    conn = FakeConn(sysid=1)
    b = make_bridge(conn)
    try:
        b.connect()
        result = b.set_velocity_enu(3.0, 4.0)
        assert result['velocity_enu'] == (3.0, 4.0, 0.0) and conn.mav.position
        return {'speed': 5.0, 'limit_ok': True}
    finally:
        b.restore()


def t_speed_limit_rejected():
    b = make_bridge(FakeConn())
    try:
        a = expect_error(lambda: b.navigate_enu(10.0, 10.0, 15.0, speed_ms=11.0),
                         'speed limit 10 m/s', bridge.SimulationCommandError)
        c = expect_error(lambda: b.set_velocity_enu(11.0, 0.0),
                         'velocity exceeds 10 m/s', bridge.SimulationCommandError)
        return {'navigate': a, 'velocity': c}
    finally:
        b.restore()


def t_separation_and_geofence_rejected():
    b = make_bridge(FakeConn())
    try:
        a = expect_error(lambda: b.navigate_enu(0.0, 0.0, 15.0,
                                                others={2: (10.0, 0.0)}),
                         'minimum separation violated', bridge.SimulationCommandError)
        c = expect_error(lambda: b.navigate_enu(600.0, 0.0, 15.0),
                         'geofence or altitude limit violated', bridge.SimulationCommandError)
        return {'separation': a, 'geofence': c}
    finally:
        b.restore()


def t_battery_and_telemetry_rejected():
    b = make_bridge(FakeConn())
    try:
        a = expect_error(lambda: b.navigate_enu(10.0, 10.0, 15.0, battery_ratio=0.19),
                         'battery reserve violated', bridge.SimulationCommandError)
        c = expect_error(lambda: b.navigate_enu(10.0, 10.0, 15.0, telemetry_age_s=9.0),
                         'stale or invalid telemetry', bridge.SimulationCommandError)
        return {'battery': a, 'telemetry': c}
    finally:
        b.restore()


def t_return_to_spawn_not_rtl():
    conn = FakeConn(sysid=1)
    b = make_bridge(conn)
    try:
        b.connect()
        result = b.return_to_simulation_home(15.0)
        assert result['rtl_command'] is False and result['target_enu'][:2] == (-606.0, -15.0)
        assert all('return_to_launch' not in str(x).lower() for x in conn.mav.long)
        return {'target_enu': result['target_enu'], 'rtl': False}
    finally:
        b.restore()


def t_land_requires_spawn():
    cmd = bridge.mavutil.mavlink.MAV_CMD_NAV_LAND
    conn = with_acks(FakeConn(sysid=1), [cmd])
    b = make_bridge(conn)
    try:
        b.connect()
        early = expect_error(lambda: b.land(), 'not at manifest spawn pad',
                             bridge.SimulationCommandError)
        b.update_position_enu(-606.0, -15.0, 0.195)
        result = b.land()
        assert result['event'] == 'LAND_SIM' and conn.mav.long[0]['sysid'] == 1
        return {'early_refused': early, 'landed_at_spawn': True}
    finally:
        b.restore()


def t_pipeline_uses_existing_bridge():
    text = (BASE / 'pipeline.py').read_text()
    assert 'import sim_command_bridge as sim_command' in text
    assert 'sim_command_bridges(' in text and 'command_long_send' not in text
    assert 'MISSION_COMMANDS_ENABLED = False' in text
    return {'single_command_path': True, 'default_disabled': True}


def t_no_second_control_path():
    text = (BASE / 'r1_sitl_orchestration.py').read_text()
    assert 'Popen' not in text and 'command_long_send' not in text
    return {'orchestration_commands': False}


def t_safety_fences():
    core = (BASE / 'mission_core.py').read_text()
    pipe = (BASE / 'pipeline.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    assert all(x not in pipe for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    return {'complete_task_disabled': True, 'guarded_completion': False}


CASES = [
 ('default_disabled', t_default_disabled),
 ('module_default_disabled', t_module_default_disabled),
 ('simulate_required', t_simulate_required),
 ('runtime_manifest_required', t_runtime_manifest_required),
 ('wrong_sysid_rejected', t_wrong_sysid_rejected),
 ('four_sysids_endpoints', t_four_sysids_endpoints),
 ('wrong_endpoint_rejected', t_wrong_endpoint_rejected),
 ('heartbeat_and_endpoint', t_heartbeat_and_endpoint),
 ('heartbeat_wrong_sysid_rejected', t_heartbeat_wrong_sysid_rejected),
 ('heartbeat_timeout_rejected', t_heartbeat_timeout_rejected),
 ('disconnect_rejected', t_disconnect_rejected),
 ('guided_command', t_guided_command),
 ('arm_command', t_arm_command),
 ('takeoff_command', t_takeoff_command),
 ('altitude_limit_rejected', t_altitude_limit_rejected),
 ('gimbal_nadir_command', t_gimbal_nadir_command),
 ('waypoint_navigation', t_waypoint_navigation),
 ('velocity_control', t_velocity_control),
 ('speed_limit_rejected', t_speed_limit_rejected),
 ('separation_and_geofence_rejected', t_separation_and_geofence_rejected),
 ('battery_and_telemetry_rejected', t_battery_and_telemetry_rejected),
 ('return_to_spawn_not_rtl', t_return_to_spawn_not_rtl),
 ('land_requires_spawn', t_land_requires_spawn),
 ('pipeline_uses_existing_bridge', t_pipeline_uses_existing_bridge),
 ('no_second_control_path', t_no_second_control_path),
 ('safety_fences', t_safety_fences),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'fake transport only; no MAVLink, no runtime',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
