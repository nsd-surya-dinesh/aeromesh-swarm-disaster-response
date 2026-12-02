#!/usr/bin/env python3
"""TEST ONLY official-environment integration corrections. No runtime."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import r1_runtime_manifest as rm
import r1_survey_integration as survey
import r1_relay_integration as relay
import r1_uavsim_lifecycle as lifecycle
import r1_sitl_orchestration as sitl
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_official_env')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_official_env_results.json')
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


def runtime_manifest_fixture(**changes):
    vehicles = []
    for i in range(4):
        sysid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sysid, 'type': 'ardupilot_iris_gimbal',
            'spawn': {'enu': [-606.0, -15.0 + i * 6.0, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}},
                {'kind': 'gps', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gps'}},
                {'kind': 'gimbal.3axis', 'id': 'gimbal_cam'}],
            },
        })
    data = {'world': {'name': 'rescue'},
            'gcs': {'pose_enu': [-615.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
            'roi': {'size_m': [1000, 1000], 'mission_extent_enu': [-500, 500, -500, 500]},
            'vehicles': vehicles}
    data.update(changes)
    return data


def write_manifest(data, name='manifest.json'):
    path = ROOT / name
    path.write_text(json.dumps(data, indent=2), encoding='utf-8')
    return path


def gt_fixture():
    return pipeline.load_ground_truth(
        Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_roi8live_20261125T175746Z'))


def t_runtime_manifest_fields():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    assert len(m['vehicles']) == 4
    assert m['gcs_pose_enu'] == (-615.0, 0.0)
    v = m['vehicles'][0]
    assert v['name'] == 'ardupilot_iris_gimbal_0'
    assert v['sysid'] == 1 and v['spawn_enu'] == (-606.0, -15.0, 0.195)
    assert v['telemetry'] == '127.0.0.1:14650' and v['command'] == '127.0.0.1:14651'
    assert v['camera_topic'].endswith('image_raw') and v['gps_interface'].endswith('/gps')
    assert v['gimbal_interface'] == 'gimbal_cam'
    return {'vehicles': 4, 'spawn': list(v['spawn_enu']), 'gcs': list(m['gcs_pose_enu'])}


def t_runtime_manifest_missing_rejected():
    return expect_error(lambda: rm.load_runtime_manifest(ROOT / 'absent.json'),
                        'runtime manifest unavailable', rm.RuntimeManifestError)


def t_runtime_manifest_extra_out_required():
    data = runtime_manifest_fixture()
    data['vehicles'][0]['endpoints']['extra_out'] = []
    return expect_error(lambda: rm.load_runtime_manifest(write_manifest(data, 'bad_extra.json')),
                        'extra_out missing', rm.RuntimeManifestError)


def t_runtime_manifest_wildcard_rejected():
    data = runtime_manifest_fixture()
    data['vehicles'][1]['endpoints']['mavlink'] = 'udp:0.0.0.0:14660'
    return expect_error(lambda: rm.load_runtime_manifest(write_manifest(data, 'bad_wild.json')),
                        'valid localhost endpoint', rm.RuntimeManifestError)


def t_runtime_manifest_duplicate_sysid_rejected():
    data = runtime_manifest_fixture()
    data['vehicles'][2]['sysid'] = 1
    return expect_error(lambda: rm.load_runtime_manifest(write_manifest(data, 'bad_sysid.json')),
                        'duplicate', rm.RuntimeManifestError)


def t_runtime_manifest_camera_capability_required():
    data = runtime_manifest_fixture()
    data['vehicles'][3]['capabilities']['sensors'] = []
    return expect_error(lambda: rm.load_runtime_manifest(write_manifest(data, 'bad_cam.json')),
                        'camera capability missing', rm.RuntimeManifestError)


def t_load_fleet_fallback():
    m = rm.load_fleet(ROOT / 'definitely_absent.json')
    assert m['runtime_manifest'] is False and len(m['vehicles']) == 4
    assert m['gcs_pose_enu'] == (0.0, 0.0)
    return {'runtime_manifest': False, 'vehicles': 4}


def t_spawn_launch_and_return():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    spawns = {v['sysid']: v['spawn_enu'][:2] for v in m['vehicles']}
    plan = survey.build_survey_plan(m, gt_fixture(), gcs_pose=m['gcs_pose_enu'], spawns=spawns)
    assert plan['return_to_spawn'] is True and plan['rtl'] is False
    assert plan['gcs_pose'] == (-615.0, 0.0)
    assert plan['spawn_points'] == spawns
    for s in plan['allocations']['sorties']:
        assert s['origin_enu'] == spawns[s['uav_id']]
        assert s['rtl'] is False
    return {'gcs': list(plan['gcs_pose']), 'spawns': len(plan['spawn_points'])}


def t_no_forest_centre_rtl():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    spawns = {v['sysid']: v['spawn_enu'][:2] for v in m['vehicles']}
    plan = survey.build_survey_plan(m, gt_fixture(), gcs_pose=m['gcs_pose_enu'], spawns=spawns)
    assert all(plan['spawn_points'][uid] != (0.0, 0.0) for uid in spawns)
    assert plan['rtl'] is False
    return {'rtl': False, 'spawn_not_center': True}


def t_sorties_within_budget_from_spawn():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    spawns = {v['sysid']: v['spawn_enu'][:2] for v in m['vehicles']}
    plan = survey.build_survey_plan(m, gt_fixture(), gcs_pose=m['gcs_pose_enu'], spawns=spawns)
    assert all(s['duration_s'] <= 864.0 + 1e-9 for s in plan['allocations']['sorties'])
    assert all(s['end_s'] <= 2700.0 for s in plan['allocations']['sorties'])
    return {'max_duration': max(s['duration_s'] for s in plan['allocations']['sorties'])}


def t_pipeline_no_static_camera_or_ports():
    text = (BASE / 'pipeline.py').read_text()
    assert 'CAMERA_TOPICS = [' not in text and 'MAVLINK_PORTS = [' not in text
    assert "v.get('camera_topic')" in text and 'telemetry_ports = ' in text
    assert 'runtime_manifest.load_fleet()' in text
    return {'static_camera_topics': False, 'static_ports': False}


def t_endpoint_port_parser():
    assert pipeline.endpoint_port('udp:127.0.0.1:14650') == 14650
    return expect_error(lambda: pipeline.endpoint_port('0.0.0.0:14550'),
                        'not a localhost endpoint', ValueError)


def t_relay_uses_manifest_extra_out():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    pos = {v['name']: v['spawn_enu'][:2] for v in m['vehicles']}
    result = relay.build_relay_topology(m, pos, gcs_pose=m['gcs_pose_enu'])
    assert [n['port'] for n in result['nodes']] == [14651, 14661, 14671, 14681]
    assert all(n['endpoint_source'] == 'manifest extra_out' for n in result['nodes'])
    assert all(n['port'] != 49300 for n in result['nodes'])
    return {'ports': [n['port'] for n in result['nodes']]}


def t_relay_fallback_without_extra_out():
    m = {'vehicles': [{'name': f'uav{i}', 'sysid': i} for i in range(1, 5)]}
    pos = {f'uav{i}': (0.0, 0.0) for i in range(1, 5)}
    result = relay.build_relay_topology(m, pos, gcs_pose=(0.0, 0.0))
    assert all(n['port'] >= 49300 for n in result['nodes'])
    return {'fallback_ports': [n['port'] for n in result['nodes']]}


def t_lifecycle_default_disabled():
    return expect_error(lambda: lifecycle.up(str(lifecycle.SCENARIO), team='team'),
                        'uavsim lifecycle wrappers disabled', lifecycle.LifecycleError)


def t_lifecycle_commands():
    assert lifecycle.plan_cmd() == [str(lifecycle.UAVSIM_CLI), 'plan', str(lifecycle.SCENARIO)]
    cmd = lifecycle.up_cmd(str(lifecycle.SCENARIO), team='team', seed=17)
    assert cmd == [str(lifecycle.UAVSIM_CLI), 'up', str(lifecycle.SCENARIO),
                   '--team', 'team', '--seed', '17']
    assert lifecycle.down_cmd() == [str(lifecycle.UAVSIM_CLI), 'down', str(lifecycle.SCENARIO)]
    assert lifecycle.review_cmd() == [str(lifecycle.UAVSIM_CLI), 'review']
    return {'up_cmd': cmd}


def t_lifecycle_scenario_hash():
    result = lifecycle.validate_scenario()
    assert result['sha256'] == lifecycle.SCENARIO_SHA256
    return {'sha256': result['sha256']}


def t_lifecycle_no_subprocess_when_disabled():
    original = subprocess.run
    subprocess.run = lambda *a, **k: (_ for _ in ()).throw(AssertionError('subprocess called'))
    try:
        return expect_error(lambda: lifecycle.plan(), 'disabled', lifecycle.LifecycleError)
    finally:
        subprocess.run = original


def t_orchestration_default_disabled():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    return expect_error(lambda: sitl.launch(m, ROOT / 'evidence'),
                        'orchestration disabled', sitl.SITLOrchestrationError)


def t_orchestration_four_configs():
    path = write_manifest(runtime_manifest_fixture())
    m = rm.load_runtime_manifest(path)
    configs = sitl.build_instance_configs(m, ROOT / 'evidence')
    assert len(configs) == 4
    assert [c['sysid'] for c in configs] == [1, 2, 3, 4]
    assert [c['instance'] for c in configs] == [0, 1, 2, 3]
    assert all(c['rtl'] is False for c in configs)
    assert all(c['camera_topic'].endswith('image_raw') for c in configs)
    return {'instances': len(configs), 'sysids': [c['sysid'] for c in configs]}


def t_orchestration_no_process_calls():
    text = (BASE / 'r1_sitl_orchestration.py').read_text()
    assert 'Popen' not in text and 'subprocess.run' not in text
    return {'process_calls': False}


def t_safety_fences():
    core = (BASE / 'mission_core.py').read_text()
    pipe = (BASE / 'pipeline.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    assert all(x not in pipe for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    return {'complete_task_disabled': True, 'guarded_completion': False}


def t_organizer_files_unchanged():
    expected = {
        Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'):
            '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a',
        Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'):
            '3c563854d64f6e32c450b816e232c7f2f4627e8ab34a2b4589a8230670629f2d',
    }
    for p, d in expected.items():
        assert hashlib.sha256(p.read_bytes()).hexdigest() == d
    return {'unchanged': True}


CASES = [
 ('runtime_manifest_fields', t_runtime_manifest_fields),
 ('runtime_manifest_missing_rejected', t_runtime_manifest_missing_rejected),
 ('runtime_manifest_extra_out_required', t_runtime_manifest_extra_out_required),
 ('runtime_manifest_wildcard_rejected', t_runtime_manifest_wildcard_rejected),
 ('runtime_manifest_duplicate_sysid_rejected', t_runtime_manifest_duplicate_sysid_rejected),
 ('runtime_manifest_camera_capability_required', t_runtime_manifest_camera_capability_required),
 ('load_fleet_fallback', t_load_fleet_fallback),
 ('spawn_launch_and_return', t_spawn_launch_and_return),
 ('no_forest_centre_rtl', t_no_forest_centre_rtl),
 ('sorties_within_budget_from_spawn', t_sorties_within_budget_from_spawn),
 ('pipeline_no_static_camera_or_ports', t_pipeline_no_static_camera_or_ports),
 ('endpoint_port_parser', t_endpoint_port_parser),
 ('relay_uses_manifest_extra_out', t_relay_uses_manifest_extra_out),
 ('relay_fallback_without_extra_out', t_relay_fallback_without_extra_out),
 ('lifecycle_default_disabled', t_lifecycle_default_disabled),
 ('lifecycle_commands', t_lifecycle_commands),
 ('lifecycle_scenario_hash', t_lifecycle_scenario_hash),
 ('lifecycle_no_subprocess_when_disabled', t_lifecycle_no_subprocess_when_disabled),
 ('orchestration_default_disabled', t_orchestration_default_disabled),
 ('orchestration_four_configs', t_orchestration_four_configs),
 ('orchestration_no_process_calls', t_orchestration_no_process_calls),
 ('safety_fences', t_safety_fences),
 ('organizer_files_unchanged', t_organizer_files_unchanged),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:180])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
