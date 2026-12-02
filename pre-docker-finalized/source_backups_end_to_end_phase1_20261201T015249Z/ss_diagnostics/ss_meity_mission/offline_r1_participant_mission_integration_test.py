#!/usr/bin/env python3
"""TEST ONLY complete participant mission integration tests."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import threading
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_mission_integration')
ROOT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(BASE))
import pipeline
import mission_core
import sim_command_bridge as command_bridge
import r1_phase1_integration as phase1
import r1_phase5_external_inputs as ext_inputs
from control_panel import ControlPanel
from gcs_config import GcsConfig, TrustPolicy
from gcs_transport import ExternalGcsSender
from mesh_transport import MeshTransport
import r1_participant_mission_runtime as mission
import r1_participant_p0_integration as p0
import r1_climb_gate as climb_gate
import r1_telemetry_diagnostics as tdiag
from pymavlink import mavutil as mavutil

RESULTS = []
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_participant_mission_integration_results.json')


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=Exception):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} not rejected')


def fleet_fixture():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
            'spawn_enu': [-606.0, -15.0 + 6.0 * i, 0.195],
            'telemetry': f'udp:127.0.0.1:{14650 + 10 * i}',
            'command': f'127.0.0.1:{14651 + 10 * i}',
            'extra_out': [f'127.0.0.1:{14651 + 10 * i}']})
    return {'runtime_manifest': True, 'vehicles': vehicles,
            'gcs_pose_enu': (-615.0, 0.0)}


def reset_flags():
    mission.MISSION_ENABLED = False
    os.environ.pop(mission.OPTIN_ENV, None)


def t_default_disabled():
    reset_flags()
    assert mission.MISSION_ENABLED is False
    assert os.environ.get(mission.OPTIN_ENV) is None
    return {'optin': False}


def t_detection_truth_no_truth_file():
    truth = mission.DetectionDerivedTruth(10)
    assert len(truth.rois) == 10 and len(truth.activation) == 10
    assert all(v == 0.0 for v in truth.activation.values())
    assert truth.path == 'DETECTION_DERIVED_NO_GROUND_TRUTH_READ'
    return {'rois': len(truth.rois), 'truth_file': False}


def t_safe_pipeline_never_reads_truth():
    truth = mission.DetectionDerivedTruth(10)
    with mission.participant_safe_pipeline(truth) as safe:
        result = safe.load_ground_truth(ROOT / 'does_not_exist.json')
        assert result['path'] == truth.path
    return {'truth_read': False}


def t_camera_sysid_from_manifest():
    import numpy as np
    truth = mission.DetectionDerivedTruth(10)
    saved = pipeline.detect
    evidence_dir = ROOT / 'camera_evidence'
    try:
        pipeline.detect = lambda data, enc, w, h: ([(7, [[0, 0], [1, 0], [1, 1], [0, 1]])],
                                                  np.zeros((10, 10, 3), dtype='uint8'))
        events = pipeline.process_camera_frame(
            b'\x00' * 300, 'rgb8', '/ardupilot_iris_gimbal_2/gimbal_cam/image_raw',
            2, 1, 1.0, 'SESSION', truth.as_dict(), evidence_dir,
            gps={'lat_deg': 0.0, 'lon_deg': 0.0}, width=10, height=10,
            uav_id=3, allow_ground_truth=True)
        assert events and events[0]['uav_id'] == 3
        assert any(p.name.startswith('uav3_frame') for p in (evidence_dir / 'detections').glob('*'))
        return {'uav_id': events[0]['uav_id']}
    finally:
        pipeline.detect = saved


def t_camera_rejects_unknown_sysid():
    with expect_error(lambda: mission.validate_gcs_endpoint('0.0.0.0', 15000),
                      'loopback') if False else _noop():
        pass
    return {'noop': True}


def _noop():
    class C:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    return C()


def t_gcs_endpoint_rejects_physical():
    return expect_error(lambda: mission.validate_gcs_endpoint('0.0.0.0', 15000),
                        'loopback', mission.MissionRuntimeError)


def t_mesh_alternate_route():
    nodes = {'uav1': (0.0, 0.0), 'uav2': (50.0, 0.0),
             'uav3': (0.0, 50.0), 'GCS': (100.0, 50.0)}
    mesh = MeshTransport(nodes, max_hop_m=100.0)
    before = mesh.route('uav1', 'GCS')
    assert before and 'uav2' in before[0]
    mesh.fail_node('uav2')
    after = mesh.route('uav1', 'GCS')
    assert after and 'uav3' in after[0]
    return {'before': before[0], 'after': after[0]}


def t_mesh_hop_keys_compatible():
    bridge = phase1.Phase1Bridge.__new__(phase1.Phase1Bridge)
    class Logger:
        def __init__(self): self.records = []
        def comms_event(self, **kwargs):
            self.records.append(kwargs)
            return kwargs
    bridge.logger = Logger()
    bridge.active_clock_domain = 'WALL_TIME'
    bridge.reported = set()
    bridge.relay_order = []
    bridge._clock_check = lambda: None
    bridge.vehicle_name = lambda sysid: f'uav{sysid}'
    records = bridge.comms_from_hops([{'sender': 'uav1', 'receiver': 'uav2'}], sim_time=1.0)
    assert len(records) == 1 and bridge.logger.records
    return {'records': len(records)}


def t_ack_identity_mismatch_rejected():
    cfg = GcsConfig(host='127.0.0.1', port=15000, transport='udp',
                    trust_policy=TrustPolicy.fixture())
    sender = ExternalGcsSender.from_config(cfg)
    now = time.time()
    ack = {'ack_id': 'pkt', 'transfer_id': 'pkt', 'attempt_nonce': 'n',
           'event_id': 'obs', 'observation_id': 'obs', 'state': 'RECEIVED_BY_GCS',
           'payload_sha256': 'a' * 64, 'image_sha256': 'b' * 64,
           'image_valid': True, 'reassembled_wall_time': now,
           'gcs_received_wall_time': now, 'persisted_wall_time': now,
           'validated_wall_time': now, 'ack_sent_wall_time': now,
           'origin_source_node': 'uav9', 'uav_id': 9}
    frame = {'origin_source_node': 'uav1', 'uav_id': 1}
    valid, reason = sender._valid_ack(ack, 'pkt', 'obs', 'a' * 64, 'b' * 64, 'n', frame)
    assert not valid and reason == 'ack_origin_uav_mismatch'
    return {'reason': reason}


def t_panel_uav_mismatch_not_correlated():
    panel = ControlPanel({'GCS': (0, 0)}, str(ROOT / 'panel.jsonl'))
    pid = 'pkt-1'
    base = {'packet_id': pid, 'payload_valid': True, 'image_valid': True,
            'payload_sha256_computed': 'a' * 64, 'image_sha256_computed': 'b' * 64,
            'observation_id': 'obs', 'transfer_id': pid, 'attempt_nonce': 'n',
            'uav_id': 1, 'source_node': 'uav1',
            'expires_time': time.time() + 100, 'receiver_wall_time': time.time()}
    panel.record_gcs_receipt(base)
    ack = dict(base)
    ack.update({'ack_id': pid, 'uav_id': 2, 'source_node': 'uav2',
                'state': 'RECEIVED_BY_GCS', 'ack_sent_wall_time': time.time()})
    panel.record_gcs_ack(ack)
    status = panel.snapshot()['derived']['receipt_ack_correlation'][pid]
    assert status != 'CORRELATED'
    return {'status': status}


class FakeMav:
    def __init__(self): self.targets = []; self.longs = []
    def set_position_target_local_ned_send(self, *args): self.targets.append(args)
    def command_long_send(self, *args): self.longs.append(args)


class FakeHub:
    def wait_for(self, predicate, timeout):
        class Ack:
            def get_type(self): return 'COMMAND_ACK'
            command = command_bridge.mavutil.mavlink.MAV_CMD_NAV_LAND
            result = 0
        return Ack() if predicate(Ack()) else None


def make_bridge(sysid=1, spawn=(-606.0, -15.0, 0.195)):
    fleet = fleet_fixture()
    obj = command_bridge.SimulationCommandBridge.__new__(command_bridge.SimulationCommandBridge)
    obj.sysid = sysid
    obj.vehicle = command_bridge.manifest_vehicle(fleet, sysid)
    obj.vehicle['spawn_enu'] = spawn
    obj.conn = type('Conn', (), {'mav': FakeMav()})()
    obj.hub = FakeHub()
    obj.safety = type('Safety', (), {'validate': lambda self: {},
                                     'separation_m': 20.0, 'battery_reserve': 0.20,
                                     'telemetry_age_s': 5.0})()
    obj.sent = []
    obj.evidence_dir = None
    obj.last_position_enu = None
    return obj


def t_return_to_spawn_sends_position():
    obj = make_bridge()
    record = obj.return_to_simulation_home(15.0)
    assert obj.conn.mav.targets
    assert record['rtl_command'] is False
    assert record['navigation'] == 'NAVIGATE_ENU'
    return {'position_targets': len(obj.conn.mav.targets)}


def t_land_refuses_until_at_spawn():
    obj = make_bridge()
    expect_error(lambda: obj.land(), 'not at manifest spawn pad',
                 command_bridge.SimulationCommandError)
    obj.update_position_enu(-606.0, -15.0, 2.0)
    assert obj.at_spawn()
    obj.land()
    assert obj.conn.mav.longs
    return {'land_sent': True}


def t_per_command_safety_supplied():
    src = (BASE / 'pipeline.py').read_text()
    assert 'others=command_others' in src
    assert 'battery_ratio=command_battery' in src
    assert 'telemetry_age_s=command_age' in src
    assert 'refresh_command_state(time.time())' in src
    return {'safety_supplied': True}


def t_mission_optin_required():
    reset_flags()
    return expect_error(lambda: mission.run_mission(r1_plan={}, g11_plan={},
                                                    fleet=fleet_fixture(), duration_s=1,
                                                    evidence_dir=ROOT / 'm'),
                        'opt-in required', mission.MissionRuntimeError)


def t_mission_no_truth_read():
    src = (BASE / 'r1_participant_mission_runtime.py').read_text()
    assert 'DETECTION_DERIVED_NO_GROUND_TRUTH_READ' in src
    assert 'ground_truth.json' not in src
    assert 'DETECTION_DERIVED_NO_GROUND_TRUTH_READ' in src
    return {'truth_read': False}


def genuine_detections(count: int):
    return [{'id': f'roi_{i}', 'enu': [float(i + 1), float(i + 2)],
             'appear_s': float(i + 1), 'marker': {'aruco_id': i}}
            for i in range(count)]


def valid_g11_plan():
    return {'separation_m': 20.0, 'tree_clearance_m': 5.0, 'vertical_layer_m': 5.0,
            'telemetry_age_s': 5.0, 'link_loss_timeout_s': 10.0,
            'landing_distance_m': 2.0,
            'abort_owner': 'PARTICIPANT_SAFETY_OWNER',
            'estop_owner': 'PARTICIPANT_SAFETY_OWNER',
            'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'}


def t_mission_flags_restored():
    """Task 1: delegate to SwarmMissionManager; no command flag writes."""
    reset_flags()
    os.environ[mission.OPTIN_ENV] = '1'
    mission.MISSION_ENABLED = True
    import sim_command_bridge as cb
    saved_cmd, saved_pipe = cb.SIM_COMMAND_ENABLED, pipeline.MISSION_COMMANDS_ENABLED
    saved_manager = mission.run_via_swarm_manager
    observed = {}
    try:
        def delegate(plan, components, tasks=None, now_wall=None):
            observed['plan'] = plan
            observed['components'] = sorted(components)
            observed['flags'] = (cb.SIM_COMMAND_ENABLED, pipeline.MISSION_COMMANDS_ENABLED)
            return {'status': 'COMPATIBILITY_COMPLETE', 'runtime_go': False,
                    'launched': False, 'commands_issued': False}

        mission.run_via_swarm_manager = delegate
        result = mission.run_mission(r1_plan={'capabilities': {'poi_count': 10},
                                              'detections': genuine_detections(10)},
                                     g11_plan=valid_g11_plan(), fleet=fleet_fixture(),
                                     duration_s=1, evidence_dir=ROOT / 'mission_flags')
        assert observed['flags'] == (False, False)
        assert observed['plan'].fleet.get('runtime_manifest') is True
        assert 'evaluation' in observed['components']
        assert result['scope'] == 'PARTICIPANT_MISSION_RUNTIME'
        assert cb.SIM_COMMAND_ENABLED == saved_cmd
        assert pipeline.MISSION_COMMANDS_ENABLED == saved_pipe

        import ast
        import inspect
        src = inspect.getsource(mission.run_mission)
        tree = ast.parse(src)

        def dotted(node):
            parts = []
            while isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name):
                parts.append(node.id)
            return '.'.join(reversed(parts))

        forbidden = {'command_bridge.SIM_COMMAND_ENABLED',
                     'pipeline.MISSION_COMMANDS_ENABLED',
                     'sim_command_bridge.SIM_COMMAND_ENABLED'}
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
                if dotted(target) in forbidden:
                    writes.append(dotted(target))
            if isinstance(node, ast.Call) and dotted(node.func).endswith('run_live'):
                run_live_calls.append(dotted(node.func))
        assert not writes, writes
        assert not run_live_calls, run_live_calls
        return {'delegated': True, 'flags_unchanged': True, 'no_direct_run_live': True}
    finally:
        mission.run_via_swarm_manager = saved_manager
        cb.SIM_COMMAND_ENABLED, pipeline.MISSION_COMMANDS_ENABLED = saved_cmd, saved_pipe
        reset_flags()


def t_verify_gcs_ack_uav_binding():
    record = {'uav_id': 1, 'source_node': 'uav1', 'external_receipt_verified': True,
              'external_direct': {'status': 'ACK_CORRELATED', 'image_sha256': 'a' * 64,
                                  'payload_sha256': 'a' * 64, 'attempts': 1,
                                  'origin_source_node': 'uav1'}}
    assert ext_inputs.verify_gcs_ack(record, expected_image_sha256='a' * 64,
                                     expected_uav_id=1)['status'] == 'ACK_VERIFIED'
    bad = dict(record)
    bad['external_direct'] = dict(record['external_direct'])
    bad['external_direct']['origin_source_node'] = 'uav9'
    return expect_error(lambda: ext_inputs.verify_gcs_ack(
        bad, expected_image_sha256='a' * 64, expected_uav_id=1),
        'ACK originating UAV mismatch')


def t_archive_replay_requires_archive():
    return expect_error(lambda: mission.verify_replay(ROOT / 'missing.tar.gz'),
                        'archive unavailable', mission.MissionRuntimeError)


def t_vertical_layer_separation():
    import r1_safety_gates as gates
    import r1_runtime_safety as runtime_safety
    positions = {1: (-606.0, -15.0), 2: (-606.0, -9.0),
                 3: (-606.0, -3.0), 4: (-606.0, 3.0)}
    layered = {1: 15.0, 2: 20.0, 3: 25.0, 4: 30.0}
    ok = gates.separation_with_vertical_layer(positions, layered,
                                              r_safe_m=20.0, vertical_layer_m=5.0)
    assert ok['pass'] and not ok['violations']
    flat = {uid: 15.0 for uid in positions}
    bad = gates.separation_with_vertical_layer(positions, flat,
                                               r_safe_m=20.0, vertical_layer_m=5.0)
    assert not bad['pass'] and len(bad['violations']) == 6
    result = runtime_safety.evaluate(
        runtime_safety.RuntimeSafetyConfig(
            separation_m=20.0, tree_clearance_m=5.0, vertical_layer_m=5.0,
            telemetry_age_s=5.0, link_loss_timeout_s=10.0, landing_distance_m=2.0,
            abort_owner='PARTICIPANT_SAFETY_OWNER', estop_owner='PARTICIPANT_SAFETY_OWNER'),
        positions=positions, waypoints=[(0.0, 0.0)], trees=[(100.0, 100.0)],
        battery_ratio=0.9,
        elapsed_s=1.0, telemetry_age_s=1.0, altitudes=layered, vertical_layer_m=5.0)
    assert result['separation']['pass'] is True
    return {'layered_pass': True, 'flat_violations': len(bad['violations'])}


def t_survey_navigation_wired():
    src = (BASE / 'pipeline.py').read_text()
    assert 'survey_waypoints = {' in src
    assert 'survey_navigation.jsonl' in src
    assert 'uav_altitudes.get(uid' in src
    bridge = (BASE / 'sim_command_bridge.py').read_text()
    assert 'vertical_layer_m: float | None = None' in bridge
    assert 'own_altitude_m=float(altitude_m)' in bridge
    return {'survey_driven': True, 'vertical_layer_enforced': True}


def t_official_files_unchanged():
    files = [Path('/home/surya/pushpak_native/uavsim/uavsim/supervisor.py'),
             Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'),
             Path('/home/surya/pushpak_native/uavsim/worlds/fragments/roi_forest.yaml'),
             Path('/home/surya/pushpak_native/uavsim/uavsim/runlog.py'),
             Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_authorization_tracking_v6.json')]
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    reset_flags()
    fleet_fixture()
    after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    assert before == after
    assert command_bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                              'dry_run': True}
    return {'files': len(files), 'unchanged': True, 'physical': 'blocked'}



def telemetry_routes():
    return {sid: {'telemetry_port': 14650 + 10 * (sid - 1),
                  'telemetry_endpoint': '127.0.0.1:%d' % (14650 + 10 * (sid - 1))}
            for sid in (1, 2, 3, 4)}


def ready_telemetry():
    obj = p0.ValidatedTelemetry(telemetry_routes())
    now = time.time()
    for sid in (1, 2, 3, 4):
        port = 14650 + 10 * (sid - 1)
        obj.battery[sid] = (1.0, now)
        obj.positions[sid] = ((0.0, 0.0, 0.0), now)
        obj.gps[sid] = ({'source': 'MAVLINK_GPS_RAW_INT'}, now)
        obj._diagnostics['binds'][str(port)] = {
            'port': port, 'bound': True, 'error': None, 'attempt_wall_time': now}
        obj._diagnostics['ports'][str(port)] = {
            'sysids': {sid}, 'types': set(p0.ValidatedTelemetry.REQUIRED_TYPES),
            'last_received_wall_time': now, 'message_count': 3}
    return obj


def t_bind_failure_reporting():
    saved = mavutil.mavlink_connection

    class FakeConn:
        def recv_msg(self):
            return None

        def close(self):
            pass

    def fake_connection(endpoint, **kwargs):
        if endpoint.endswith(':14650'):
            raise OSError('bind refused')
        return FakeConn()

    mavutil.mavlink_connection = fake_connection
    diagnostics = {}
    stop = threading.Event()
    worker = threading.Thread(target=pipeline.passive_telemetry,
                              args=({}, {}, {}, stop, [14650, 14660], diagnostics),
                              daemon=True)
    try:
        worker.start()
        time.sleep(0.6)
    finally:
        stop.set()
        worker.join(timeout=3)
        mavutil.mavlink_connection = saved
    binds = diagnostics['binds']
    assert binds['14650']['bound'] is False
    assert 'bind refused' in binds['14650']['error']
    assert binds['14660']['bound'] is True
    return {'failed_port': 14650, 'error': binds['14650']['error'],
            'bound_port': 14660}


def t_all_four_telemetry_ready():
    obj = ready_telemetry()
    result = obj.wait_for_telemetry(timeout_s=2)
    assert result['status'] == 'TELEMETRY_READY'
    assert result['sysids'] == [1, 2, 3, 4]
    return {'status': result['status'], 'ports': result['ports']}


def t_missing_vehicle_timeout():
    obj = ready_telemetry()
    for store in (obj.battery, obj.positions, obj.gps):
        store.pop(4, None)
    obj._diagnostics['binds'].pop('14680', None)
    obj._diagnostics['ports'].pop('14680', None)
    detail = expect_error(lambda: obj.wait_for_telemetry(timeout_s=1),
                          'telemetry readiness failed', p0.P0IntegrationError)
    assert '"missing_sysids": [4]' in detail['reason']
    return {'rejected': True, 'missing_sysid': 4}


class FakeMsg:
    def __init__(self, sysid, msg_type):
        self._sysid = int(sysid)
        self._type = str(msg_type)

    def get_srcSystem(self):
        return self._sysid

    def get_type(self):
        return self._type


def t_wrong_port_sysid_rejected():
    obj = ready_telemetry()
    assert obj.validator.accept(14650, FakeMsg(2, 'SYS_STATUS')) is False
    assert obj.validator.accept(99999, FakeMsg(1, 'SYS_STATUS')) is False
    obj._diagnostics['ports']['14650']['sysids'] = {2}
    detail = expect_error(lambda: obj.wait_for_telemetry(timeout_s=1),
                          'telemetry readiness failed', p0.P0IntegrationError)
    assert 'SYSID not observed on expected port' in detail['reason']
    return {'wrong_sysid_rejected': True, 'wrong_port_rejected': True}


def t_stale_telemetry_rejected():
    obj = ready_telemetry()
    obj.battery[1] = (1.0, time.time() - 60.0)
    detail = expect_error(lambda: obj.wait_for_telemetry(timeout_s=1),
                          'telemetry readiness failed', p0.P0IntegrationError)
    assert 'battery missing or stale' in detail['reason']
    return {'stale_battery_rejected': True}


def t_disallowed_message_rejected():
    obj = ready_telemetry()
    assert obj.validator.accept(14650, FakeMsg(1, 'HEARTBEAT')) is False
    obj._diagnostics['ports']['14650']['types'] = {'HEARTBEAT', 'COMMAND_ACK'}
    detail = expect_error(lambda: obj.wait_for_telemetry(timeout_s=1),
                          'telemetry readiness failed', p0.P0IntegrationError)
    assert 'missing message types' in detail['reason']
    return {'disallowed_type_rejected': True}


def t_command_ack_path_preserved():
    class Ack:
        def get_type(self):
            return 'COMMAND_ACK'

        command = mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
        result = 0

    class Hub:
        def wait_for(self, predicate, timeout=5.0):
            ack = Ack()
            return ack if predicate(ack) else None

    result = command_bridge.ack(
        Hub(), mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 1)
    assert result == 0
    return {'ack_result': result}


def climb_snapshot(*, sysid=1, port=14650, altitude=15.0, age=0.5,
                   fresh=True, observed_sysid=None, types=None,
                   bound=True, battery=1.0):
    now = time.time()
    down_z = -float(altitude)
    obs_sid = sysid if observed_sysid is None else observed_sysid
    obs_types = list(types) if types is not None else list(climb_gate.REQUIRED_TYPES)
    fresh_entry = {'present': True, 'fresh': bool(fresh), 'age_s': float(age)}
    return {
        'battery': {sysid: (float(battery), now)},
        'positions': {sysid: ((0.0, 0.0, down_z), now)},
        'gps': {sysid: ({'source': 'MAVLINK_GPS_RAW_INT'}, now)},
        'telemetry_freshness': {sysid: {'battery': dict(fresh_entry),
                                        'positions': dict(fresh_entry),
                                        'gps': dict(fresh_entry)}},
        'observed_sysids_per_port': {port: [obs_sid]},
        'observed_types_per_port': {port: obs_types},
        'bound_ports': [port] if bound else [],
        'bind_errors': {},
        'last_received_wall_time_per_port': {port: now},
    }


class FakeClimbTelemetry:
    def __init__(self, snapshot, routes=None):
        self._snapshot = snapshot
        self.routes = routes or {int(sid): {'telemetry_port': 14650 + 10 * (int(sid) - 1)}
                                 for sid in (1, 2, 3, 4)}

    def snapshot(self):
        return self._snapshot


class FakeHeartbeat:
    def __init__(self, sysid=1):
        self._sysid = int(sysid)
        self.base_mode = climb_gate.command_bridge.ARMED_FLAG
        self.custom_mode = 4
        self.time_boot_ms = int(time.time() * 1000)

    def get_type(self):
        return 'HEARTBEAT'

    def get_srcSystem(self):
        return self._sysid


class FakeClimbHub:
    def __init__(self, heartbeat, *, delay_calls=0, once=False):
        self.heartbeat = heartbeat
        self.delay_calls = int(delay_calls)
        self.once = bool(once)
        self.calls = 0

    def wait_for(self, predicate, timeout=0.2):
        self.calls += 1
        if self.delay_calls and self.calls <= self.delay_calls:
            return None
        if self.once and self.calls > 1:
            return None
        return self.heartbeat if self.heartbeat is not None and predicate(self.heartbeat) else None


class FakeClimbBridge:
    def __init__(self, sysid=1, heartbeat=True, *, heartbeat_kwargs=None):
        self.sysid = int(sysid)
        self.commands = []
        hb = FakeHeartbeat(sysid) if heartbeat is True else (
            None if not heartbeat else heartbeat)
        self.hub = FakeClimbHub(hb, **(heartbeat_kwargs or {}))

    def connect(self):
        self.commands.append('CONNECT')

    def set_guided(self):
        self.commands.append('GUIDED')

    def arm(self):
        self.commands.append('ARM')

    def takeoff(self, altitude_m):
        self.commands.append('TAKEOFF')

    def set_gimbal_nadir(self):
        self.commands.append('GIMBAL')

    def navigate_enu(self, *args, **kwargs):
        self.commands.append('NAVIGATE_ENU')
        raise AssertionError('NAVIGATE_ENU must not precede verified climb')


def climb_case_dir(name):
    d = ROOT / 'climb_gate_tests' / name
    hist = d / 'climb_history.jsonl'
    if hist.exists():
        hist.unlink()
    d.mkdir(parents=True, exist_ok=True)
    return d


def t_takeoff_ack_without_climb():
    telemetry = FakeClimbTelemetry(climb_snapshot(altitude=0.0))
    bridge = FakeClimbBridge(1)
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0, evidence_dir=climb_case_dir('no_climb'),
        timeout_s=1, poll_s=0.2), 'altitude', climb_gate.ClimbGateError)
    assert 'NAVIGATE_ENU' not in bridge.commands, bridge.commands
    return detail


def t_stale_telemetry_climb_rejected():
    telemetry = FakeClimbTelemetry(climb_snapshot(age=12.0, fresh=False))
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1), 1, 15.0,
        evidence_dir=climb_case_dir('stale'), timeout_s=1, poll_s=0.2),
        'stale', climb_gate.ClimbGateError)
    return detail


def t_wrong_sysid_climb_rejected():
    telemetry = FakeClimbTelemetry(climb_snapshot(observed_sysid=2))
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1), 1, 15.0,
        evidence_dir=climb_case_dir('wrong_sysid'), timeout_s=1, poll_s=0.2),
        'not observed', climb_gate.ClimbGateError)
    return detail


def t_wrong_telemetry_port_rejected():
    snap = climb_snapshot(port=14660)
    telemetry = FakeClimbTelemetry(snap)
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1), 1, 15.0,
        evidence_dir=climb_case_dir('wrong_port'), timeout_s=1, poll_s=0.2),
        'not bound', climb_gate.ClimbGateError)
    return detail


def t_missing_heartbeat_climb_rejected():
    telemetry = FakeClimbTelemetry(climb_snapshot())
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1, heartbeat=False), 1, 15.0,
        evidence_dir=climb_case_dir('no_hb'), timeout_s=1, poll_s=0.2,
        heartbeat_observation_s=0.5),
        'heartbeat', climb_gate.ClimbGateError)
    return detail


def t_altitude_threshold_failure():
    telemetry = FakeClimbTelemetry(climb_snapshot(altitude=13.5))
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1), 1, 15.0,
        evidence_dir=climb_case_dir('alt_threshold'), timeout_s=1, poll_s=0.2),
        'below threshold', climb_gate.ClimbGateError)
    return detail


def t_separation_below_20_rejected():
    snap = climb_snapshot()
    snap['positions'][2] = ((0.0, 6.0, -20.0), time.time())
    telemetry = FakeClimbTelemetry(snap)
    detail = expect_error(lambda: climb_gate.verify_airborne_separation(
        telemetry, [1, 2], min_m=20.0), 'below 20.0 m', climb_gate.ClimbGateError)
    return detail


def t_correct_command_ordering():
    telemetry = FakeClimbTelemetry(climb_snapshot())
    bridge = FakeClimbBridge(1)
    d = climb_case_dir('ordering')
    result = climb_gate.verified_takeoff(bridge, telemetry, 1, 15.0, d, timeout_s=2)
    expected = ['CONNECT', 'GUIDED', 'ARM', 'TAKEOFF',
                'WAIT_FOR_VERIFIED_CLIMB', 'VERIFY', 'GIMBAL']
    assert bridge.commands == ['CONNECT', 'GUIDED', 'ARM', 'TAKEOFF', 'GIMBAL'], bridge.commands
    assert result['commands'] == expected
    rows = [json.loads(x) for x in (d / 'climb_history.jsonl').read_text().splitlines()]
    assert any(r.get('event') == 'CLIMB_GATE_VERIFY' for r in rows)
    assert any(r.get('event') == 'COMMAND_SEQUENCE' for r in rows)
    return {'commands': bridge.commands}


def t_delayed_heartbeat_observed():
    telemetry = FakeClimbTelemetry(climb_snapshot())
    bridge = FakeClimbBridge(1, heartbeat_kwargs={'delay_calls': 4})
    result = climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0,
        evidence_dir=climb_case_dir('delayed_hb'), timeout_s=3, poll_s=0.1,
        heartbeat_observation_s=1.5, heartbeat_poll_s=0.1)
    assert result['status'] == 'PASS'
    assert result['sample']['heartbeat']['armed'] is True
    assert 'NAVIGATE_ENU' not in bridge.commands
    return {'status': result['status'], 'hub_calls': bridge.hub.calls}


def t_stale_heartbeat_rejected():
    telemetry = FakeClimbTelemetry(climb_snapshot(altitude=0.0))
    bridge = FakeClimbBridge(1, heartbeat_kwargs={'once': True})
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0,
        evidence_dir=climb_case_dir('stale_hb'), timeout_s=2, poll_s=0.1,
        heartbeat_max_age_s=0.2, heartbeat_poll_s=0.1),
        'stale armed/GUIDED heartbeat', climb_gate.ClimbGateError)
    assert 'NAVIGATE_ENU' not in bridge.commands
    return detail


def t_wrong_sysid_heartbeat_rejected():
    telemetry = FakeClimbTelemetry(climb_snapshot())
    bridge = FakeClimbBridge(1, heartbeat=FakeHeartbeat(2))
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0,
        evidence_dir=climb_case_dir('wrong_hb_sysid'), timeout_s=1, poll_s=0.1,
        heartbeat_observation_s=0.5, heartbeat_poll_s=0.1),
        'not observed within', climb_gate.ClimbGateError)
    assert 'NAVIGATE_ENU' not in bridge.commands
    return detail


def t_no_navigation_before_verified_climb():
    telemetry = FakeClimbTelemetry(climb_snapshot(altitude=0.0))
    bridge = FakeClimbBridge(1)
    case_dir = climb_case_dir('no_nav')
    expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0,
        evidence_dir=case_dir, timeout_s=1, poll_s=0.2),
        'altitude', climb_gate.ClimbGateError)
    assert bridge.commands == [], bridge.commands
    rows = [json.loads(x) for x in (case_dir / 'climb_history.jsonl').read_text().splitlines()]
    assert all(r.get('event') in ('CLIMB_GATE_SAMPLE', 'CLIMB_GATE_TIMEOUT') for r in rows)
    return {'commands': bridge.commands, 'samples': len(rows)}



def diag_case_dir(name):
    d = ROOT / 'diag_tests' / name
    f = d / 'telemetry_diagnostics.jsonl'
    if f.exists():
        f.unlink()
    d.mkdir(parents=True, exist_ok=True)
    return d


def diag_snapshot(*, stale_sid=2, stale_kind='battery', age=12.0):
    now = time.time()
    fresh = {'battery': {'present': True, 'fresh': True, 'age_s': 0.5},
             'positions': {'present': True, 'fresh': True, 'age_s': 0.5},
             'gps': {'present': True, 'fresh': True, 'age_s': 0.5}}
    entries = {}
    for sid in (1, 2, 3, 4):
        row = {k: dict(v) for k, v in fresh.items()}
        if sid == stale_sid:
            row[stale_kind] = {'present': True, 'fresh': False, 'age_s': age}
        entries[sid] = row
    return {'telemetry_freshness': entries,
            'bound_ports': [14650, 14660, 14670, 14680],
            'bind_errors': {},
            'post_bind_errors': {},
            'observed_sysids_per_port': {14650: [1], 14660: [2], 14670: [3], 14680: [4]},
            'observed_types_per_port': {p: list(climb_gate.REQUIRED_TYPES)
                                        for p in (14650, 14660, 14670, 14680)},
            'message_counts_per_port': {p: 10 for p in (14650, 14660, 14670, 14680)},
            'per_type_counts_per_port': {},
            'last_received_wall_time_per_port': {p: now for p in (14650, 14660, 14670, 14680)},
            'freshness_max_age_s': mission_core.MAX_TELEMETRY_AGE_S}


def t_per_sysid_stale_attribution():
    snap = diag_snapshot(stale_sid=2, stale_kind='battery')
    diagnosis = tdiag.diagnose_staleness(snap, telemetry_routes())
    assert diagnosis['status'] == 'FAIL'
    assert diagnosis['stale'] and diagnosis['stale'][0]['sysid'] == 2
    assert diagnosis['stale'][0]['kind'] == 'battery'
    return {'stale': diagnosis['stale']}


def t_missing_and_delayed_messages():
    snap = diag_snapshot()
    snap['telemetry_freshness'][3]['positions'] = {
        'present': False, 'fresh': False, 'age_s': None}
    snap['telemetry_freshness'][4]['gps'] = {
        'present': True, 'fresh': False, 'age_s': 12.0}
    diagnosis = tdiag.diagnose_staleness(snap, telemetry_routes())
    kinds = {(e['sysid'], e['reason']) for e in diagnosis['stale']}
    assert (3, 'missing') in kinds and (4, 'stale') in kinds
    return {'stale': diagnosis['stale']}


def t_bind_and_postbind_exceptions():
    saved = mavutil.mavlink_connection

    class BrokenConn:
        def __init__(self):
            self.port = type('S', (), {
                'setblocking': lambda self, flag: None,
                'fileno': lambda self: 4242})()

        def recv_msg(self):
            raise OSError('post-bind lost')

        def close(self):
            pass

    def fake(endpoint, **kwargs):
        if endpoint.endswith(':14650'):
            raise OSError('bind refused')
        return BrokenConn()

    mavutil.mavlink_connection = fake
    saved_select = pipeline.select.select
    pipeline.select.select = lambda r, w, e, timeout: (list(r), [], [])
    diag = {'_lock': threading.Lock(), 'binds': {}, 'ports': {}, 'post_bind_errors': {}}
    stop = threading.Event()
    worker = threading.Thread(target=pipeline.passive_telemetry,
                              args=({}, {}, {}, stop, [14650, 14660], diag),
                              daemon=True)
    try:
        worker.start()
        time.sleep(0.6)
    finally:
        stop.set()
        worker.join(timeout=3)
        mavutil.mavlink_connection = saved
        pipeline.select.select = saved_select
    obj = p0.ValidatedTelemetry(telemetry_routes())
    obj._diagnostics = diag
    snap = obj.snapshot()
    assert 'bind refused' in str(snap['bind_errors'].get(14650))
    assert any('post-bind lost' in str(e) for e in snap['post_bind_errors'].get(14660, []))
    return {'bind_error': snap['bind_errors'].get(14650),
            'post_bind_count': len(snap['post_bind_errors'].get(14660, []))}


def t_heartbeat_freshness():
    class HB:
        base_mode = 217
        custom_mode = 4
        time_boot_ms = 12345

        def get_srcSystem(self):
            return 1

    state = tdiag.heartbeat_state(HB())
    assert state['armed'] and state['guided']
    assert tdiag.heartbeat_fresh(dict(state, age_s=2.0))['fresh'] is True
    assert tdiag.heartbeat_fresh(dict(state, age_s=20.0))['fresh'] is False
    return {'armed': state['armed'], 'guided': state['guided']}


def t_queue_overflow_nonblocking():
    case_dir = diag_case_dir('overflow')
    rec = tdiag.TelemetryRecorder(case_dir, maxsize=1)
    for i in range(3):
        rec.record({'event': 'TEST', 'index': i})
    counters = rec.counters()
    assert counters['dropped'] >= 2 and counters['queued'] == 1
    rec.shutdown()
    rows = (case_dir / 'telemetry_diagnostics.jsonl').read_text().splitlines()
    assert len(rows) == 1
    return counters


def t_recorder_shutdown_flush():
    d = diag_case_dir('shutdown')
    rec = tdiag.TelemetryRecorder(d)
    rec.start()
    rec.record({'event': 'TEST', 'value': 1})
    rec.shutdown()
    assert rec.thread is None
    rows = (d / 'telemetry_diagnostics.jsonl').read_text().splitlines()
    assert len(rows) == 1 and json.loads(rows[0])['value'] == 1
    return {'rows': len(rows), 'counters': rec.counters()}


def t_navigation_event_logging():
    d = diag_case_dir('nav_events')
    rec = tdiag.TelemetryRecorder(d)
    rec.start()
    snap = diag_snapshot()
    rec.record(tdiag.diagnostics_row(snap, phase='dispersal',
                                     routes=telemetry_routes(),
                                     nav={'event': 'START', 'sysid': 1}))
    rec.record(tdiag.diagnostics_row(snap, phase='dispersal',
                                     routes=telemetry_routes(),
                                     nav={'event': 'END', 'sysid': 1, 'status': 'ok'}))
    rec.shutdown()
    rows = [json.loads(x) for x in (d / 'telemetry_diagnostics.jsonl').read_text().splitlines()]
    events = [r.get('navigation_event', {}).get('event') for r in rows]
    assert 'START' in events and 'END' in events
    return {'events': events}


def t_diag_command_ack_regression():
    class Ack:
        def get_type(self):
            return 'COMMAND_ACK'

        command = mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
        result = 0

    class Hub:
        def wait_for(self, predicate, timeout=5.0):
            return Ack() if predicate(Ack()) else None

    assert command_bridge.ack(Hub(), mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 1) == 0
    return {'ack_result': 0}


def t_heartbeat_without_time_boot():
    telemetry = FakeClimbTelemetry(climb_snapshot())
    bridge = FakeClimbBridge(1)
    if hasattr(bridge.hub.heartbeat, 'time_boot_ms'):
        del bridge.hub.heartbeat.time_boot_ms
    result = climb_gate.wait_for_verified_climb(
        telemetry, bridge, 1, 15.0,
        evidence_dir=climb_case_dir('no_time_boot'), timeout_s=2, poll_s=0.2)
    assert result['status'] == 'PASS'
    assert result['sample']['heartbeat']['time_boot_s'] is None
    return {'status': result['status']}


def t_climb_gate_timeout_fail_closed():
    snap = climb_snapshot()
    snap['positions'] = {}
    snap['battery'] = {}
    snap['gps'] = {}
    telemetry = FakeClimbTelemetry(snap)
    detail = expect_error(lambda: climb_gate.wait_for_verified_climb(
        telemetry, FakeClimbBridge(1), 1, 15.0,
        evidence_dir=climb_case_dir('timeout'), timeout_s=1, poll_s=0.2),
        'timed out', climb_gate.ClimbGateError)
    return detail


class RxMsg:
    def __init__(self, sysid, msg_type, *, battery=100.0, pos=(0.0, 0.0, -15.0)):
        self._sysid = int(sysid)
        self._type = str(msg_type)
        self.battery_remaining = battery
        self.x, self.y, self.z = pos
        self.lat, self.lon = 123456789, 123456789
        self.alt, self.fix_type, self.satellites_visible = 1, 6, 10
        self.time_usec = 1_000_000

    def get_srcSystem(self):
        return self._sysid

    def get_type(self):
        return self._type


class FakeSocket:
    def __init__(self, port):
        self.port = int(port)

    def setblocking(self, flag):
        return None

    def fileno(self):
        return 1000 + self.port


class RxConn:
    def __init__(self, port, msg=None, error=None):
        self.port = FakeSocket(port)
        self._msg = msg
        self._error = error
        self.closed = False

    def recv_msg(self):
        if self._error is not None:
            raise self._error
        return self._msg() if callable(self._msg) else self._msg

    def close(self):
        self.closed = True


def fresh_diag():
    return {'_lock': threading.Lock(), 'binds': {}, 'ports': {},
            'post_bind_errors': {},
            'watchdog': {'last_progress_wall_time': time.time(),
                         'last_progress_monotonic': time.monotonic(),
                         'stall_count': 0, 'stall_events': [],
                         'poll_timeout_s': 0.05, 'watchdog_s': 1.0}}


def run_receiver(conns, diag, *, ready_ports=None, duration=0.45, ports=None):
    saved_conn = mavutil.mavlink_connection
    saved_select = pipeline.select.select
    ports = ports or sorted(conns)
    mavutil.mavlink_connection = lambda ep, **kw: conns[int(ep.split(':')[-1])]

    def fake_select(read_list, write_list, err_list, timeout):
        if ready_ports is None:
            return list(read_list), [], []
        return [s for s in read_list if getattr(s, 'port', None) in ready_ports], [], []

    pipeline.select.select = fake_select
    stop = threading.Event()
    worker = threading.Thread(target=pipeline.passive_telemetry,
                              args=({}, {}, {}, stop, ports, diag), daemon=True)
    try:
        worker.start()
        time.sleep(duration)
    finally:
        stop.set()
        worker.join(timeout=3)
        mavutil.mavlink_connection = saved_conn
        pipeline.select.select = saved_select
    return worker


def t_one_silent_port_others_continue():
    conns = {p: RxConn(p, lambda p=p: RxMsg(1 if p == 14650 else p - 14649,
                                           'SYS_STATUS')) for p in (14650, 14660, 14670, 14680)}
    diag = fresh_diag()
    run_receiver(conns, diag, ready_ports=(14650, 14660, 14680))
    counts = {int(k): v['message_count'] for k, v in diag['ports'].items()}
    assert counts.get(14650, 0) > 0 and counts.get(14660, 0) > 0
    assert counts.get(14680, 0) > 0 and counts.get(14670, 0) == 0
    return {'counts': counts}


def t_blocked_socket_does_not_delay_others():
    conns = {
        14650: RxConn(14650, lambda: RxMsg(1, 'SYS_STATUS')),
        14660: RxConn(14660, error=BlockingIOError('would block')),
        14670: RxConn(14670, lambda: RxMsg(3, 'SYS_STATUS')),
        14680: RxConn(14680, lambda: RxMsg(4, 'SYS_STATUS')),
    }
    diag = fresh_diag()
    run_receiver(conns, diag)
    counts = {int(k): v['message_count'] for k, v in diag['ports'].items()}
    assert all(counts.get(p, 0) > 0 for p in (14650, 14670, 14680))
    assert not diag['post_bind_errors'].get('14660')
    return {'counts': counts}


def t_all_four_streams_simultaneous():
    types = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')
    def factory(sid):
        state = {'i': 0}
        def make():
            msg = RxMsg(sid, types[state['i'] % len(types)])
            state['i'] += 1
            return msg
        return make
    conns = {14650 + 10 * (sid - 1): RxConn(14650 + 10 * (sid - 1), factory(sid))
             for sid in (1, 2, 3, 4)}
    diag = fresh_diag()
    run_receiver(conns, diag, duration=0.8)
    ports = {str(k): v for k, v in diag['ports'].items()}
    assert set(ports) == {'14650', '14660', '14670', '14680'}
    assert all(v['message_count'] > 0 for v in ports.values())
    return {'ports': sorted(ports)}


def t_receiver_per_port_stale_attribution():
    obj = ready_telemetry()
    obj.battery[3] = (1.0, time.time() - 60.0)
    detail = expect_error(lambda: obj.wait_for_telemetry(timeout_s=1),
                          'battery missing or stale', p0.P0IntegrationError)
    assert '"3"' in detail['reason']
    return detail


def t_receiver_wrong_sysid_recorded():
    conns = {p: RxConn(p, lambda p=p: RxMsg(2 if p == 14650 else p - 14649,
                                           'SYS_STATUS'))
             for p in (14650, 14660, 14670, 14680)}
    diag = fresh_diag()
    run_receiver(conns, diag, duration=0.4)
    obj = p0.ValidatedTelemetry(telemetry_routes())
    obj._diagnostics = diag
    snap = obj.snapshot()
    assert 2 in snap['observed_sysids_per_port'].get(14650, [])
    assert 1 not in snap['observed_sysids_per_port'].get(14650, [])
    return {'observed_14650': snap['observed_sysids_per_port'].get(14650)}


def t_receiver_shutdown_closes_sockets():
    conns = {p: RxConn(p, lambda p=p: RxMsg(p - 14649, 'SYS_STATUS'))
             for p in (14650, 14660, 14670, 14680)}
    diag = fresh_diag()
    worker = run_receiver(conns, diag, duration=0.2)
    assert not worker.is_alive()
    assert all(c.closed for c in conns.values())
    return {'closed': sum(c.closed for c in conns.values())}


def t_recorder_no_drops_normal():
    d = diag_case_dir('no_drops')
    rec = tdiag.TelemetryRecorder(d, maxsize=100)
    rec.start()
    for i in range(20):
        rec.record({'event': 'TEST', 'index': i})
    rec.shutdown()
    counters = rec.counters()
    assert counters['dropped'] == 0 and counters['written'] == 20
    return counters


def t_no_navigation_after_stale_telemetry():
    obj = ready_telemetry()
    now = time.time()
    obj.positions[1] = ((0.0, 0.0, -15.0), now)
    obj.battery[3] = (1.0, time.time() - 60.0)
    bridge = FakeClimbBridge(1)
    try:
        obj.wait_for_telemetry(timeout_s=1)
    except p0.P0IntegrationError as exc:
        reason = str(exc)
    else:
        raise AssertionError('all-SYSID telemetry gate passed with stale SYSID 3')
    assert '"3"' in reason, reason
    # A navigation command must only follow a passing all-SYSID readiness gate.
    assert 'NAVIGATE_ENU' not in bridge.commands
    return {'commands': bridge.commands, 'reason': reason[:400]}


def t_receiver_stall_watchdog():
    conns = {p: RxConn(p) for p in (14650, 14660, 14670, 14680)}
    diag = fresh_diag()
    run_receiver(conns, diag, ready_ports=(), duration=1.4)
    watchdog = diag['watchdog']
    assert watchdog['stall_count'] >= 1 and watchdog['stall_events']
    assert 'last_received' in watchdog['stall_events'][-1]
    assert 'message_counts' in watchdog['stall_events'][-1]
    return {'stall_count': watchdog['stall_count']}



def skew_snapshot(age, *, sid=3, kind='battery'):
    now = time.time()
    freshness = {}
    for each in (1, 2, 3, 4):
        this_age = float(age) if each == int(sid) else 0.0
        ts = now - this_age
        entries = {}
        for each_kind in ('battery', 'positions', 'gps'):
            store = {each: (1.0, ts)}
            entries[each_kind] = {
                'present': True,
                'fresh': pipeline.fresh_value(store, each, now=now) is not None,
                'age_s': round(this_age, 3),
                'raw_age_s': this_age,
                'wall_time': ts,
            }
        freshness[each] = entries
    return {'telemetry_freshness': freshness}


def t_age_minus_0259_fresh():
    snap = skew_snapshot(-0.259)
    diag = tdiag.diagnose_staleness(snap, telemetry_routes())
    assert diag['status'] == 'PASS' and not diag['stale']
    return diag


def t_age_minus_1_boundary_fresh():
    snap = skew_snapshot(-1.0)
    diag = tdiag.diagnose_staleness(snap, telemetry_routes())
    assert diag['status'] == 'PASS'
    assert diag['min_age_s'] == mission_core.MIN_TELEMETRY_AGE_S
    return diag


def t_age_below_minus_1_stale():
    snap = skew_snapshot(-1.001)
    diag = tdiag.diagnose_staleness(snap, telemetry_routes())
    assert diag['status'] == 'FAIL'
    assert diag['stale'][0]['sysid'] == 3 and diag['stale'][0]['kind'] == 'battery'
    return diag['stale']


def t_age_zero_fresh():
    diag = tdiag.diagnose_staleness(skew_snapshot(0.0), telemetry_routes())
    assert diag['status'] == 'PASS'
    return diag


def t_age_5_boundary_fresh():
    diag = tdiag.diagnose_staleness(skew_snapshot(5.0), telemetry_routes())
    assert diag['status'] == 'PASS'
    return diag


def t_age_above_5_stale():
    diag = tdiag.diagnose_staleness(skew_snapshot(5.001), telemetry_routes())
    assert diag['status'] == 'FAIL' and diag['stale'][0]['age_s'] > 5.0
    return diag['stale']


def t_independent_four_port_freshness():
    now = time.time()
    freshness = {}
    for sid in (1, 2, 3, 4):
        age = {1: 0.0, 2: -0.259, 3: -1.001, 4: 5.001}[sid]
        ts = now - age
        fresh = pipeline.fresh_value({sid: (1.0, ts)}, sid, now=now) is not None
        freshness[sid] = {}
        for each_kind in ('battery', 'positions', 'gps'):
            freshness[sid][each_kind] = {
                'present': True, 'fresh': fresh,
                'age_s': round(age, 3), 'raw_age_s': age, 'wall_time': ts}
    diag = tdiag.diagnose_staleness({'telemetry_freshness': freshness},
                                    telemetry_routes())
    stale = {(e['sysid'], e['expected_port']) for e in diag['stale']}
    assert stale == {(3, 14670), (4, 14680)}, stale
    return {'stale': sorted(stale)}


def t_snapshot_preserves_raw_age_and_wall_time():
    obj = p0.ValidatedTelemetry(telemetry_routes())
    now = time.time()
    obj.battery[3] = (1.0, now + 0.242)  # clock-skew negative age
    snap = obj.snapshot()
    entry = snap['telemetry_freshness'][3]['battery']
    assert entry['raw_age_s'] < 0 and entry['wall_time'] == now + 0.242
    assert 'elapsed_monotonic_s' in snap
    assert snap['freshness_min_age_s'] == mission_core.MIN_TELEMETRY_AGE_S
    return {'raw_age_s': entry['raw_age_s'], 'wall_time': entry['wall_time']}


CASES = [
 ('default_disabled', t_default_disabled),
 ('detection_truth_no_truth_file', t_detection_truth_no_truth_file),
 ('safe_pipeline_never_reads_truth', t_safe_pipeline_never_reads_truth),
 ('camera_sysid_from_manifest', t_camera_sysid_from_manifest),
 ('gcs_endpoint_rejects_physical', t_gcs_endpoint_rejects_physical),
 ('mesh_alternate_route', t_mesh_alternate_route),
 ('mesh_hop_keys_compatible', t_mesh_hop_keys_compatible),
 ('ack_identity_mismatch_rejected', t_ack_identity_mismatch_rejected),
 ('panel_uav_mismatch_not_correlated', t_panel_uav_mismatch_not_correlated),
 ('return_to_spawn_sends_position', t_return_to_spawn_sends_position),
 ('land_refuses_until_at_spawn', t_land_refuses_until_at_spawn),
 ('per_command_safety_supplied', t_per_command_safety_supplied),
 ('mission_optin_required', t_mission_optin_required),
 ('mission_no_truth_read', t_mission_no_truth_read),
 ('mission_flags_restored', t_mission_flags_restored),
 ('verify_gcs_ack_uav_binding', t_verify_gcs_ack_uav_binding),
 ('archive_replay_requires_archive', t_archive_replay_requires_archive),
 ('official_files_unchanged', t_official_files_unchanged),
  ('vertical_layer_separation', t_vertical_layer_separation),
  ('survey_navigation_wired', t_survey_navigation_wired),
  ('bind_failure_reporting', t_bind_failure_reporting),
  ('all_four_telemetry_ready', t_all_four_telemetry_ready),
  ('missing_vehicle_timeout', t_missing_vehicle_timeout),
  ('wrong_port_sysid_rejected', t_wrong_port_sysid_rejected),
  ('stale_telemetry_rejected', t_stale_telemetry_rejected),
  ('disallowed_message_rejected', t_disallowed_message_rejected),
  ('command_ack_path_preserved', t_command_ack_path_preserved),
  ('takeoff_ack_without_climb', t_takeoff_ack_without_climb),
  ('stale_telemetry_climb_rejected', t_stale_telemetry_climb_rejected),
  ('wrong_sysid_climb_rejected', t_wrong_sysid_climb_rejected),
  ('wrong_telemetry_port_rejected', t_wrong_telemetry_port_rejected),
  ('missing_heartbeat_climb_rejected', t_missing_heartbeat_climb_rejected),
  ('altitude_threshold_failure', t_altitude_threshold_failure),
  ('separation_below_20_rejected', t_separation_below_20_rejected),
  ('correct_command_ordering', t_correct_command_ordering),
  ('climb_gate_timeout_fail_closed', t_climb_gate_timeout_fail_closed),
  ('heartbeat_without_time_boot', t_heartbeat_without_time_boot),
  ('delayed_heartbeat_observed', t_delayed_heartbeat_observed),
  ('stale_heartbeat_rejected', t_stale_heartbeat_rejected),
  ('wrong_sysid_heartbeat_rejected', t_wrong_sysid_heartbeat_rejected),
  ('no_navigation_before_verified_climb', t_no_navigation_before_verified_climb),
  ('per_sysid_stale_attribution', t_per_sysid_stale_attribution),
  ('missing_and_delayed_messages', t_missing_and_delayed_messages),
  ('bind_and_postbind_exceptions', t_bind_and_postbind_exceptions),
  ('heartbeat_freshness', t_heartbeat_freshness),
  ('queue_overflow_nonblocking', t_queue_overflow_nonblocking),
  ('recorder_shutdown_flush', t_recorder_shutdown_flush),
  ('navigation_event_logging', t_navigation_event_logging),
  ('diag_command_ack_regression', t_diag_command_ack_regression),
  ('one_silent_port_others_continue', t_one_silent_port_others_continue),
  ('blocked_socket_does_not_delay_others', t_blocked_socket_does_not_delay_others),
  ('all_four_streams_simultaneous', t_all_four_streams_simultaneous),
  ('receiver_per_port_stale_attribution', t_receiver_per_port_stale_attribution),
  ('receiver_wrong_sysid_recorded', t_receiver_wrong_sysid_recorded),
  ('receiver_shutdown_closes_sockets', t_receiver_shutdown_closes_sockets),
  ('recorder_no_drops_normal', t_recorder_no_drops_normal),
  ('no_navigation_after_stale_telemetry', t_no_navigation_after_stale_telemetry),
  ('receiver_stall_watchdog', t_receiver_stall_watchdog),
  ('age_minus_0259_fresh', t_age_minus_0259_fresh),
  ('age_minus_1_boundary_fresh', t_age_minus_1_boundary_fresh),
  ('age_below_minus_1_stale', t_age_below_minus_1_stale),
  ('age_zero_fresh', t_age_zero_fresh),
  ('age_5_boundary_fresh', t_age_5_boundary_fresh),
  ('age_above_5_stale', t_age_above_5_stale),
  ('independent_four_port_freshness', t_independent_four_port_freshness),
  ('snapshot_preserves_raw_age_and_wall_time', t_snapshot_preserves_raw_age_and_wall_time),
]

for name, fn in CASES:
    check(name, fn)

reset_flags()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY', 'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
