#!/usr/bin/env python3
"""TEST ONLY offline tests for the R1 execution-evidence adapter."""
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_execution_evidence as ee
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask, TaskStatus

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_execution_evidence')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_r1_execution_evidence_offline_20261126.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('r1-test', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(
        task_id='roi_8', task_type='survey_roi',
        payload={'observations': [{'event_id': 'obs-8'}],
                 'execution_mode': 'BOOKKEEPING_ONLY',
                 'survey_plan': {'executable': False}}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def evidence_file(name, mid='r1-test', uav=1, attempt=1, timestamp=None, **changes):
    path = ROOT / f'{name}.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=uav, attempt=attempt,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_EXECUTOR',
        source_ref=path.name,
        evidence_refs=['TEST_ONLY://trajectory/roi_8'],
        timestamp=timestamp,
        observation_event_ids=['obs-8'])
    if changes:
        payload.update(changes)
        payload['computed_sha256'] = ee.evidence_digest(payload)
        path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                        encoding='utf-8')
    return path, payload


def expect_reject(fn, reason):
    try:
        fn()
    except ee.ExecutionEvidenceError as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def t_valid_completion_evidence():
    engine, mid = engine_with_task()
    path, _ = evidence_file('valid', mid=mid)
    result = ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1)
    task = engine._missions[mid].tasks[0]
    assert result['accepted'] is True and result['used_complete_task'] is False
    assert task.status == TaskStatus.COMPLETED
    assert task.payload['execution_verified'] is True
    assert task.payload['completion_evidence']['computed_sha256']
    assert engine.complete_mission(mid) is True
    return {'classification': 'TEST_ONLY', 'accepted': True,
            'mission_completed': True, 'completion_path': 'complete_task_with_evidence'}


def t_missing_evidence():
    engine, mid = engine_with_task()
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, ROOT / 'does_not_exist.json', expected_mission_id=mid,
            expected_task_id='roi_8', expected_uav_id=1, expected_attempt=1),
        'evidence file unavailable')


def t_altered_evidence_hash():
    engine, mid = engine_with_task()
    path, _ = evidence_file('altered_hash', mid=mid)
    payload = json.loads(path.read_text())
    payload['computed_sha256'] = '0' * 64
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'SHA256 mismatch')


def t_wrong_uav_owner():
    engine, mid = engine_with_task()
    path, _ = evidence_file('wrong_uav', mid=mid, uav=2)
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'uav_id mismatch')


def t_wrong_attempt():
    engine, mid = engine_with_task()
    path, _ = evidence_file('wrong_attempt', mid=mid, attempt=2)
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'attempt mismatch')


def t_wrong_mission():
    engine, mid = engine_with_task()
    path, _ = evidence_file('wrong_mission', mid='other-mission')
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'mission_id mismatch')


def t_invalid_timestamp():
    engine, mid = engine_with_task()
    path, _ = evidence_file('bad_time', mid=mid)
    payload = json.loads(path.read_text())
    payload['timestamp'] = 'not-a-number'
    payload['computed_sha256'] = ee.evidence_digest(payload)
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'timestamp must be numeric')


def t_duplicate_completion():
    engine, mid = engine_with_task()
    path, _ = evidence_file('duplicate', mid=mid)
    first = ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1)
    second = expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'task is not RUNNING')
    assert engine.progress(mid)['completed'] == 1
    return {'first_accepted': first['accepted'], 'duplicate_rejected': True,
            'completed_count': 1}


def t_evidence_file_unavailable():
    engine, mid = engine_with_task()
    return expect_reject(
        lambda: ee.load_execution_evidence(ROOT / 'unavailable.json'),
        'evidence file unavailable')


def t_executor_failure():
    engine, mid = engine_with_task()
    path, _ = evidence_file('executor_failure', mid=mid, result='FAILED',
                            execution_verified=False)
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'executor did not report completion')


def t_replay_of_stale_evidence():
    engine, mid = engine_with_task()
    path, _ = evidence_file('stale', mid=mid, timestamp=time.time() - 1000.0)
    return expect_reject(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1),
        'stale or future')


for name, fn in [
    ('valid_completion_evidence', t_valid_completion_evidence),
    ('missing_evidence', t_missing_evidence),
    ('altered_evidence_hash', t_altered_evidence_hash),
    ('wrong_uav_owner', t_wrong_uav_owner),
    ('wrong_attempt', t_wrong_attempt),
    ('wrong_mission', t_wrong_mission),
    ('invalid_timestamp', t_invalid_timestamp),
    ('duplicate_completion', t_duplicate_completion),
    ('evidence_file_unavailable', t_evidence_file_unavailable),
    ('executor_failure', t_executor_failure),
    ('replay_of_stale_evidence', t_replay_of_stale_evidence),
]:
    check(name, fn)

OUT.write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
