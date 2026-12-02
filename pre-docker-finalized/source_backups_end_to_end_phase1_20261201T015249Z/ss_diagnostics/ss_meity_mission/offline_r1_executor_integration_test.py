#!/usr/bin/env python3
"""TEST ONLY contract and negative tests for R1 executor evidence integration.

Nothing in this suite represents genuine task execution. Every evidence record
is produced by a TEST ONLY fixture through the existing opt-in adapter helper.
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_execution_evidence as ee
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask, TaskStatus

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_executor_integration')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_r1_executor_integration_offline_20261126.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
results = []

CONTRACT_FIELDS = (
    'schema', 'mission_id', 'task_id', 'uav_id', 'attempt', 'executor_id',
    'source', 'source_ref', 'result', 'execution_verified', 'timestamp',
    'clock_domain', 'evidence_refs', 'computed_sha256',
)


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('r1-executor-contract', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(
        task_id='roi_8', task_type='survey_roi',
        payload={'observations': [{'event_id': 'obs-8'}],
                 'execution_mode': 'BOOKKEEPING_ONLY',
                 'survey_plan': {'executable': False}}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def evidence_file(name, mid, *, uav=1, attempt=1, timestamp=None,
                  executor='TEST_ONLY_EXECUTOR', source='TEST_ONLY_EXECUTOR',
                  ref=None, **changes):
    path = ROOT / f'{name}.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=uav, attempt=attempt,
        executor_id=executor, source=source, source_ref=ref or path.name,
        evidence_refs=['TEST_ONLY://trajectory/roi_8'], timestamp=timestamp,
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
        return {'rejected': True, 'reason': str(exc), 'classification': 'TEST_ONLY'}
    raise AssertionError(f'{reason} was not rejected')


def complete(engine, path, mid):
    return ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1)


def t_producer_contract():
    engine, mid = engine_with_task()
    path, payload = evidence_file('contract', mid)
    for field in CONTRACT_FIELDS:
        assert field in payload, field
    assert payload['schema'] == ee.SCHEMA
    assert payload['result'] == 'COMPLETED'
    assert payload['execution_verified'] is True
    assert payload['computed_sha256'] == ee.evidence_digest(payload)
    verification = ee.verify_execution_evidence(
        payload, path=path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1)
    assert verification['status'] == 'PASS'
    return {'classification': 'TEST_ONLY', 'contract_fields': list(CONTRACT_FIELDS),
            'verification': 'PASS', 'genuine_executor_claimed': False,
            'note': 'schema contract verified; no genuine executor identity supplied'}


def t_valid_pipeline_connection():
    engine, mid = engine_with_task()
    path, _ = evidence_file('connection', mid)
    result = complete(engine, path, mid)
    task = engine._missions[mid].tasks[0]
    assert result['accepted'] is True
    assert result['completion_path'] == 'complete_task_with_evidence'
    assert result['used_complete_task'] is False
    assert task.status == TaskStatus.COMPLETED
    assert engine.complete_mission(mid) is True
    pipeline = (SOURCE / 'pipeline.py').read_text()
    assert 'complete_task_from_execution_evidence' not in pipeline
    assert 'r1_execution_evidence' not in pipeline
    return {'classification': 'TEST_ONLY', 'accepted': True,
            'completion_path': 'complete_task_with_evidence',
            'live_pipeline_wired': False,
            'note': 'guarded call-site pattern verified in TEST ONLY harness only'}


def t_missing_executor():
    engine, mid = engine_with_task()
    path, _ = evidence_file('missing_executor', mid, executor='')
    rejected = expect_reject(lambda: complete(engine, path, mid), 'executor_id missing')
    forbidden = ('class SurveyExecutor', 'class TaskExecutor',
                 'execute_survey', 'emit_completion_evidence')
    production = '\n'.join(
        p.read_text() for p in SOURCE.glob('*.py')
        if not p.name.startswith('offline_') and not p.name.startswith('r1_'))
    for marker in forbidden:
        assert marker not in production, marker
    return {**rejected, 'production_executor_found': False}


def t_missing_evidence_file():
    engine, mid = engine_with_task()
    return expect_reject(lambda: complete(engine, ROOT / 'absent.json', mid),
                         'evidence file unavailable')


def t_invalid_evidence_hash():
    engine, mid = engine_with_task()
    path, _ = evidence_file('bad_hash', mid)
    payload = json.loads(path.read_text())
    payload['computed_sha256'] = '0' * 64
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    return expect_reject(lambda: complete(engine, path, mid), 'SHA256 mismatch')


def t_wrong_task_or_mission():
    engine, mid = engine_with_task()
    bad_task, _ = evidence_file('bad_task', mid)
    payload = json.loads(bad_task.read_text())
    payload['task_id'] = 'other_task'
    payload['computed_sha256'] = ee.evidence_digest(payload)
    bad_task.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                        encoding='utf-8')
    a = expect_reject(lambda: complete(engine, bad_task, mid), 'task_id mismatch')
    bad_mission, _ = evidence_file('bad_mission', mid)
    payload = json.loads(bad_mission.read_text())
    payload['mission_id'] = 'other-mission'
    payload['computed_sha256'] = ee.evidence_digest(payload)
    bad_mission.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                           encoding='utf-8')
    b = expect_reject(lambda: complete(engine, bad_mission, mid), 'mission_id mismatch')
    return {'task_mismatch_rejected': True, 'mission_mismatch_rejected': True,
            'classification': 'TEST_ONLY', 'detail': [a, b]}


def t_wrong_uav_owner():
    engine, mid = engine_with_task()
    path, _ = evidence_file('bad_owner', mid, uav=2)
    return expect_reject(lambda: complete(engine, path, mid), 'uav_id mismatch')


def t_wrong_attempt():
    engine, mid = engine_with_task()
    path, _ = evidence_file('bad_attempt', mid, attempt=2)
    return expect_reject(lambda: complete(engine, path, mid), 'attempt mismatch')


def t_stale_evidence():
    engine, mid = engine_with_task()
    path, _ = evidence_file('stale', mid, timestamp=time.time() - 1000.0)
    return expect_reject(lambda: complete(engine, path, mid), 'stale or future')


def t_duplicate_completion():
    engine, mid = engine_with_task()
    path, _ = evidence_file('duplicate', mid)
    first = complete(engine, path, mid)
    second = expect_reject(lambda: complete(engine, path, mid), 'task is not RUNNING')
    assert engine.progress(mid)['completed'] == 1
    return {'first_accepted': first['accepted'], 'duplicate_rejected': True,
            'completed_count': 1, 'classification': 'TEST_ONLY'}


def t_executor_failure():
    engine, mid = engine_with_task()
    path, _ = evidence_file('failed', mid, result='FAILED', execution_verified=False)
    return expect_reject(lambda: complete(engine, path, mid),
                         'executor did not report completion')


def t_evidence_retention_failure():
    engine, mid = engine_with_task()
    path, payload = evidence_file('retention', mid)
    tampered = dict(payload)
    tampered['executor_id'] = 'TAMPERED_EXECUTOR'
    tampered['computed_sha256'] = ee.evidence_digest(tampered)
    path.write_text(json.dumps(tampered, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    a = expect_reject(lambda: ee.verify_execution_evidence(
        payload, path=path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1), 'loaded evidence differs from retained file')
    path.unlink()
    b = expect_reject(lambda: ee.verify_execution_evidence(
        payload, path=path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1), 'evidence file unavailable')
    return {'retained_file_tamper_rejected': True, 'retained_file_missing_rejected': True,
            'classification': 'TEST_ONLY'}


for name, fn in [
    ('genuine_evidence_producer_contract', t_producer_contract),
    ('valid_pipeline_connection', t_valid_pipeline_connection),
    ('missing_executor', t_missing_executor),
    ('missing_evidence_file', t_missing_evidence_file),
    ('invalid_evidence_hash', t_invalid_evidence_hash),
    ('wrong_task_or_mission', t_wrong_task_or_mission),
    ('wrong_uav_owner', t_wrong_uav_owner),
    ('wrong_attempt', t_wrong_attempt),
    ('stale_evidence', t_stale_evidence),
    ('duplicate_completion', t_duplicate_completion),
    ('executor_failure', t_executor_failure),
    ('evidence_retention_failure', t_evidence_retention_failure),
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
