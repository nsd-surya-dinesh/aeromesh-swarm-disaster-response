#!/usr/bin/env python3
"""Offline fail-closed mission evidence, retry and ownership tests."""
import copy
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mission_core as mc
from core.mission.models import MissionTask, TaskStatus

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z/genuine_detection')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_mission_safety_offline_20261126_r2_blocker_closure')
OUT.mkdir(parents=True, exist_ok=True)
results = []


def check(name, fn):
    try:
        detail = fn()
        results.append((name, 'PASS', detail or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def engine_with_task():
    engine = mc.GuardedMissionExecutionEngine()
    mid = engine.create_mission('safety', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(task_id='roi_8', task_type='survey_roi',
                                     payload={'observations': [{'event_id': 'obs-8'}]}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def evidence(task_id='roi_8', owner=1, attempt=1):
    return {'result': 'COMPLETED', 'execution_verified': True,
            'source': 'OFFLINE_EXECUTION_FIXTURE', 'timestamp': time.time(),
            'evidence_refs': ['fixture://trajectory/roi_8']}


def t_unguarded_completion_rejected():
    engine, mid = engine_with_task()
    assert engine.complete_task(mid, 'roi_8') is False
    assert engine._missions[mid].tasks[0].status == TaskStatus.RUNNING
    empty = engine.create_mission('empty', vehicle_ids=[1]).mission_id
    assert engine.validate_mission(empty) and engine.start_mission(empty)
    assert engine.complete_mission(empty) is False
    return {'unguarded_task': False, 'zero_task_mission': False}


def t_guarded_completion_and_idempotence():
    engine, mid = engine_with_task()
    ev = evidence()
    assert engine.complete_task_with_evidence(mid, 'roi_8', 1, 1, ev) is True
    assert engine.complete_task_with_evidence(mid, 'roi_8', 1, 1, ev) is True
    assert engine.progress(mid)['completed'] == 1
    assert engine.complete_task_with_evidence(mid, 'roi_8', 1, 1,
                                               dict(ev, source='OTHER')) is False
    assert engine.complete_mission(mid) is True
    return {'completed': 1, 'duplicate_completion_count': 1,
            'mission_completed': True}


def t_owner_attempt_and_reassignment_fencing():
    engine, mid = engine_with_task()
    assert engine.complete_task_with_evidence(mid, 'roi_8', 2, 1, evidence()) is False
    failure = {'source': 'OFFLINE_FAILURE_FIXTURE', 'reason': 'heartbeat_lost'}
    out = mc.reassign_task(engine, mid, 'roi_8', 2, 'uav1_failed',
                           failure_evidence=failure)
    assert out['status'] == 'REASSIGNED' and out['to_attempt'] == 2
    assert engine.complete_task_with_evidence(mid, 'roi_8', 1, 1, evidence()) is False
    assert engine.start_task(mid, 'roi_8', expected_attempt=2) is True
    assert engine.complete_task_with_evidence(mid, 'roi_8', 2, 2, evidence()) is True
    assert mc.reassign_task(engine, mid, 'roi_8', 3, 'late_failure',
                            failure_evidence=failure)['reason'] == 'completed_task_cannot_be_reassigned'
    return {'old_owner_rejected': True, 'new_owner_accepted': True,
            'completed_reassignment_rejected': True}


def t_one_active_task_per_uav():
    engine = mc.GuardedMissionExecutionEngine()
    mid = engine.create_mission('sequence', vehicle_ids=[1, 2]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    for task_id in ('roi_1', 'roi_2'):
        engine.add_task(mid, MissionTask(task_id=task_id, task_type='survey_roi',
                                         payload={'observations': [{'event_id': task_id}]}))
        assert engine.assign_task(mid, task_id, 1)
    assert engine.start_task(mid, 'roi_1')
    assert engine.start_task(mid, 'roi_2') is False
    assert engine._missions[mid].tasks[1].status == TaskStatus.ASSIGNED
    return {'one_running_per_uav': True}


def t_strict_genuine_evidence():
    obs = json.loads((BASE / 'genuine_observation_roi_8.json').read_text())
    obs['original_image'].update({'encoding': 'rgb8', 'width': 640, 'height': 480,
                                  'path': str(BASE / 'original_frame.raw')})
    obs['capture_wall_time'] = time.time()
    obs['detector_parameters'] = {'dictionary': 'DICT_4X4_50'}
    valid, reason = mc.validate_observation(obs, {8: 0.0}, sim_now=112.0,
                                            aruco_to_roi={8: 'roi_8'},
                                            strict_evidence=True)
    assert valid, reason
    mutations = []
    for key in ('gps', 'original_image', 'source_provenance', 'detector_parameters'):
        bad = copy.deepcopy(obs)
        bad.pop(key, None)
        ok, why = mc.validate_observation(bad, {8: 0.0}, sim_now=112.0,
                                          aruco_to_roi={8: 'roi_8'}, strict_evidence=True)
        assert not ok, key
        mutations.append(why)
    ok, why = mc.validate_observation(obs, {8: 0.0}, sim_now=None,
                                      aruco_to_roi={8: 'roi_8'}, strict_evidence=True)
    assert not ok and why == 'missing_sim_now'
    bad = copy.deepcopy(obs)
    bad['detection_confidence'] = float('nan')
    ok, why = mc.validate_observation(bad, {8: 0.0}, sim_now=112.0,
                                      aruco_to_roi={8: 'roi_8'}, strict_evidence=True)
    assert not ok and why == 'invalid_confidence'
    return {'valid_genuine': True, 'rejected_variants': len(mutations) + 2}


def t_assignment_retry_and_plan():
    gt = {'gcs': {'pose_enu': [-615, 0, 0]},
          'rois': [{'id': 'roi_0', 'marker': {'aruco_id': 0},
                    'enu': [100, 100], 'appear_s': 0.0}]}
    now = time.time()
    pos = {1: (0, 0, 0), 2: (5, 5, 0), 3: (10, 10, 0), 4: (15, 15, 0)}
    bat = {i: (0.9, now) for i in range(1, 5)}
    allow = [False]
    engine = mc.GuardedMissionExecutionEngine(vehicle_validator=lambda uid: allow[0])
    mid = engine.create_mission('retry', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    aruco_to_roi, activation = mc.roi_identity_map(gt)
    event = {'event_id': 'fixture-0', 'association_status': 'ASSOCIATED',
             'validation_status': 'VALID', 'raw_observation_sha256': 'a' * 64,
             'aruco_id': 0, 'simulation_time_s': 20.0}
    ms, _ = mc.build_mission_state(gt, pos, bat, now=now)
    first = mc.cbba_consume(ms, [event], aruco_to_roi, engine, mid, activation,
                            battery_store=bat, now=now, sim_now=20.0)
    assert first['consumed'] and not first['consumed'][0]['accepted']
    assert engine._missions[mid].tasks[0].status == TaskStatus.READY
    allow[0] = True
    event2 = dict(event, event_id='fixture-1', simulation_time_s=21.0)
    ms, _ = mc.build_mission_state(gt, pos, bat, now=now)
    second = mc.cbba_consume(ms, [event2], aruco_to_roi, engine, mid, activation,
                             battery_store=bat, now=now, sim_now=21.0)
    assert second['consumed'][0]['action'] == 'ASSIGN_RETRIED', second
    task = engine._missions[mid].tasks[0]
    assert task.status == TaskStatus.ASSIGNED and task.payload['attempt'] == 1
    assert task.payload['survey_plan']['executable'] is False
    assert task.payload['execution_mode'] == 'BOOKKEEPING_ONLY'
    return {'assignment_retry': True, 'survey_plan_bookkeeping_only': True}


for name, fn in [
    ('unguarded_completion_rejected', t_unguarded_completion_rejected),
    ('guarded_completion_and_idempotence', t_guarded_completion_and_idempotence),
    ('owner_attempt_and_reassignment_fencing', t_owner_attempt_and_reassignment_fencing),
    ('one_active_task_per_uav', t_one_active_task_per_uav),
    ('strict_genuine_evidence', t_strict_genuine_evidence),
    ('assignment_retry_and_plan', t_assignment_retry_and_plan),
]:
    check(name, fn)

(OUT / 'result.json').write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
    for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
