#!/usr/bin/env python3
"""TEST ONLY coverage for direct execution technical path. No runtime or organizer write."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import pipeline
import r1_manifest_adapter as adapter
import r1_survey_integration as survey
import r1_runtime_safety as runtime_safety
import r1_relay_integration as relay

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_direct_execution')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_direct_execution_results.json')
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ValueError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def fixture_config(**changes):
    values = dict(separation_m=20.0, tree_clearance_m=5.0, vertical_layer_m=5.0,
                  telemetry_age_s=5.0, link_loss_timeout_s=5.0,
                  abort_owner='SS_SIM_OPERATOR', estop_owner='SS_SIM_OPERATOR',
                  landing_distance_m=2.0)
    values.update(changes)
    return runtime_safety.RuntimeSafetyConfig(**values)


def fixture_plan():
    gt = pipeline.load_ground_truth(
        Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_roi8live_20261125T175746Z'))
    return survey.build_survey_plan(adapter.build_manifest(), gt,
                                    gcs_pose=(0.0, 0.0))


def t_manifest_vehicle_ids():
    m = adapter.build_manifest()
    ids = [int(v['sysid']) for v in m['vehicles']]
    assert ids == [1, 2, 3, 4]
    return {'vehicle_ids': ids}


def t_manifest_camera_topics():
    m = adapter.build_manifest()
    topics = ["/%s/gimbal_cam/image_raw" % v['name'] for v in m['vehicles']]
    assert topics[0] == '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw'
    assert len(set(topics)) == 4
    return {'topics': topics[:2], 'count': len(topics)}


def t_scenario_gcs_pose():
    pose = survey.scenario_gcs_pose(Path(pipeline.APPROVED_SCENARIO).read_text())
    assert pose == (-615.0, 0.0)
    return {'gcs_pose': list(pose)}


def t_scenario_hash_constant():
    actual = hashlib.sha256(Path(pipeline.APPROVED_SCENARIO).read_bytes()).hexdigest()
    assert actual == pipeline.APPROVED_SCENARIO_SHA256
    return {'sha256': actual}


def t_survey_grid_lanes():
    plan = fixture_plan()
    ys = sorted({round(p[1], 3) for p in plan['grid']})
    assert len(ys) == 11 and all(abs(ys[i + 1] - ys[i] - 100.0) < 1e-6 for i in range(len(ys) - 1))
    return {'rows': len(ys), 'lane_spacing_m': 100.0, 'points': len(plan['grid'])}


def t_survey_four_allocations():
    plan = fixture_plan()
    allocs = plan['allocations']['allocations']
    assert len(allocs) == 4 and all(a.feasible for a in allocs)
    return {'uavs': [a.uav_id for a in allocs], 'feasible': True}


def t_survey_revisits():
    plan = fixture_plan()
    entries = plan['revisits']['entries']
    assert len(entries) == 10
    assert all(0.0 <= e['appear_s'] <= 2700.0 for e in entries)
    assert plan['speed_ms'] == 10.0
    return {'revisit_entries': len(entries), 'speed_ms': 10.0,
            'unvisited': plan['revisits']['unvisited_sites']}


def t_survey_no_false_coverage():
    plan = fixture_plan()
    assert plan['claimed_complete_coverage'] is False
    assert plan['allocations']['claimed_complete_coverage'] is False
    assert plan['revisits']['claimed_complete_coverage'] is False
    acc = survey.accounting(plan['grid'][:5])
    assert acc['claimed_complete_coverage'] is False
    return {'coverage_claim': False}


def t_safety_config_none_rejected():
    return expect_error(lambda: runtime_safety.evaluate(
        None, positions={1: (0.0, 0.0)}, waypoints=[(0.0, 0.0)],
        trees=[(400.0, 400.0)], battery_ratio=0.8, elapsed_s=10.0,
        telemetry_age_s=1.0), 'operator safety configuration not supplied',
        runtime_safety.SafetyConfigError)


def t_safety_config_missing_value_rejected():
    bad = fixture_config(tree_clearance_m=None)
    return expect_error(lambda: bad.validate(),
                        'missing or invalid', runtime_safety.SafetyConfigError)


def t_safety_config_test_only_owner_rejected():
    bad = fixture_config(abort_owner='TEST_ONLY_OWNER')
    return expect_error(lambda: bad.validate(),
                        'owner missing or TEST_ONLY', runtime_safety.SafetyConfigError)


def t_safety_eval_pass_fixture():
    result = runtime_safety.evaluate(
        fixture_config(),
        positions={1: (0.0, 0.0), 2: (25.0, 0.0), 3: (50.0, 0.0), 4: (75.0, 0.0)},
        waypoints=[(0.0, 0.0)], trees=[(400.0, 400.0)],
        battery_ratio=0.8, elapsed_s=100.0, telemetry_age_s=1.0)
    assert result['pass'] is True and result['commands_issued'] is False
    return {'pass': result['pass'], 'commands_issued': False,
            'classification': 'TEST_ONLY fixture values'}


def t_safety_eval_stale_link_fails():
    result = runtime_safety.evaluate(
        fixture_config(), positions={1: (0.0, 0.0)}, waypoints=[(0.0, 0.0)],
        trees=[(400.0, 400.0)], battery_ratio=0.8, elapsed_s=100.0,
        telemetry_age_s=9.0)
    assert result['pass'] is False and result['link_loss']['stale'] is True
    return {'pass': result['pass'], 'link_stale': True}


def t_safety_eval_low_battery_fails():
    result = runtime_safety.evaluate(
        fixture_config(), positions={1: (0.0, 0.0)}, waypoints=[(0.0, 0.0)],
        trees=[(400.0, 400.0)], battery_ratio=0.19, elapsed_s=100.0,
        telemetry_age_s=1.0)
    assert result['pass'] is False and result['battery']['return'] is True
    return {'pass': result['pass'], 'battery_return': True, 'rtl': False}


def t_safety_eval_tree_violation_fails():
    result = runtime_safety.evaluate(
        fixture_config(), positions={1: (0.0, 0.0)}, waypoints=[(0.0, 0.0)],
        trees=[(2.0, 0.0)], battery_ratio=0.8, elapsed_s=100.0,
        telemetry_age_s=1.0)
    assert result['pass'] is False and result['tree_clearance']['pass'] is False
    return {'pass': result['pass'], 'tree_violation': True}


def t_pipeline_safety_gate_wired():
    text = (BASE / 'pipeline.py').read_text()
    for marker in ('r1_survey_integration', 'r1_runtime_safety',
                   'operator safety configuration required', 'safety_config.validate()',
                   'runtime_safety.evaluate', 'APPROVED_SCENARIO_SHA256'):
        assert marker in text
    return {'safety_gate': True, 'scoped_runtime': True}


def t_pipeline_no_hardcoded_fleet():
    text = (BASE / 'pipeline.py').read_text()
    assert 'vehicle_ids=vehicle_ids' in text
    assert 'create_mission("meity_forest_rescue", vehicle_ids=[1, 2, 3, 4])' not in text
    assert 'camera_topics[uav_id]' in text
    return {'manifest_driven': True}


def t_pipeline_no_completion_wiring():
    text = (BASE / 'pipeline.py').read_text()
    assert all(x not in text for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    core = (BASE / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    return {'guarded_completion': False, 'complete_task_disabled': True}


def t_register_status_preserved():
    reg_path = Path('/home/surya/pushpak_native') / 'final_evidence' / 'ss_meity_r1_authorization_tracking_v6.json'
    reg = json.loads(reg_path.read_text())
    assert reg['R1_runtime']['status'] == 'NOT_GRANTED'
    assert reg['G6']['closure'] == 'NOT_CLOSED'
    assert reg['R2'] == 'NOT_AUTHORIZED' and reg['R3'] == 'NOT_AUTHORIZED'
    return {'R1_runtime': 'NOT_GRANTED', 'R2': 'NOT_AUTHORIZED', 'R3': 'NOT_AUTHORIZED'}


def t_protected_files_unchanged():
    expected = {
        Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'):
            '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a',
        Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'):
            '3c563854d64f6e32c450b816e232c7f2f4627e8ab34a2b4589a8230670629f2d',
    }
    return {'hashes': {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in expected}
            if all(hashlib.sha256(p.read_bytes()).hexdigest() == d for p, d in expected.items())
            else expect_error(lambda: (_ for _ in ()).throw(AssertionError('protected mismatch')), 'protected mismatch')}


def t_relay_topology_manifest_names():
    m = adapter.build_manifest()
    positions = {v['name']: (float(i * 10), 0.0) for i, v in enumerate(m['vehicles'])}
    result = relay.build_relay_topology(m, positions, gcs_pose=(40.0, 0.0))
    assert [n['node_id'] for n in result['nodes']] == [v['name'] for v in m['vehicles']]
    assert result['processes_started'] is False and result['sockets_opened'] is False
    return {'nodes': len(result['nodes']), 'max_hop_m': result['max_hop_m']}


def t_relay_hop_violation_detected():
    m = adapter.build_manifest()
    positions = {v['name']: (float(i * 150), 0.0) for i, v in enumerate(m['vehicles'])}
    result = relay.build_relay_topology(m, positions, gcs_pose=(500.0, 0.0))
    assert result['violations']
    return {'violations': len(result['violations']), 'limit_m': 100.0}


def t_relay_no_process_start():
    text = (BASE / 'r1_relay_integration.py').read_text()
    assert all(x not in text for x in ('subprocess', 'socket.socket', 'Popen'))
    return {'relay_process_started': False}


def t_docker_full_mission_config():
    path = BASE / 'deployment/Dockerfile.full_mission'
    assert path.exists()
    text = path.read_text()
    assert 'MISSION_BASE' in text and 'PHYSICAL_ENABLED=false' in text
    assert 'COMMAND_ENABLE=false' in text and 'DRY_RUN=true' in text
    return {'docker_config': path.name}


def t_docker_entrypoint_startup():
    path = BASE / 'deployment/full_mission_entrypoint.sh'
    assert path.exists()
    text = path.read_text()
    for marker in ('--mode live', '--safety-config', '--archive-path', 'setup.bash'):
        assert marker in text
    return {'startup_command_documented': True}


def t_pipeline_continuous_safety_and_archive():
    text = (BASE / 'pipeline.py').read_text()
    for marker in ('def safety_monitor', 'safety_abort.jsonl',
                   'ABORT_ALREADY_LOGGED_BY_SAFETY_MONITOR',
                   '--archive-path', 'PHASE1_ARCHIVE_PATH = args.archive_path'):
        assert marker in text
    return {'continuous_safety': True, 'archive_reference_cli': True}


CASES = [
 ('manifest_vehicle_ids', t_manifest_vehicle_ids),
 ('manifest_camera_topics', t_manifest_camera_topics),
 ('scenario_gcs_pose', t_scenario_gcs_pose),
 ('scenario_hash_constant', t_scenario_hash_constant),
 ('survey_grid_lanes', t_survey_grid_lanes),
 ('survey_four_allocations', t_survey_four_allocations),
 ('survey_revisits', t_survey_revisits),
 ('survey_no_false_coverage', t_survey_no_false_coverage),
 ('safety_config_none_rejected', t_safety_config_none_rejected),
 ('safety_config_missing_value_rejected', t_safety_config_missing_value_rejected),
 ('safety_config_test_only_owner_rejected', t_safety_config_test_only_owner_rejected),
 ('safety_eval_pass_fixture', t_safety_eval_pass_fixture),
 ('safety_eval_stale_link_fails', t_safety_eval_stale_link_fails),
 ('safety_eval_low_battery_fails', t_safety_eval_low_battery_fails),
 ('safety_eval_tree_violation_fails', t_safety_eval_tree_violation_fails),
 ('pipeline_safety_gate_wired', t_pipeline_safety_gate_wired),
 ('pipeline_no_hardcoded_fleet', t_pipeline_no_hardcoded_fleet),
 ('pipeline_no_completion_wiring', t_pipeline_no_completion_wiring),
 ('register_status_preserved', t_register_status_preserved),
 ('protected_files_unchanged', t_protected_files_unchanged),
 ('relay_topology_manifest_names', t_relay_topology_manifest_names),
 ('relay_hop_violation_detected', t_relay_hop_violation_detected),
 ('relay_no_process_start', t_relay_no_process_start),
 ('docker_full_mission_config', t_docker_full_mission_config),
 ('docker_entrypoint_startup', t_docker_entrypoint_startup),
 ('pipeline_continuous_safety_and_archive', t_pipeline_continuous_safety_and_archive),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'fixture safety values are TEST ONLY, not operator decisions',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:180])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
