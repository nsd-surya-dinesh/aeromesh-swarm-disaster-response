#!/usr/bin/env python3
"""TEST ONLY local SITL activation harness tests. No runtime or network."""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
EVIDENCE = Path('/home/surya/pushpak_native') / 'final_evidence'
sys.path.insert(0, str(BASE))
import r1_local_sitl_activation as act
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_phase4_activation')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = EVIDENCE / 'ss_meity_local_sitl_activation_results.json'
RESULTS = []
NOW = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
START, EXPIRY = '2026-11-27T23:59:00Z', '2026-11-28T01:00:00Z'
V6 = EVIDENCE / 'ss_meity_r1_authorization_tracking_v6.json'
CORE = BASE / 'mission_core.py'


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
    raise AssertionError(f'{reason} was not rejected')


def enable():
    act.ACTIVATION_ENABLED = True
    profile.LOCAL_SITL_PROFILE_ENABLED = True


def reset():
    act.deactivate()
    act.ACTIVATION_ENABLED = False
    profile.LOCAL_SITL_PROFILE_ENABLED = False


def manifest_fixture(**mutations):
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'type': 'ardupilot_iris_gimbal',
            'spawn': {'enu': [-606.0, -15.0 + 6.0 * i, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}},
                {'kind': 'gps', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gps'}},
                {'kind': 'gimbal.3axis', 'id': 'gimbal_cam'}]},
        })
    data = {'gcs': {'pose_enu': [-615.0, 0.0]}, 'vehicles': vehicles}
    data.update(mutations)
    path = ROOT / ('manifest_%d.json' % len(list(ROOT.glob('manifest_*.json'))))
    path.write_text(json.dumps(data), encoding='utf-8')
    return rm.load_runtime_manifest(path), hashlib.sha256(path.read_bytes()).hexdigest()


def r1_payload(**changes):
    value = {'scope': 'LOCAL_DEV_SITL_ONLY', 'operator': 'SS_SIM_OPERATOR',
             'run_id': 'RUN_LOCAL_001', 'local_only': True,
             'physical_disabled': True, 'production_gates_untouched': True}
    value.update(changes)
    return value


def g11_payload(**changes):
    value = {'separation_m': 20.0, 'tree_clearance_m': 5.0, 'vertical_layer_m': 5.0,
             'telemetry_age_s': 5.0, 'link_loss_timeout_s': 10.0,
             'landing_distance_m': 2.0,
             'abort_owner': 'SS_SIM_OPERATOR', 'estop_owner': 'SS_SIM_OPERATOR'}
    value.update(changes)
    return value


def evidence(kind, payload, *, signer='SS_LOCAL_OPERATOR', ref='SIG-LOCAL-001',
             start=START, expiry=EXPIRY):
    obj = {'kind': kind, 'signer': signer, 'signature_reference': ref,
           'timestamp_utc': start, 'expiry_utc': expiry, 'payload': dict(payload)}
    obj['sha256'] = act.digest(payload)
    return obj


def attestation(r1, g11, manifest_sha256, **changes):
    payload = {'r1_authorization_sha256': act.digest(r1),
               'g11_safety_sha256': act.digest(g11),
               'manifest_sha256': manifest_sha256}
    obj = {'kind': act.ATTEST_KIND, 'signer': 'SS_LOCAL_ATTESTER',
           'signature_reference': 'SIG-ATTEST-001', 'signature': 'EVIDENCE-BINDING-001',
           'timestamp_utc': START, 'expiry_utc': EXPIRY,
           'payload': payload, **changes}
    obj['sha256'] = act.digest(payload)
    obj.update({'r1_authorization_sha256': payload['r1_authorization_sha256'],
                'g11_safety_sha256': payload['g11_safety_sha256'],
                'manifest_sha256': payload['manifest_sha256']})
    obj.update(changes)
    return obj


def bundle():
    fleet, manifest_sha = manifest_fixture()
    r1 = evidence(act.R1_KIND, r1_payload())
    g11 = evidence(act.G11_KIND, g11_payload())
    return fleet, manifest_sha, r1, g11, attestation(r1, g11, manifest_sha)


def do_activate(r1=None, g11=None, att=None, fleet=None, now=NOW):
    fleet, manifest_sha, base_r1, base_g11, base_att = bundle()
    return act.activate(r1 or base_r1, g11 or base_g11, att or base_att,
                        fleet or fleet, now=now)


# --- 1. Default-disabled and wiring ---------------------------------------

def t_default_disabled():
    assert act.ACTIVATION_ENABLED is False
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False
    assert profile.ACTIVE is None
    return {'harness': False, 'profile': False, 'active': None}


def t_activate_requires_harness_flag():
    fleet, _, r1, g11, att = bundle()
    return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                        'local activation harness disabled', act.ActivationError)


def t_activate_requires_profile_flag():
    fleet, _, r1, g11, att = bundle()
    act.ACTIVATION_ENABLED = True
    try:
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'local SITL profile not explicitly enabled', act.ActivationError)
    finally:
        act.ACTIVATION_ENABLED = False


def t_cli_requires_explicit_flag():
    src = (BASE / 'r1_local_sitl_activation.py').read_text()
    assert "'--enable-local-activation', action='store_true'" in src
    assert "if not args.enable_local_activation:" in src
    assert 'return 2' in src
    return {'explicit_flag_required': True}


def t_no_process_network_mavlink():
    src = (BASE / 'r1_local_sitl_activation.py').read_text()
    assert all(m not in src for m in ('subprocess', 'Popen', 'socket', 'mavutil', 'pymavlink'))
    return {'process': False, 'network': False, 'mavlink': False}


# --- 2. Valid activation ---------------------------------------------------

def t_valid_activation():
    enable()
    try:
        ctx = do_activate()
        assert ctx['scope'] == 'LOCAL_DEV_SITL_ONLY'
        assert ctx['sysids'] == [1, 2, 3, 4]
        assert ctx['activation_harness']['status'] == 'ACTIVE_LOCAL_SITL_ONLY'
        assert ctx['activation_harness']['verification'] == 'STRUCTURAL_EVIDENCE_BINDING_ONLY'
        assert ctx['activation_harness']['organizer_approval_claim'] is False
        assert ctx['approval_claim'] is False
        assert ctx['production_gates_touched'] is False
        return {'scope': ctx['scope'], 'sysids': ctx['sysids'],
                'verification': 'structural'}
    finally:
        reset()


def t_activation_endpoints_and_spawns():
    enable()
    try:
        ctx = do_activate()
        assert ctx['endpoints'] == {i: f'127.0.0.1:{14651 + 10 * (i - 1)}' for i in range(1, 5)}
        assert ctx['physical_isolation']['physical'] == 'blocked'
        return {'endpoints': ctx['endpoints']}
    finally:
        reset()


def t_duplicate_activation_rejected():
    enable()
    try:
        do_activate()
        fleet, _, r1, g11, att = bundle()
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'an activation is already in progress', act.ActivationError)
    finally:
        reset()


def t_deactivation_clears():
    enable()
    try:
        do_activate()
        act.deactivate()
        import r1_local_sitl_profile as prof
        return expect_error(lambda: prof.active_context(),
                            'no active local SITL profile', prof.LocalProfileError)
    finally:
        reset()


# --- 3. Expiry / signature / evidence rejection ----------------------------

def t_r1_expired():
    enable()
    try:
        r1 = evidence(act.R1_KIND, r1_payload(), expiry='2026-11-27T23:59:59Z')
        return expect_error(lambda: do_activate(r1=r1),
                            'R1 operator authorization outside valid UTC window',
                            act.ActivationError)
    finally:
        reset()


def t_r1_future():
    enable()
    try:
        r1 = evidence(act.R1_KIND, r1_payload(), start='2026-11-28T00:30:00Z',
                      expiry='2026-11-28T01:00:00Z')
        return expect_error(lambda: do_activate(r1=r1),
                            'R1 operator authorization outside valid UTC window',
                            act.ActivationError)
    finally:
        reset()


def t_r1_unsigned():
    enable()
    try:
        r1 = evidence(act.R1_KIND, r1_payload(), ref='NOT_SUPPLIED')
        return expect_error(lambda: do_activate(r1=r1),
                            'signature_reference contains a placeholder', act.ActivationError)
    finally:
        reset()


def t_r1_wrong_kind():
    enable()
    try:
        r1 = evidence('PRODUCTION_AUTHORIZATION', r1_payload())
        return expect_error(lambda: do_activate(r1=r1),
                            'R1 operator authorization kind mismatch', act.ActivationError)
    finally:
        reset()


def t_r1_wrong_scope():
    enable()
    try:
        r1 = evidence(act.R1_KIND, r1_payload(scope='PRODUCTION_FLIGHT'))
        return expect_error(lambda: do_activate(r1=r1),
                            'R1 authorization scope is not local SITL only', act.ActivationError)
    finally:
        reset()


def t_g11_unsigned():
    enable()
    try:
        g11 = evidence(act.G11_KIND, g11_payload(), ref='')
        return expect_error(lambda: do_activate(g11=g11),
                            'signature_reference missing or empty', act.ActivationError)
    finally:
        reset()


def t_g11_test_only_owner():
    enable()
    try:
        g11 = evidence(act.G11_KIND, g11_payload(abort_owner='TEST_ONLY_OWNER'))
        return expect_error(lambda: do_activate(g11=g11),
                            'G11 safety configuration invalid', act.ActivationError)
    finally:
        reset()


def t_g11_payload_tampered():
    enable()
    try:
        g11 = evidence(act.G11_KIND, g11_payload())
        g11['payload']['separation_m'] = 10.0
        return expect_error(lambda: do_activate(g11=g11),
                            'G11 signed safety config payload digest mismatch',
                            act.ActivationError)
    finally:
        reset()


def t_attestation_digest_mismatch():
    enable()
    try:
        fleet, manifest_sha, r1, g11, att = bundle()
        att['manifest_sha256'] = '0' * 64
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'attestation manifest_sha256 mismatch', act.ActivationError)
    finally:
        reset()


def t_attestation_expired():
    enable()
    try:
        _, _, r1, g11, _ = bundle()
        att = attestation(r1, g11, 'ignored', expiry_utc='2026-11-27T23:59:59Z')
        fleet, _, _, _, _ = bundle()
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'activation attestation outside valid UTC window',
                            act.ActivationError)
    finally:
        reset()


# --- 4. Manifest and endpoint rejection ------------------------------------

def t_missing_genuine_manifest():
    enable()
    try:
        import r1_manifest_adapter as adapter
        fleet = adapter.build_manifest()
        fleet['runtime_manifest'] = False
        fleet['gcs_pose_enu'] = (0.0, 0.0)
        for vehicle in fleet['vehicles']:
            vehicle['spawn_enu'] = (0.0, 0.0, 0.0)
            vehicle['extra_out'] = [vehicle['command']]
            vehicle['camera_topic'] = None
        assert fleet['runtime_manifest'] is False
        _, _, r1, g11, att = bundle()
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'genuine runtime manifest required', act.ActivationError)
    finally:
        reset()


def t_manifest_spawn_mismatch():
    enable()
    try:
        fleet, _, r1, g11, att = bundle()
        fleet = copy.deepcopy(fleet)
        fleet['vehicles'][2]['spawn_enu'] = (-606.0, -99.0, 0.195)
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'SYSID 3 spawn pad mismatch', act.ActivationError)
    finally:
        reset()


def t_manifest_gcs_mismatch():
    enable()
    try:
        fleet, _, r1, g11, att = bundle()
        fleet = copy.deepcopy(fleet)
        fleet['gcs_pose_enu'] = (0.0, 0.0)
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'GCS pose mismatch', act.ActivationError)
    finally:
        reset()


def t_physical_endpoint_rejected():
    enable()
    try:
        _, _, r1, g11, _ = bundle()
        raw = {'gcs': {'pose_enu': [-615.0, 0.0]}, 'vehicles': []}
        for i in range(4):
            sid = i + 1
            raw['vehicles'].append({
                'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
                'spawn': {'enu': [-606.0, -15.0 + 6.0 * i, 0.195]},
                'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                              'extra_out': ['udp:0.0.0.0:%d' % (14651 + 10 * i)]},
                'capabilities': {'sensors': [
                    {'kind': 'camera.rgb', 'ros': {'topic': f'/cam_{i}'}}]}})
        p = ROOT / 'physical_manifest.json'
        p.write_text(json.dumps(raw), encoding='utf-8')
        return expect_error(lambda: rm.load_runtime_manifest(p),
                            'valid localhost endpoint', rm.RuntimeManifestError)
    finally:
        reset()


def t_endpoint_collision_rejected():
    enable()
    try:
        fleet, _, r1, g11, att = bundle()
        fleet = copy.deepcopy(fleet)
        fleet['vehicles'][1]['telemetry'] = fleet['vehicles'][0]['telemetry']
        return expect_error(lambda: act.activate(r1, g11, att, fleet, now=NOW),
                            'endpoint collision', act.ActivationError)
    finally:
        reset()


# --- 5. Gate isolation -----------------------------------------------------

def t_production_gate_isolation():
    before = (hashlib.sha256(V6.read_bytes()).hexdigest(),
              hashlib.sha256(CORE.read_bytes()).hexdigest())
    enable()
    try:
        ctx = do_activate()
        after = (hashlib.sha256(V6.read_bytes()).hexdigest(),
                 hashlib.sha256(CORE.read_bytes()).hexdigest())
        assert before == after
        assert ctx['production_gates_touched'] is False
        assert ctx['approval_claim'] is False
        assert 'reason="execution_evidence_required"' in CORE.read_text()
        return {'v6_unchanged': True, 'core_unchanged': True}
    finally:
        reset()


def t_post_activation_flags_still_default():
    enable()
    try:
        do_activate()
    finally:
        reset()
    assert act.ACTIVATION_ENABLED is False
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False
    assert profile.ACTIVE is None
    return {'harness': False, 'profile': False, 'active': None}


CASES = [
 ('default_disabled', t_default_disabled),
 ('activate_requires_harness_flag', t_activate_requires_harness_flag),
 ('activate_requires_profile_flag', t_activate_requires_profile_flag),
 ('cli_requires_explicit_flag', t_cli_requires_explicit_flag),
 ('no_process_network_mavlink', t_no_process_network_mavlink),
 ('valid_activation', t_valid_activation),
 ('activation_endpoints_and_spawns', t_activation_endpoints_and_spawns),
 ('duplicate_activation_rejected', t_duplicate_activation_rejected),
 ('deactivation_clears', t_deactivation_clears),
 ('r1_expired', t_r1_expired),
 ('r1_future', t_r1_future),
 ('r1_unsigned', t_r1_unsigned),
 ('r1_wrong_kind', t_r1_wrong_kind),
 ('r1_wrong_scope', t_r1_wrong_scope),
 ('g11_unsigned', t_g11_unsigned),
 ('g11_test_only_owner', t_g11_test_only_owner),
 ('g11_payload_tampered', t_g11_payload_tampered),
 ('attestation_digest_mismatch', t_attestation_digest_mismatch),
 ('attestation_expired', t_attestation_expired),
 ('missing_genuine_manifest', t_missing_genuine_manifest),
 ('manifest_spawn_mismatch', t_manifest_spawn_mismatch),
 ('manifest_gcs_mismatch', t_manifest_gcs_mismatch),
 ('physical_endpoint_rejected', t_physical_endpoint_rejected),
 ('endpoint_collision_rejected', t_endpoint_collision_rejected),
 ('production_gate_isolation', t_production_gate_isolation),
 ('post_activation_flags_still_default', t_post_activation_flags_still_default),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'activation harness; no runtime; evidence fixtures in-memory',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
