#!/usr/bin/env python3
"""TEST ONLY participant Part 2 local-simulation profile tests."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
EVIDENCE = Path('/home/surya/pushpak_native') / 'final_evidence'
sys.path.insert(0, str(BASE))
import r1_participant_simulation_profile as part
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm
import sim_command_bridge as bridge

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_participant_profile')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = EVIDENCE / 'ss_meity_participant_profile_results.json'
RESULTS = []
NOW = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
START, EXPIRY = '2026-11-27T23:59:00Z', '2026-11-28T01:00:00Z'
V6 = EVIDENCE / 'ss_meity_r1_authorization_tracking_v6.json'
CORE = BASE / 'mission_core.py'
ENDPOINTS = [f'127.0.0.1:{14650 + 10 * i}' for i in range(4)]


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


def r1_plan(**changes):
    value = {
        'operator': 'PARTICIPANT_OPERATOR', 'run_id': 'PART2_RUN_01',
        'scope': 'LOCAL_DEV_SITL_ONLY', 'timestamp_utc': START, 'expiry_utc': EXPIRY,
        'local_only': True, 'physical_disabled': True, 'production_gates_untouched': True,
        'scenario': './uavsim/scenarios/forest_rescue.yaml', 'seed': 17,
        'duration_s': 1080, 'uav_count': 4, 'endpoints': list(ENDPOINTS),
        'retention_root': 'final_evidence/ss_meity_r1_runs/PART2_RUN_01',
        'plan_class': part.PLAN_CLASS,
        'capabilities': {key: True for key in part.CAPABILITIES},
        'max_speed_ms': 10.0, 'max_altitude_m': 100.0, 'min_separation_m': 20.0,
        'battery_reserve': 0.20, 'sortie_cap_s': 1080.0, 'max_hop_m': 100.0,
    }
    value.update(changes)
    return value


def g11_plan(**changes):
    value = {'separation_m': 20.0, 'tree_clearance_m': 5.0, 'vertical_layer_m': 5.0,
             'telemetry_age_s': 5.0, 'link_loss_timeout_s': 10.0,
             'landing_distance_m': 2.0,
             'abort_owner': 'PARTICIPANT_SAFETY_OWNER',
             'estop_owner': 'PARTICIPANT_SAFETY_OWNER',
             'plan_class': part.PLAN_CLASS}
    value.update(changes)
    return value


def manifest_fixture():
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
    path = ROOT / 'manifest.json'
    path.write_text(json.dumps({'gcs': {'pose_enu': [-615.0, 0.0]},
                                'vehicles': vehicles}), encoding='utf-8')
    return rm.load_runtime_manifest(path)


def local_config():
    return {'sitl_endpoints': list(ENDPOINTS), 'world': 'forest'}


def docker_config():
    return {'image': 'registry.example/sim@sha256:' + 'a' * 64,
            'network': 'host', 'evidence_volume': 'final_evidence'}


def enable():
    part.PARTICIPANT_SIM_ENABLED = True


def reset():
    part.deactivate()
    part.PARTICIPANT_SIM_ENABLED = False
    profile.LOCAL_SITL_PROFILE_ENABLED = False
    profile.ACTIVE = None


# --- default disabled / separation ----------------------------------------

def t_default_disabled():
    assert part.PARTICIPANT_SIM_ENABLED is False
    assert part.ACTIVE is None
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False
    return {'participant': False, 'profile': False}


def t_cli_flag_required():
    src = (BASE / 'r1_participant_simulation_profile.py').read_text()
    assert "'--enable-participant-local-simulation', action='store_true'" in src
    return {'explicit_flag': True}


def t_no_process_network():
    src = (BASE / 'r1_participant_simulation_profile.py').read_text()
    assert all(m not in src for m in ('subprocess', 'Popen', 'socket', 'mavutil'))
    return {'process': False, 'network': False, 'mavlink': False}


def t_no_organizer_approval_dependency():
    src = (BASE / 'r1_participant_simulation_profile.py').read_text()
    assert 'r1_local_sitl_activation' not in src
    assert 'attestation' not in src
    assert 'G7' not in src
    assert part.PLAN_CLASS == 'PART2_PARTICIPANT_DELIVERABLE'
    return {'organizer_approval_required': False, 'plan_class': part.PLAN_CLASS}


def t_disabled_refuses():
    return expect_error(lambda: part.activate_participant(
        r1_plan(), g11_plan(), manifest_fixture(),
        part.METHODS[0], local_config(), now=NOW),
        'participant local-simulation profile disabled', part.ParticipantProfileError)


# --- participant plan validation ------------------------------------------

def t_missing_r1_field():
    plan = r1_plan()
    del plan['retention_root']
    return expect_error(lambda: part.validate_r1_plan(plan, now=NOW),
                        'R1 plan fields missing', part.ParticipantProfileError)


def t_missing_g11_field():
    plan = g11_plan()
    del plan['estop_owner']
    return expect_error(lambda: part.validate_g11_plan(plan),
                        'G11 plan fields missing', part.ParticipantProfileError)


def t_organizer_approval_claim_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(approval_status='APPROVED'), now=NOW),
        'claims organizer approval', part.ParticipantProfileError)


def t_wrong_plan_class_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(plan_class='ORGANIZER_APPROVAL'), now=NOW),
        'not a participant Part 2 deliverable', part.ParticipantProfileError)


def t_test_only_operator_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(operator='TEST_ONLY_OPERATOR'), now=NOW),
        'placeholder', part.ParticipantProfileError)


def t_expired_plan_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(expiry_utc='2026-11-27T23:59:59Z'), now=NOW),
        'UTC window invalid', part.ParticipantProfileError)


def t_future_plan_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(timestamp_utc='2026-11-28T00:30:00Z'), now=NOW),
        'UTC window invalid', part.ParticipantProfileError)


def t_placeholder_owner_rejected():
    return expect_error(lambda: part.validate_g11_plan(
        g11_plan(abort_owner='NOT_SUPPLIED')),
        'placeholder', part.ParticipantProfileError)


def t_capability_missing_rejected():
    caps = {key: True for key in part.CAPABILITIES}
    caps['uav_relay_mesh'] = False
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(capabilities=caps), now=NOW),
        'capability missing: uav_relay_mesh', part.ParticipantProfileError)


def t_uav_count_rejected():
    return expect_error(lambda: part.validate_r1_plan(r1_plan(uav_count=3), now=NOW),
                        'four virtual UAVs', part.ParticipantProfileError)


def t_speed_limit_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(max_speed_ms=11.0), now=NOW),
        'exceeds participant limit', part.ParticipantProfileError)


def t_separation_rejected():
    return expect_error(lambda: part.validate_r1_plan(
        r1_plan(min_separation_m=10.0), now=NOW),
        'below participant minimum', part.ParticipantProfileError)


# --- method config ---------------------------------------------------------

def t_unsupported_method():
    return expect_error(lambda: part.validate_method('PHYSICAL_FLIGHT', local_config()),
                        'unsupported participant execution method', part.ParticipantProfileError)


def t_docker_image_not_pinned():
    config = docker_config()
    config['image'] = 'registry.example/sim:latest'
    return expect_error(lambda: part.validate_method(part.METHODS[1], config),
                        'digest-pinned', part.ParticipantProfileError)


def t_docker_privileged_rejected():
    config = docker_config()
    config['privileged'] = True
    return expect_error(lambda: part.validate_method(part.METHODS[1], config),
                        'physical or privileged', part.ParticipantProfileError)


def t_docker_physical_device_rejected():
    config = docker_config()
    config['physical_devices'] = ['/dev/ttyUSB0']
    return expect_error(lambda: part.validate_method(part.METHODS[1], config),
                        'physical or privileged', part.ParticipantProfileError)


def t_docker_external_network_rejected():
    config = docker_config()
    config['network'] = 'bridge'
    return expect_error(lambda: part.validate_method(part.METHODS[1], config),
                        'host or none only', part.ParticipantProfileError)


def t_local_physical_endpoint_rejected():
    config = local_config()
    config['sitl_endpoints'][0] = 'udp:0.0.0.0:14650'
    return expect_error(lambda: part.validate_method(part.METHODS[0], config),
                        'physical or external endpoint/device', part.ParticipantProfileError)


# --- activation / commands -------------------------------------------------

def t_valid_local_activation():
    enable()
    try:
        ctx = part.activate_participant(r1_plan(), g11_plan(), manifest_fixture(),
                                        part.METHODS[0], local_config(), now=NOW)
        assert ctx['scope'] == 'PARTICIPANT_LOCAL_SIMULATION_ONLY'
        assert ctx['sysids'] == [1, 2, 3, 4]
        assert ctx['method'] == part.METHODS[0]
        assert ctx['organizer_approval_claim'] is False
        assert profile.active_context()['scope'] == 'LOCAL_DEV_SITL_ONLY'
        assert 'uavsim up' in ctx['commands']['startup']
        return {'scope': ctx['scope'], 'method': ctx['method']}
    finally:
        reset()


def t_valid_docker_commands():
    enable()
    try:
        ctx = part.activate_participant(r1_plan(), g11_plan(), manifest_fixture(),
                                        part.METHODS[1], docker_config(), now=NOW)
        command = ctx['commands']['container']
        assert command.startswith('docker run --rm --network host')
        assert '@sha256:' in command and ':/evidence' in command
        assert '--privileged' not in command and '/dev/tty' not in command
        return {'docker_command': 'digest-pinned, no privileged, evidence volume'}
    finally:
        reset()


def t_both_methods_cover_capabilities():
    assert all(cap in part.CAPABILITIES for cap in (
        'example_scenario_inputs', 'four_virtual_uavs', 'ground_to_uav',
        'uav_relay_mesh', 'roi_detection', 'multi_hop_delivery', 'gcs_ack',
        'saved_logs'))
    return {'capabilities': len(part.CAPABILITIES)}


def t_deactivation_clears():
    enable()
    try:
        part.activate_participant(r1_plan(), g11_plan(), manifest_fixture(),
                                  part.METHODS[0], local_config(), now=NOW)
        part.deactivate()
        return expect_error(lambda: profile.active_context(),
                            'no active local SITL profile', profile.LocalProfileError)
    finally:
        reset()


# --- gates ----------------------------------------------------------------

def t_production_gate_isolation():
    before = (hashlib.sha256(V6.read_bytes()).hexdigest(),
              hashlib.sha256(CORE.read_bytes()).hexdigest())
    enable()
    try:
        part.activate_participant(r1_plan(), g11_plan(), manifest_fixture(),
                                  part.METHODS[0], local_config(), now=NOW)
        after = (hashlib.sha256(V6.read_bytes()).hexdigest(),
                 hashlib.sha256(CORE.read_bytes()).hexdigest())
        assert before == after
        assert 'reason="execution_evidence_required"' in CORE.read_text()
        return {'v6_unchanged': True, 'core_unchanged': True}
    finally:
        reset()


def t_physical_safety_fail_closed():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


CASES = [
 ('default_disabled', t_default_disabled),
 ('cli_flag_required', t_cli_flag_required),
 ('no_process_network', t_no_process_network),
 ('no_organizer_approval_dependency', t_no_organizer_approval_dependency),
 ('disabled_refuses', t_disabled_refuses),
 ('missing_r1_field', t_missing_r1_field),
 ('missing_g11_field', t_missing_g11_field),
 ('organizer_approval_claim_rejected', t_organizer_approval_claim_rejected),
 ('wrong_plan_class_rejected', t_wrong_plan_class_rejected),
 ('test_only_operator_rejected', t_test_only_operator_rejected),
 ('expired_plan_rejected', t_expired_plan_rejected),
 ('future_plan_rejected', t_future_plan_rejected),
 ('placeholder_owner_rejected', t_placeholder_owner_rejected),
 ('capability_missing_rejected', t_capability_missing_rejected),
 ('uav_count_rejected', t_uav_count_rejected),
 ('speed_limit_rejected', t_speed_limit_rejected),
 ('separation_rejected', t_separation_rejected),
 ('unsupported_method', t_unsupported_method),
 ('docker_image_not_pinned', t_docker_image_not_pinned),
 ('docker_privileged_rejected', t_docker_privileged_rejected),
 ('docker_physical_device_rejected', t_docker_physical_device_rejected),
 ('docker_external_network_rejected', t_docker_external_network_rejected),
 ('local_physical_endpoint_rejected', t_local_physical_endpoint_rejected),
 ('valid_local_activation', t_valid_local_activation),
 ('valid_docker_commands', t_valid_docker_commands),
 ('both_methods_cover_capabilities', t_both_methods_cover_capabilities),
 ('deactivation_clears', t_deactivation_clears),
 ('production_gate_isolation', t_production_gate_isolation),
 ('physical_safety_fail_closed', t_physical_safety_fail_closed),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'participant Part 2 profile; no runtime; no organizer approval',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
