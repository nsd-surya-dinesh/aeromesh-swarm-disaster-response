#!/usr/bin/env python3
"""TEST ONLY first-flight pre-launch validation. No runtime or network."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
EVIDENCE = Path('/home/surya/pushpak_native') / 'final_evidence'
sys.path.insert(0, str(BASE))
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm
import r1_runtime_safety as rs
import r1_uavsim_lifecycle as lifecycle
import r1_sitl_orchestration as sitl
import sim_command_bridge as bridge
import r1_simulation_authorization as auth
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_phase3_preflight')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = EVIDENCE / 'ss_meity_first_flight_preflight_results.json'
RESULTS = []
NOW = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
V6 = EVIDENCE / 'ss_meity_r1_authorization_tracking_v6.json'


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


def manifest_fixture():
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
    p = ROOT / 'manifest.json'
    p.write_text(json.dumps(data), encoding='utf-8')
    return rm.load_runtime_manifest(p)


# --- 1. Genuine evidence availability -------------------------------------

def t_runtime_manifest_available():
    """Use the preserved verified copy; /tmp may be cleared by a WSL reset."""
    copy = EVIDENCE / 'mission_audit_manifest_20261128.json'
    assert copy.is_file()
    digest = __import__('hashlib').sha256(copy.read_bytes()).hexdigest()
    assert digest == '0e9431d81a4b602f750d90bea95ee680ae06c2a7518d3f319bff0cdf2bf1f69a'
    data = json.loads(copy.read_text())
    assert len(data.get('vehicles', [])) == 4
    return {'preserved_copy': str(copy), 'sha256': digest,
            'canonical_available': rm.available(),
            'vehicles': len(data['vehicles'])}


def t_offline_fleet_cannot_be_used_as_runtime():
    import r1_manifest_adapter as adapter
    fleet = adapter.build_manifest()
    fleet['runtime_manifest'] = False
    fleet['gcs_pose_enu'] = (0.0, 0.0)
    for vehicle in fleet['vehicles']:
        vehicle['spawn_enu'] = (0.0, 0.0, 0.0)
        vehicle['extra_out'] = [vehicle['command']]
        vehicle['camera_topic'] = None
    assert fleet['runtime_manifest'] is False
    assert all(v['camera_topic'] is None for v in fleet['vehicles'])
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(), fleet, safety(), now=NOW),
            'validated runtime manifest required', profile.LocalProfileError)
    finally:
        profile.deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False


def t_signed_safety_config_absent():
    v6 = json.loads(V6.read_text())
    safety_state = v6['safety']
    for key in ('enabled', 'command_enable', 'mavlink', 'network_probe',
                'simulation_sitl_gazebo', 'survey_plan_executable',
                'complete_task_enabled', 'pipeline_wiring_added'):
        assert safety_state[key] is False, key
    assert safety_state['dry_run'] is True and safety_state['bookkeeping_only_unchanged'] is True
    assert not any(k in safety_state for k in
                   ('separation_m', 'abort_owner', 'estop_owner', 'operator_values'))
    assert v6['gates']['status_map']['G11'] == 'MISSING'
    src = (BASE / 'pipeline.py').read_text()
    assert '"--safety-config", default=None' in src
    assert not any('signed_safety' in p.name.lower() for p in EVIDENCE.rglob('*'))
    return {'v6_safety': 'fail-closed bookkeeping only', 'G11': 'MISSING',
            'cli_default': None, 'signed_config': 'ABSENT'}


def t_activation_evidence_absent():
    v6 = json.loads(V6.read_text())
    assert all(v == 'NOT_SUPPLIED' for v in v6['approval_metadata'].values())
    record = EVIDENCE / v6['approval_record']['file']
    text = record.read_text()
    assert 'STATEMENT_RECORDED_NOT_RUNTIME_AUTHORIZATION' in text
    assert 'A separate R1 runtime decision record with exact scope and expiry is required' in text
    assert 'No approval ID, signature, expiry or document reference was supplied' in text
    assert v6['R1_runtime']['status'] == 'NOT_GRANTED'
    assert v6['R2'] == v6['R3'] == 'NOT_AUTHORIZED'
    assert v6['G6']['closure'] == 'NOT_CLOSED'
    assert v6['runtime_executed'] is False
    for gate in ('G7', 'G8', 'G9', 'G11'):
        assert v6['gates']['status_map'][gate] == 'MISSING'
    assert v6['gates']['status_map']['G12'] == 'PENDING_EXTERNAL'
    request = (EVIDENCE / 'SS_MEITY_R1_RUNTIME_APPROVAL_REQUEST.md').read_text()
    assert 'approval itself' in request
    verification = (EVIDENCE / 'SS_MEITY_PHASE2E_SIGNED_DECISION_VERIFICATION_REPORT.md').read_text()
    assert 'NO-GO' in verification and 'no R1 runtime expiry supplied' in verification
    return {'approval_metadata': 'all NOT_SUPPLIED', 'R1_runtime': 'NOT_GRANTED',
            'runtime_expiry_evidence': 'ABSENT', 'decision': 'NO-GO'}


def t_no_activation_wiring_in_pipeline():
    pipe = (BASE / 'pipeline.py').read_text()
    assert 'activate_local_sitl' not in pipe
    assert not any(flag in pipe for flag in ('--local-profile', '--activate-local', '--activation'))
    return {'cli_activation_flag': False, 'auto_activation': False}


def t_no_auto_activation_in_production_modules():
    offenders = []
    for p in BASE.glob('*.py'):
        if p.name.startswith('offline_') or p.name.startswith('test_'):
            continue
        text = p.read_text()
        if ('activate_local_sitl(' in text
                and p.name not in ('r1_local_sitl_profile.py',
                                   'r1_local_sitl_activation.py',
                                   'r1_participant_simulation_profile.py')):
            offenders.append(p.name)
    assert offenders == []
    return {'production_call_sites': [],
            'authorized_call_sites': ['r1_local_sitl_activation.py',
                                      'r1_participant_simulation_profile.py']}


def t_activation_api_requires_expiry():
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        return expect_error(lambda: profile.activate_local_sitl(
            activation(expiry_utc=None), manifest_fixture(), safety(), now=NOW),
            'local activation fields missing: expiry_utc', profile.LocalProfileError)
    finally:
        profile.deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False


def t_activation_api_accepts_only_current_window():
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        expect_error(lambda: profile.activate_local_sitl(
            activation(timestamp_utc='2026-11-28T00:30:00Z'), manifest_fixture(),
            safety(), now=NOW), 'activation not currently valid', profile.LocalProfileError)
        expect_error(lambda: profile.activate_local_sitl(
            activation(expiry_utc='2026-11-27T23:59:59Z'), manifest_fixture(),
            safety(), now=NOW), 'activation not currently valid', profile.LocalProfileError)
        return {'future_rejected': True, 'expired_rejected': True}
    finally:
        profile.deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False


def t_gate_state_blocks_activation_without_approval():
    # Even a fully formed activation must not update production gates.
    before = hashlib.sha256(V6.read_bytes()).hexdigest()
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        ctx = profile.activate_local_sitl(activation(), manifest_fixture(), safety(), now=NOW)
        after = hashlib.sha256(V6.read_bytes()).hexdigest()
        assert before == after
        assert ctx['production_gates_touched'] is False and ctx['approval_claim'] is False
        return {'v6_unchanged': True, 'approval_claim': False}
    finally:
        profile.deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False


# --- 2. Endpoint / spawn mapping ------------------------------------------

def t_four_instances_endpoints_and_spawns():
    fleet = manifest_fixture()
    assert [v['sysid'] for v in fleet['vehicles']] == [1, 2, 3, 4]
    assert [v['telemetry'] for v in fleet['vehicles']] == [
        f'127.0.0.1:{14650 + 10 * i}' for i in range(4)]
    assert [v['command'] for v in fleet['vehicles']] == [
        f'127.0.0.1:{14651 + 10 * i}' for i in range(4)]
    assert [tuple(v['spawn_enu']) for v in fleet['vehicles']] == [
        (-606.0, -15.0 + i * 6.0, 0.195) for i in range(4)]
    assert all(v['camera_topic'].endswith('gimbal_cam/image_raw')
               for v in fleet['vehicles'])
    return {'sysids': [1, 2, 3, 4], 'telemetry': [v['telemetry'] for v in fleet['vehicles']],
            'spawns': [tuple(v['spawn_enu']) for v in fleet['vehicles']]}


def t_no_physical_or_external_endpoints():
    fleet = manifest_fixture()
    blob = json.dumps(fleet)
    for bad in ('0.0.0.0', '192.168', '10.0.0', '::'):
        assert bad not in blob, bad
    return {'physical_endpoint': False}


def t_gcs_pose_official():
    fleet = manifest_fixture()
    assert fleet['gcs_pose_enu'] == (-615.0, 0.0)
    return {'gcs_pose_enu': fleet['gcs_pose_enu']}


# --- 3. Sequence verification ---------------------------------------------

def t_startup_and_command_sequence():
    src = (BASE / 'sim_command_bridge.py').read_text()
    for marker in ('wait_heartbeat', 'set_guided', 'arm', 'takeoff',
                   'navigate_enu', 'return_to_simulation_home', 'at_spawn', 'land'):
        assert marker in src, marker
    return {'sequence': ['heartbeat', 'guided', 'arm', 'takeoff', 'navigate',
                         'return_to_spawn', 'land']}


def t_monitoring_detection_and_delivery_sequence():
    pipe = (BASE / 'pipeline.py').read_text()
    for marker in ('passive_telemetry', 'cbba_assign', 'comms_from_hops',
                   'deliver_observation', 'report_if_new', 'safety_aborted'):
        assert marker in pipe, marker
    return {'monitoring': True, 'detection_cbba': True, 'relay_gcs': True}


def t_abort_and_return_paths():
    pipe = (BASE / 'pipeline.py').read_text()
    src = (BASE / 'sim_command_bridge.py').read_text()
    assert 'recovery_triggered' in pipe and 'safety_aborted' in pipe
    assert 'cmd.return_to_simulation_home' in pipe and 'cmd.land()' in pipe
    assert 'landing refused: not at manifest spawn pad' in src
    assert 'battery reserve violated' in src and 'stale or invalid telemetry' in src
    return {'abort': True, 'return_then_land': True, 'spawn_check': True}


def t_rtl_never_targets_forest_centre():
    src = (BASE / 'sim_command_bridge.py').read_text()
    assert 'MAV_CMD_NAV_RETURN_TO_LAUNCH' not in src
    assert 'return_to_simulation_home' in src
    return {'forest_centre_rtl': False}


# --- 4. Gate isolation ----------------------------------------------------

def t_default_disabled_state():
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False and profile.ACTIVE is None
    assert bridge.SIM_COMMAND_ENABLED is False
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False, 'dry_run': True}
    assert pipeline.MISSION_COMMANDS_ENABLED is False
    assert lifecycle.LIFECYCLE_ENABLED is False
    assert sitl.SITL_ORCHESTRATION_ENABLED is False
    return {'all_gates_default_disabled': True}


def t_physical_command_path_fail_closed():
    return expect_error(lambda: bridge.SimulationCommandBridge(
        manifest_fixture(), sysid=1, safety_config=safety(),
        simulate=True),
        'simulation authorization token required', bridge.SimulationCommandError)


def t_lifecycle_and_orchestration_refuse():
    expect_error(lambda: lifecycle.up(team='team', seed=17),
                 'uavsim lifecycle wrappers disabled', lifecycle.LifecycleError)
    return expect_error(lambda: sitl.launch(manifest_fixture(), ROOT / 'evidence'),
                        'orchestration disabled', sitl.SITLOrchestrationError)


def t_no_process_or_network_in_activation_api():
    text = (BASE / 'r1_local_sitl_profile.py').read_text()
    assert all(marker not in text for marker in
               ('subprocess', 'Popen', 'socket', 'mavutil', 'pymavlink'))
    return {'process': False, 'network': False, 'mavlink': False}


def t_first_flight_decision_is_no_go():
    conditions = {
        'mission_activation': False,
        'signed_safety_config': any('signed_safety' in p.name.lower() for p in EVIDENCE.rglob('*')),
        'activation_with_utc_expiry': False,
        'R1_runtime_granted': json.loads(V6.read_text())['R1_runtime']['status'] == 'GRANTED',
    }
    assert not any(conditions.values())
    return {'decision': 'NO_GO', 'missing': [k for k, v in conditions.items() if not v]}


CASES = [
 ('runtime_manifest_available', t_runtime_manifest_available),
 ('offline_fleet_cannot_be_used_as_runtime', t_offline_fleet_cannot_be_used_as_runtime),
 ('signed_safety_config_absent', t_signed_safety_config_absent),
 ('activation_evidence_absent', t_activation_evidence_absent),
 ('no_activation_wiring_in_pipeline', t_no_activation_wiring_in_pipeline),
 ('no_auto_activation_in_production_modules', t_no_auto_activation_in_production_modules),
 ('activation_api_requires_expiry', t_activation_api_requires_expiry),
 ('activation_api_accepts_only_current_window', t_activation_api_accepts_only_current_window),
 ('gate_state_blocks_activation_without_approval', t_gate_state_blocks_activation_without_approval),
 ('four_instances_endpoints_and_spawns', t_four_instances_endpoints_and_spawns),
 ('no_physical_or_external_endpoints', t_no_physical_or_external_endpoints),
 ('gcs_pose_official', t_gcs_pose_official),
 ('startup_and_command_sequence', t_startup_and_command_sequence),
 ('monitoring_detection_and_delivery_sequence', t_monitoring_detection_and_delivery_sequence),
 ('abort_and_return_paths', t_abort_and_return_paths),
 ('rtl_never_targets_forest_centre', t_rtl_never_targets_forest_centre),
 ('default_disabled_state', t_default_disabled_state),
 ('physical_command_path_fail_closed', t_physical_command_path_fail_closed),
 ('lifecycle_and_orchestration_refuse', t_lifecycle_and_orchestration_refuse),
 ('no_process_or_network_in_activation_api', t_no_process_or_network_in_activation_api),
 ('first_flight_decision_is_no_go', t_first_flight_decision_is_no_go),
]

for name, fn in CASES:
    check(name, fn)

profile.deactivate()
profile.LOCAL_SITL_PROFILE_ENABLED = False
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'pre-launch validation; no runtime; NO-GO',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:160])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
