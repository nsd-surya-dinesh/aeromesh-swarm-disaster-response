#!/usr/bin/env python3
"""TEST ONLY local-only SITL profile tests. No runtime or network."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm
import r1_runtime_safety as rs
import sim_command_bridge as bridge
import r1_simulation_authorization as auth
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_local_profile')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_local_sitl_profile_results.json')
RESULTS = []
NOW = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)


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


def manifest_fixture(**changes):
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
    data = {'gcs': {'pose_enu': [-615.0, 0.0]}, 'vehicles': vehicles}
    data.update(changes)
    path = ROOT / ('manifest_%d.json' % len(list(ROOT.glob('manifest_*.json'))))
    path.write_text(json.dumps(data), encoding='utf-8')
    return rm.load_runtime_manifest(path)


def safety():
    return rs.RuntimeSafetyConfig(
        separation_m=20.0, tree_clearance_m=5.0, vertical_layer_m=5.0,
        telemetry_age_s=5.0, link_loss_timeout_s=10.0,
        abort_owner='SS_SIM_OPERATOR', estop_owner='SS_SIM_OPERATOR',
        landing_distance_m=2.0)


def activation(**changes):
    value = {'operator': 'LOCAL_DEV_OPERATOR', 'run_id': 'RUN_TEST_1',
             'timestamp_utc': '2026-11-27T23:59:00Z',
             'expiry_utc': '2026-11-28T01:00:00Z',
             'local_only': True, 'physical_disabled': True,
             'production_gates_untouched': True}
    value.update(changes)
    return value


def enable():
    profile.LOCAL_SITL_PROFILE_ENABLED = True


def reset():
    profile.deactivate()
    profile.LOCAL_SITL_PROFILE_ENABLED = False


class FakeMsg:
    def __init__(self, kind, sysid=1, **attrs):
        self.kind, self.sysid = kind, sysid
        self.__dict__.update(attrs)

    def get_type(self):
        return self.kind

    def get_srcSystem(self):
        return self.sysid


class FakeMav:
    def __init__(self):
        self.long = []

    def command_long_send(self, sysid, compid, cmd, confirmation, *args):
        self.long.append({'sysid': sysid, 'cmd': cmd})


class FakeConn:
    def __init__(self, sysid=1):
        self.target_system = sysid
        self.mav = FakeMav()
        self.queue = [FakeMsg('HEARTBEAT', sysid, base_mode=128, custom_mode=4),
                      FakeMsg('HEARTBEAT', sysid, base_mode=128, custom_mode=4)]
        self.closed = False

    def recv_msg(self):
        return self.queue.pop(0) if self.queue else None

    def wait_heartbeat(self, timeout=5):
        return self

    def set_mode(self, mode):
        self.mode = mode

    def close(self):
        self.closed = True


def t_default_disabled():
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False
    assert profile.ACTIVE is None
    return {'profile_enabled': False, 'active': None}


def t_activation_requires_profile_flag():
    return expect_error(lambda: profile.activate_local_sitl(
        activation(), manifest_fixture(), safety(), now=NOW),
        'local SITL profile disabled', profile.LocalProfileError)


def t_activation_success():
    enable()
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        assert ctx['enabled'] and ctx['scope'] == 'LOCAL_DEV_SITL_ONLY'
        assert ctx['sysids'] == [1, 2, 3, 4]
        assert ctx['endpoints'] == {i: f'127.0.0.1:{14651 + 10 * (i - 1)}' for i in range(1, 5)}
        assert ctx['production_gates_touched'] is False and ctx['approval_claim'] is False
        return {'scope': ctx['scope'], 'sysids': ctx['sysids']}
    finally:
        reset()


def t_missing_operator():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(operator=''), manifest_fixture(), safety(), now=NOW),
            'local activation fields missing', profile.LocalProfileError)
    finally:
        reset()


def t_missing_run_id():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(run_id=None), manifest_fixture(), safety(), now=NOW),
            'local activation fields missing', profile.LocalProfileError)
    finally:
        reset()


def t_invalid_local_only():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(local_only=False), manifest_fixture(), safety(), now=NOW),
            'local activation fields missing', profile.LocalProfileError)
    finally:
        reset()


def t_test_only_operator_rejected():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(operator='TEST_ONLY_OPERATOR'), manifest_fixture(), safety(), now=NOW),
            'TEST_ONLY value rejected', profile.LocalProfileError)
    finally:
        reset()


def t_expired_activation():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(expiry_utc='2026-11-27T23:59:30Z'),
            manifest_fixture(), safety(), now=NOW),
            'activation not currently valid', profile.LocalProfileError)
    finally:
        reset()


def t_future_activation():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(timestamp_utc='2026-11-28T00:30:00Z',
                       expiry_utc='2026-11-28T01:00:00Z'),
            manifest_fixture(), safety(), now=NOW),
            'activation not currently valid', profile.LocalProfileError)
    finally:
        reset()


def t_invalid_timestamp():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(timestamp_utc='not-a-time'), manifest_fixture(), safety(), now=NOW),
            'activation timestamps invalid', profile.LocalProfileError)
    finally:
        reset()


def t_invalid_fleet_flag():
    enable()
    try:
        fleet = manifest_fixture()
        fleet['runtime_manifest'] = False
        return expect_error(lambda: profile.activate_local_sitl(
            activation(), fleet, safety(), now=NOW),
            'validated runtime manifest required', profile.LocalProfileError)
    finally:
        reset()


def t_physical_endpoint_rejected():
    enable()
    try:
        raw = json.loads((ROOT / sorted(ROOT.glob('manifest_*.json'))[0]).read_text())
        raw['vehicles'][0]['endpoints']['extra_out'] = ['udp:0.0.0.0:14651']
        p = ROOT / 'physical.json'
        p.write_text(json.dumps(raw), encoding='utf-8')
        return expect_error(lambda: rm.load_runtime_manifest(p),
                            'valid localhost endpoint', rm.RuntimeManifestError)
    finally:
        reset()


def t_wrong_sysid_rejected():
    enable()
    try:
        raw = json.loads((ROOT / sorted(ROOT.glob('manifest_*.json'))[0]).read_text())
        raw['vehicles'][3]['sysid'] = 9
        p = ROOT / 'wrong_sysid.json'
        p.write_text(json.dumps(raw), encoding='utf-8')
        return expect_error(lambda: rm.load_runtime_manifest(p),
                            'SYSID missing or duplicate', rm.RuntimeManifestError)
    finally:
        reset()


def t_missing_camera_capability_rejected():
    enable()
    try:
        raw = json.loads((ROOT / sorted(ROOT.glob('manifest_*.json'))[0]).read_text())
        raw['vehicles'][2]['capabilities']['sensors'] = []
        p = ROOT / 'no_camera.json'
        p.write_text(json.dumps(raw), encoding='utf-8')
        return expect_error(lambda: rm.load_runtime_manifest(p),
                            'camera capability missing', rm.RuntimeManifestError)
    finally:
        reset()


def t_invalid_safety_rejected():
    enable()
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(), manifest_fixture(),
            rs.RuntimeSafetyConfig(
                separation_m=20.0, tree_clearance_m=5.0, vertical_layer_m=5.0,
                telemetry_age_s=5.0, link_loss_timeout_s=10.0,
                abort_owner='TEST_ONLY_OWNER', estop_owner='SS_SIM_OPERATOR',
                landing_distance_m=2.0), now=NOW),
            'owner missing or TEST_ONLY', profile.LocalProfileError)
    finally:
        reset()


def t_active_context_and_allows():
    enable()
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        allowed = profile.allows(2, ctx['endpoints'][2])
        assert allowed['scope'] == 'LOCAL_DEV_SITL_ONLY'
        return {'allowed': allowed}
    finally:
        reset()


def t_allows_wrong_sysid():
    enable()
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        return expect_error(lambda: profile.allows(9, ctx['endpoints'][2]),
                            'SYSID outside active local profile', profile.LocalProfileError)
    finally:
        reset()


def t_allows_wrong_endpoint():
    enable()
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        return expect_error(lambda: profile.allows(2, '127.0.0.1:49999'),
                            'endpoint differs from active local profile', profile.LocalProfileError)
    finally:
        reset()


def t_deactivate_clears():
    enable()
    try:
        profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        profile.deactivate()
        return expect_error(lambda: profile.active_context(),
                            'no active local SITL profile', profile.LocalProfileError)
    finally:
        reset()




def authorization_fixture(fleet=None):
    plan = {'run_id': 'SS_AUTH_TEST', 'scope': 'LOCAL_DEV_SITL_ONLY',
            'expiry_utc': __import__('datetime').datetime.fromtimestamp(
                __import__('time').time() + 3600,
                tz=__import__('datetime').timezone.utc).isoformat().replace('+00:00', 'Z'),
            'local_only': True, 'physical_disabled': True,
            'production_gates_untouched': True,
            'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'}
    return auth.issue(r1_plan=plan, g11_plan={'plan_class': 'PART2_PARTICIPANT_DELIVERABLE'},
                      fleet=fleet or manifest_fixture(), lifetime_s=1800)

def t_bridge_with_profile():
    enable()
    fleet_doc = manifest_fixture()
    try:
        ctx = profile.activate_local_sitl(activation(), fleet_doc, safety(), now=NOW)
        conn = FakeConn(1)
        b = bridge.SimulationCommandBridge(
            fleet_doc, sysid=1, safety_config=safety(), simulate=True,
            authorization=authorization_fixture(fleet_doc), transport_factory=lambda ep: conn,
            local_profile=ctx)
        b.connect()
        guided = b.set_guided()
        assert guided['vehicle'] == 'ardupilot_iris_gimbal_0'
        return {'profile_scoped': True, 'guided': True}
    finally:
        reset()


def t_bridge_profile_mismatch():
    enable()
    fleet_doc = manifest_fixture()
    try:
        ctx = profile.activate_local_sitl(activation(), fleet_doc, safety(), now=NOW)
        return expect_error(lambda: bridge.SimulationCommandBridge(
            fleet_doc, sysid=9, safety_config=safety(), simulate=True,
            authorization=authorization_fixture(fleet_doc), transport_factory=lambda ep: FakeConn(9),
            local_profile=ctx),
            'SYSID not authorized', bridge.SimulationCommandError)
    finally:
        reset()


def t_pipeline_requires_active_profile():
    reset()
    assert pipeline.sim_command_bridges(manifest_fixture(), safety(), [1, 2, 3, 4],
                                        ROOT / 'evidence') == []
    return {'bridges_without_profile': 0}


def t_pipeline_with_profile():
    fleet_doc = manifest_fixture()
    enable()
    try:
        profile.activate_local_sitl(activation(), fleet_doc, safety(), now=NOW)
        bridges = pipeline.sim_command_bridges(fleet_doc, safety(), [1, 2, 3, 4],
                                               ROOT / 'evidence',
                                               authorization=authorization_fixture(fleet_doc))
        assert [b.sysid for b in bridges] == [1, 2, 3, 4]
        return {'bridges': len(bridges)}
    finally:
        reset()


def t_production_gate_isolation():
    v6 = Path('/home/surya/pushpak_native') / 'final_evidence' / 'ss_meity_r1_authorization_tracking_v6.json'
    core = BASE / 'mission_core.py'
    before = (hashlib.sha256(v6.read_bytes()).hexdigest(),
              hashlib.sha256(core.read_bytes()).hexdigest())
    enable()
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        after = (hashlib.sha256(v6.read_bytes()).hexdigest(),
                 hashlib.sha256(core.read_bytes()).hexdigest())
        assert before == after
        assert ctx['production_gates_touched'] is False
        assert 'reason="execution_evidence_required"' in core.read_text()
        return {'v6_unchanged': True, 'core_unchanged': True}
    finally:
        reset()


def t_no_process_or_network():
    text = (BASE / 'r1_local_sitl_profile.py').read_text()
    assert 'subprocess' not in text and 'Popen' not in text and 'socket' not in text
    return {'process_calls': False, 'network_calls': False}


CASES = [
 ('default_disabled', t_default_disabled),
 ('activation_requires_profile_flag', t_activation_requires_profile_flag),
 ('activation_success', t_activation_success),
 ('missing_operator', t_missing_operator),
 ('missing_run_id', t_missing_run_id),
 ('invalid_local_only', t_invalid_local_only),
 ('test_only_operator_rejected', t_test_only_operator_rejected),
 ('expired_activation', t_expired_activation),
 ('future_activation', t_future_activation),
 ('invalid_timestamp', t_invalid_timestamp),
 ('invalid_fleet_flag', t_invalid_fleet_flag),
 ('physical_endpoint_rejected', t_physical_endpoint_rejected),
 ('wrong_sysid_rejected', t_wrong_sysid_rejected),
 ('missing_camera_capability_rejected', t_missing_camera_capability_rejected),
 ('invalid_safety_rejected', t_invalid_safety_rejected),
 ('active_context_and_allows', t_active_context_and_allows),
 ('allows_wrong_sysid', t_allows_wrong_sysid),
 ('allows_wrong_endpoint', t_allows_wrong_endpoint),
 ('deactivate_clears', t_deactivate_clears),
 ('bridge_with_profile', t_bridge_with_profile),
 ('bridge_profile_mismatch', t_bridge_profile_mismatch),
 ('pipeline_requires_active_profile', t_pipeline_requires_active_profile),
 ('pipeline_with_profile', t_pipeline_with_profile),
 ('production_gate_isolation', t_production_gate_isolation),
 ('no_process_or_network', t_no_process_or_network),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'local-only profile; no runtime, no approval',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
