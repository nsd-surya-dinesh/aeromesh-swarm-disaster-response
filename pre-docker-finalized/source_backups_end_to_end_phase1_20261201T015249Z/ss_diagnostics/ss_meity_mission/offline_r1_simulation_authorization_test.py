#!/usr/bin/env python3
"""TEST ONLY: explicit simulation authorization + manager execution adapter."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
import r1_simulation_authorization as auth
import sim_command_bridge as command_bridge
import r1_participant_p0_integration as p0
import r1_participant_simulation_profile as participant
import r1_participant_mission_orchestrator as orchestrator
import r1_command_safety_gate as safety_gate
import pipeline

RESULTS = []
OUT = ROOT / 'final_evidence/ss_meity_simulation_authorization_results.json'
NOW = time.time()


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, needle, exc=Exception):
    try:
        fn()
    except exc as error:
        assert needle in str(error), (needle, str(error))
        return {'rejected': True, 'reason': str(error)}
    raise AssertionError(needle + ' was not rejected')


def fleet_fixture():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
            'spawn_enu': [-606.0, -15.0 + 6.0 * i, 0.195],
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'telemetry': f'udp:127.0.0.1:{14650 + 10 * i}',
            'command': f'127.0.0.1:{14651 + 10 * i}',
            'extra_out': [f'127.0.0.1:{14651 + 10 * i}'],
        })
    return {'runtime_manifest': True, 'vehicles': vehicles,
            'gcs_pose_enu': [-615.0, 0.0]}


def r1_plan():
    return {'run_id': 'SS_AUTH_TEST', 'scope': 'LOCAL_DEV_SITL_ONLY',
            'timestamp_utc': '2026-12-01T00:00:00Z',
            'expiry_utc': datetime.fromtimestamp(NOW + 7200, timezone.utc).isoformat().replace('+00:00', 'Z'),
            'local_only': True,
            'physical_disabled': True, 'production_gates_untouched': True,
            'plan_class': 'PART2_PARTICIPANT_DELIVERABLE', 'seed': 17,
            'capabilities': {'poi_count': 10}}


def g11_plan():
    return {'plan_class': 'PART2_PARTICIPANT_DELIVERABLE',
            'separation_m': 20.0, 'tree_clearance_m': 5.0, 'vertical_layer_m': 5.0,
            'telemetry_age_s': 5.0, 'link_loss_timeout_s': 10.0,
            'landing_distance_m': 2.0, 'abort_owner': 'PARTICIPANT_LEAD',
            'estop_owner': 'PARTICIPANT_LEAD'}


def token(fleet=None):
    return auth.issue(r1_plan=r1_plan(), g11_plan=g11_plan(),
                      fleet=fleet or fleet_fixture(), now_wall=NOW, lifetime_s=3600)


class DummyBridge:
    sysid = 1

    def __init__(self):
        self.calls = []

    def navigate_enu(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {'ok': True}


def t_valid_authorization():
    t = token()
    verdict = t.validate(fleet=fleet_fixture(), now_wall=NOW)
    assert verdict['scope'] == auth.SCOPE
    assert verdict['physical_safety'] == {'enabled': False, 'command_enable': False,
                                          'dry_run': True}
    return {'token_sha256': verdict['token_sha256'], 'scope': verdict['scope']}


def t_missing_authorization_bridge_rejected():
    return expect_error(
        lambda: command_bridge.SimulationCommandBridge(
            fleet_fixture(), sysid=1, safety_config=object(), simulate=True),
        'simulation authorization token required', command_bridge.SimulationCommandError)


def t_invalid_token_fleet_mismatch():
    t = token()
    altered = fleet_fixture()
    altered['vehicles'][0]['sysid'] = 9
    return expect_error(lambda: t.validate(fleet=altered, now_wall=NOW),
                        'fleet identity mismatch', auth.SimulationAuthorizationError)


def t_missing_authorization_p0_rejected():
    saved = p0.P0_ENABLED
    try:
        p0.P0_ENABLED = True
        return expect_error(
            lambda: p0.activate_p0(r1_plan(), g11_plan(), fleet_fixture(), now=datetime.now(timezone.utc)),
            'simulation authorization token required', p0.P0IntegrationError)
    finally:
        p0.P0_ENABLED = saved


def t_failed_preflight_blocks_execution():
    out = Path(tempfile.mkdtemp(prefix='ss_auth_preflight_'))
    return expect_error(
        lambda: orchestrator.execute(r1_plan=r1_plan(), g11_plan=g11_plan(),
                                     fleet=fleet_fixture(), duration_s=60,
                                     evidence_dir=out, authorization=token(), components={}),
        'manager components required', orchestrator.OrchestratorError)


def t_command_rejection_geofence():
    delegate = DummyBridge()
    saved = participant.PARTICIPANT_SIM_ENABLED
    try:
        participant.PARTICIPANT_SIM_ENABLED = True
        safety = participant.validate_g11_plan(g11_plan())
        guarded = safety_gate.GuardedCommandBridge(
            delegate, fleet=fleet_fixture(), safety_config=safety,
            organizer_fragment=BASE / '..' / '..' / 'uavsim/worlds/fragments/roi_forest.yaml')
        verdict = expect_error(lambda: guarded.navigate_enu(5000.0, 0.0, 15.0, speed_ms=10.0),
                               'geo-fence violation', safety_gate.CommandSafetyError)
        assert delegate.calls == []
        return {'authorized': False, 'reason': verdict['reason']}
    finally:
        participant.PARTICIPANT_SIM_ENABLED = saved


def t_cleanup_and_no_flag_writes():
    assert command_bridge.SIM_COMMAND_ENABLED is False
    assert pipeline.MISSION_COMMANDS_ENABLED is False
    t = token()
    safety = type('Safety', (), {'validate': lambda self: {'status': 'PASS'}})()
    bridge = command_bridge.SimulationCommandBridge(
        fleet_fixture(), sysid=1, safety_config=safety, simulate=True,
        authorization=t)
    assert bridge.authorization['scope'] == auth.SCOPE
    assert command_bridge.SIM_COMMAND_ENABLED is False
    assert pipeline.MISSION_COMMANDS_ENABLED is False
    return {'flags_unchanged': True}


def t_orchestrator_delegates_after_preflight():
    out = Path(tempfile.mkdtemp(prefix='ss_auth_orchestrator_'))
    components = {name: object() for name in ('lifecycle', 'detection', 'terrain',
                                              'relay', 'battery', 'gcs',
                                              'evaluation', 'command_gate')}
    captured = {}
    saved_run = pipeline.run_live
    saved_activate = p0.activate_p0
    saved_deactivate = p0.deactivate_p0
    saved_simulation = participant.PARTICIPANT_SIM_ENABLED
    saved_manager = os.environ.get('SS_SWARM_MISSION_MANAGER_ENABLED')
    try:
        participant.PARTICIPANT_SIM_ENABLED = True
        os.environ['SS_SWARM_MISSION_MANAGER_ENABLED'] = '1'
        p0.activate_p0 = lambda *a, **k: {'scope': 'P0_WIRING'}
        p0.deactivate_p0 = lambda: None
        def fake_run(*a, **k):
            captured['authorization'] = k.get('authorization')
            captured['safety'] = k.get('safety_config')
            return {'simulated': True}
        pipeline.run_live = fake_run
        result = orchestrator.execute(r1_plan=r1_plan(), g11_plan=g11_plan(),
                                      fleet=fleet_fixture(), duration_s=60,
                                      evidence_dir=out, authorization=token(),
                                      components=components)
        assert result['status'] == 'SIMULATION_EXECUTION_COMPLETE'
        assert captured['authorization'] is not None
        assert (out / 'preflight.json').is_file()
        assert (out / 'manager_events.jsonl').is_file()
        assert (out / 'termination.json').is_file()
        assert command_bridge.SIM_COMMAND_ENABLED is False
        assert pipeline.MISSION_COMMANDS_ENABLED is False
        return {'delegated': True, 'logs_written': 3}
    finally:
        pipeline.run_live = saved_run
        p0.activate_p0 = saved_activate
        p0.deactivate_p0 = saved_deactivate
        participant.PARTICIPANT_SIM_ENABLED = saved_simulation
        if saved_manager is None:
            os.environ.pop('SS_SWARM_MISSION_MANAGER_ENABLED', None)
        else:
            os.environ['SS_SWARM_MISSION_MANAGER_ENABLED'] = saved_manager


CASES = [
    ('valid_authorization', t_valid_authorization),
    ('missing_authorization_bridge_rejected', t_missing_authorization_bridge_rejected),
    ('invalid_token_fleet_mismatch', t_invalid_token_fleet_mismatch),
    ('missing_authorization_p0_rejected', t_missing_authorization_p0_rejected),
    ('failed_preflight_blocks_execution', t_failed_preflight_blocks_execution),
    ('command_rejection_geofence', t_command_rejection_geofence),
    ('cleanup_and_no_flag_writes', t_cleanup_and_no_flag_writes),
    ('orchestrator_delegates_after_preflight', t_orchestrator_delegates_after_preflight),
]
for name, fn in CASES:
    check(name, fn)
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY', 'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for item in RESULTS:
    print(item['status'], item['name'], str(item['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
