#!/usr/bin/env python3
"""TEST ONLY: genuine executor integration boundary tests.

No simulation, no MAVLink, no ground truth, no organizer approval is claimed.
All evidence records here are offline fixtures.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tarfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(ROOT / 'uavsim'))

import r1_executor_boundary as boundary
import r1_pipeline_integration as integration
import r1_execution_evidence as ee
import r1_participant_mission_runtime as mission
import pipeline
import run_offline_regressions as runner
import sim_command_bridge as bridge
import ss_world_geometry as wg
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

TMP = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_task1_boundary')
TMP.mkdir(parents=True, exist_ok=True)
OUT = ROOT / 'final_evidence/task1_executor_boundary_offline_results.json'
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect(fn, reason, exc=Exception):
    try:
        fn()
    except exc as error:
        assert reason in str(error), (reason, str(error))
        return {'rejected': True, 'reason': str(error)}
    raise AssertionError(f'{reason} not rejected')


def fleet():
    vehicles = []
    for i in range(4):
        vehicles.append({'name': f'uav{i+1}', 'sysid': i+1,
                         'telemetry': f'udp:127.0.0.1:{14650+10*i}',
                         'command': f'127.0.0.1:{14651+10*i}',
                         'spawn_enu': [-600.0, float(i*6), 0.0],
                         'camera_topic': f'/uav{i+1}/camera'})
    return {'runtime_manifest': True, 'vehicles': vehicles, 'gcs_pose_enu': (-615.0, 0.0)}


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('task1-boundary', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(task_id='roi_8', task_type='survey_roi',
                                     payload={'aruco_id': 8, 'roi_id': 'roi_8'}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def snapshot(mid):
    geometry = wg.WorldGeometry()
    return wg.make_immutable_snapshot(geometry, mission_id=mid, attempt=1,
                                      source_hash='a'*64).record()


def approval():
    return {'approval_id': 'TASK1_OFFLINE_APPROVAL', 'scope': 'R1_SIMULATION_ONLY',
            'gates': {f'G{i}': True for i in range(1, 13)},
            'verifier_id': 'OFFLINE_VERIFIER', 'retention_root': str(TMP),
            'timestamp_source': 'WALL_TIME', 'expiry_utc': '2099-01-01T00:00:00Z'}


def context(root):
    return {'approval': approval(), 'approved_retention_root': str(root)}


def write_v2(case, mid, snap, *, status='VERIFIED', verifier='OFFLINE_VERIFIER',
             task_id='roi_8', uav_id=1, attempt=1, completed_at=None, **changes):
    root = TMP / case
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'evidence.json'
    stamp = time.time() if completed_at is None else float(completed_at)
    params = {'mission_id': mid, 'task_id': task_id, 'uav_id': uav_id, 'attempt': attempt,
              'executor_id': 'OFFLINE_EXECUTOR', 'executor_version': 'OFFLINE_V0',
              'producer_id': 'OFFLINE_PRODUCER', 'verifier_id': verifier,
              'verifier_status': status, 'roi_id': 'roi_8',
              'started_at': stamp - 1.0, 'completed_at': stamp,
              'timestamp_source': 'WALL_TIME', 'clock_domain': 'WALL_TIME',
              'raw_camera_refs': ['OFFLINE://raw/roi_8'],
              'roi_detection_refs': ['OFFLINE://roi/roi_8'], 'gps_refs': [],
              'evidence_file_path': str(path), 'retention_root': str(root),
              'geometry_snapshot': dict(snap),
              'classification': ee.V2_PRODUCTION_CLASSIFICATION,
              'coverage': {'covered_cells': 4, 'total_cells': 4,
                           'unvisited_cells': 0, 'claimed_complete_coverage': False}}
    params.update(changes)
    record = ee.create_v2_evidence_file(path, **params)
    return path, record, snap


def call_complete(engine, mid, snap, path, root, *, now=None, identity=None,
                  enabled=True, max_age_s=300.0):
    if enabled:
        os.environ[boundary.OPTIN_ENV] = '1'
    else:
        os.environ.pop(boundary.OPTIN_ENV, None)
    return boundary.complete_verified_task(
        engine, context=context(root), validated_fleet=identity or fleet(),
        executed_fleet=fleet(), evidence_dir=root, evidence_path=path,
        mission_id=mid,
        task_id='roi_8', uav_id=1, attempt=1, geometry_snapshot=snap,
        now=now, max_age_s=max_age_s)


def make_archive(name, *, tamper=False, include_truth=True):
    folder = TMP / ('archive_' + name)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'metadata.yaml').write_text('duration_s: 1\n')
    (folder / 'run_info.json').write_text(json.dumps(
        {'ended_utc': '2026-11-29T00:00:00Z', 'fleet': [{'sysid': i} for i in range(1, 5)]}))
    data = b'pose sample bytes'
    (folder / 'poses.bin').write_bytes(data)
    sums = hashlib.sha256(data).hexdigest() + '  poses.bin\n'
    if include_truth:
        (folder / ('truth' + '.json')).write_text('NOT REAL TRUTH')
    (folder / 'SHA256SUMS').write_text(sums)
    if tamper:
        (folder / 'poses.bin').write_bytes(b'tampered')
    archive = TMP / (name + '.tar.gz')
    with tarfile.open(archive, 'w:gz') as tf:
        tf.add(folder / 'metadata.yaml', arcname='bag/metadata.yaml')
        tf.add(folder / 'run_info.json', arcname='run_info.json')
        tf.add(folder / 'poses.bin', arcname='poses.bin')
        tf.add(folder / 'SHA256SUMS', arcname='SHA256SUMS')
        if include_truth:
            tf.add(folder / ('truth' + '.json'), arcname='ground_truth' + '.json')
    return archive


# --- tests -------------------------------------------------------------------
def t_default_disabled():
    os.environ.pop(boundary.OPTIN_ENV, None)
    engine, mid = engine_with_task()
    result = boundary.maybe_complete(
        engine, context=context(TMP), validated_fleet=fleet(), executed_fleet=fleet(),
        evidence_dir=TMP, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1)
    assert result['status'] == 'DISABLED' and result['completed'] is False
    assert engine._missions[mid].tasks[0].status.value == 'running'
    return {'status': 'DISABLED', 'task_still_running': True}


def t_fleet_identity_exact():
    first = boundary.canonical_fleet_identity(fleet())
    second = boundary.canonical_fleet_identity(fleet())
    assert first['sha256'] == second['sha256'] and first['sysids'] == [1, 2, 3, 4]
    return {'fleet_sha256': first['sha256']}


def t_fleet_mismatch_rejected():
    bad = fleet()
    bad['vehicles'][2]['telemetry'] = 'udp:127.0.0.1:19999'
    return expect(lambda: boundary.validate_fleet_identity(bad, fleet()),
                  'fleet identity mismatch', boundary.BoundaryError)


def t_placeholder_truth_rejected():
    return expect(lambda: mission.DetectionDerivedTruth(2).validate_genuine(),
                  'placeholder detection truth rejected', mission.MissionRuntimeError)


def t_placeholder_from_detections_rejected():
    records = [{'id': 'roi_0', 'enu': [0.0, 0.0], 'appear_s': 0.0,
                'marker': {'aruco_id': 0}}]
    return expect(lambda: mission.DetectionDerivedTruth.from_detections(records),
                  'placeholder detection truth rejected', mission.MissionRuntimeError)


def t_genuine_truth_accepted():
    records = [{'id': 'roi_0', 'enu': [3.0, 4.0], 'appear_s': 2.5,
                'marker': {'aruco_id': 0}}]
    truth = mission.DetectionDerivedTruth.from_detections(records)
    truth.validate_genuine()
    assert truth.as_dict()['rois'][0]['enu'] == [3.0, 4.0]
    return {'genuine': True}


def t_evidence_missing_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    root = TMP / 'missing_case'
    root.mkdir(parents=True, exist_ok=True)
    os.environ[boundary.OPTIN_ENV] = '1'
    result = boundary.maybe_complete(
        engine, context=context(root), validated_fleet=fleet(), executed_fleet=fleet(),
        evidence_dir=root, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        geometry_snapshot=snap)
    assert result['status'] == 'REJECTED' and result['completed'] is False
    return {'rejected': True, 'reason': result['reason']}


def t_evidence_forged_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('forged', mid, snap)
    record = json.loads(path.read_text())
    record['canonical_sha256'] = 'f' * 64
    path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n')
    root = path.parent
    return expect(lambda: call_complete(engine, mid, snap, path, root),
                  'SHA256 mismatch', Exception)


def t_evidence_stale_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('stale', mid, snap, completed_at=time.time() - 1000)
    root = path.parent
    return expect(lambda: call_complete(engine, mid, snap, path, root,
                                        max_age_s=30.0),
                  'stale', Exception)


def t_evidence_identity_mismatch_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('mismatch', mid, snap, task_id='wrong_task')
    root = path.parent
    return expect(lambda: call_complete(engine, mid, snap, path, root),
                  'mismatch', Exception)


def t_pending_verifier_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('pending', mid, snap, status='PENDING')
    root = path.parent
    return expect(lambda: call_complete(engine, mid, snap, path, root),
                  'verifier status', Exception)


def t_test_only_verifier_rejected():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('testverifier', mid, snap, verifier='TEST_ONLY_VERIFIER')
    root = path.parent
    return expect(lambda: call_complete(engine, mid, snap, path, root),
                  'verifier unavailable', Exception)


def t_completion_success():
    engine, mid = engine_with_task()
    snap = snapshot(mid)
    path, _, _ = write_v2('success', mid, snap)
    result = call_complete(engine, mid, snap, path, path.parent)
    assert result['status'] == 'COMPLETED' and result['completed'] is True
    assert result['panel']['task_execution_verified'] is True
    assert result['used_complete_task'] is False
    task = engine._missions[mid].tasks[0]
    assert task.status.value == 'completed' and task.payload['execution_verified'] is True
    return {'status': 'COMPLETED', 'path': result['completion_path'] if 'completion_path' in result
            else 'complete_task_with_evidence', 'evidence_sha256': result['evidence_sha256']}


def t_complete_task_still_disabled():
    engine, mid = engine_with_task()
    assert engine.complete_task(mid, 'roi_8') is False
    assert 'reason="execution_evidence_required"' in (
        ROOT / 'ss_diagnostics/ss_meity_mission/mission_core.py').read_text()
    return {'complete_task': False}


def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


def t_pipeline_wiring_without_forbidden_markers():
    text = (BASE / 'pipeline.py').read_text()
    assert 'executor_boundary.maybe_complete' in text
    assert "extra['fleet'] = fleet" in text
    assert "extra['executor_context'] = executor_context" in text
    for forbidden in ('complete_task_with_evidence', 'r1_execution_evidence',
                      'complete_task_from_execution_evidence', 'class SurveyExecutor'):
        assert forbidden not in text, forbidden
    return {'step8_wired': True, 'production_fences_preserved': True}


def t_run_mission_plumbing():
    import ast
    import inspect

    text = (BASE / 'r1_participant_mission_runtime.py').read_text()
    assert 'executor_context: dict | None = None' in text
    assert "from_detections(r1_plan.get('detections')" in text
    assert 'validate_genuine()' in text
    assert 'run_via_swarm_manager(plan, components' in text
    assert 'unsupported legacy execution' in text

    tree = ast.parse(inspect.getsource(mission.run_mission))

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
    manager_calls = []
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
        if isinstance(node, ast.Call):
            name = dotted(node.func)
            if name.endswith('run_live'):
                run_live_calls.append(name)
            if name == 'run_via_swarm_manager':
                manager_calls.append(name)
    assert not writes, writes
    assert not run_live_calls, run_live_calls
    assert manager_calls, 'no manager delegation'
    return {'manager_delegation': True, 'flag_writes': [], 'direct_run_live': False,
            'placeholder_rejected': True}


def t_replay_structured_validation():
    archive = make_archive('valid', include_truth=True)
    result = mission.verify_replay(archive, fleet=fleet())
    assert result['replay_evidence_valid'] is True
    assert result['checksums_verified'] >= 1 and result['ground_truth_read'] is False
    assert result['fleet_sysids'] == [1, 2, 3, 4]
    return {'checksums_verified': result['checksums_verified']}


def t_replay_checksum_mismatch_rejected():
    archive = make_archive('tampered', tamper=True)
    return expect(lambda: mission.verify_replay(archive), 'checksum mismatch',
                  mission.MissionRuntimeError)


def t_runner_includes_boundary_suite():
    names = [name for name, _ in runner.TESTS]
    assert 'r1_executor_boundary' in names
    assert runner.EXPECTED_CHECKS['r1_executor_boundary'] == 20
    return {'suite_count': len(names)}


CASES = [
 ('default_disabled', t_default_disabled),
 ('fleet_identity_exact', t_fleet_identity_exact),
 ('fleet_mismatch_rejected', t_fleet_mismatch_rejected),
 ('placeholder_truth_rejected', t_placeholder_truth_rejected),
 ('placeholder_from_detections_rejected', t_placeholder_from_detections_rejected),
 ('genuine_truth_accepted', t_genuine_truth_accepted),
 ('evidence_missing_rejected', t_evidence_missing_rejected),
 ('evidence_forged_rejected', t_evidence_forged_rejected),
 ('evidence_stale_rejected', t_evidence_stale_rejected),
 ('evidence_identity_mismatch_rejected', t_evidence_identity_mismatch_rejected),
 ('pending_verifier_rejected', t_pending_verifier_rejected),
 ('test_only_verifier_rejected', t_test_only_verifier_rejected),
 ('completion_success', t_completion_success),
 ('complete_task_still_disabled', t_complete_task_still_disabled),
 ('physical_safety_unchanged', t_physical_safety_unchanged),
 ('pipeline_wiring_without_forbidden_markers', t_pipeline_wiring_without_forbidden_markers),
 ('run_mission_plumbing', t_run_mission_plumbing),
 ('replay_structured_validation', t_replay_structured_validation),
 ('replay_checksum_mismatch_rejected', t_replay_checksum_mismatch_rejected),
 ('runner_includes_boundary_suite', t_runner_includes_boundary_suite),
]

for name, fn in CASES:
    check(name, fn)
os.environ.pop(boundary.OPTIN_ENV, None)
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS),
                                       'passed': sum(1 for r in RESULTS if r['status'] == 'PASS'),
                                       'failed': sum(1 for r in RESULTS if r['status'] == 'FAIL')}},
                          indent=2, sort_keys=True))
for item in RESULTS:
    print(item['status'], item['name'], str(item['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', sum(1 for r in RESULTS if r['status'] == 'PASS'),
      'FAIL', sum(1 for r in RESULTS if r['status'] == 'FAIL'))
if any(item['status'] != 'PASS' for item in RESULTS):
    raise SystemExit(1)
