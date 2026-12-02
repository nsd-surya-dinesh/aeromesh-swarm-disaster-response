#!/usr/bin/env python3
"""TEST ONLY validation of the proposed SS_R1_EXECUTION_EVIDENCE_V2 contract.

No genuine executor is implemented here. The V2 validator below is a TEST ONLY
reference implementation of the proposed schema rules; it is never imported by
the live pipeline and never promotes a bookkeeping task.
"""
import hashlib
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask, TaskStatus

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_v2_contract')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_r1_executor_capability_offline_20261126.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
SCHEMA_VERSION = 'SS_R1_EXECUTION_EVIDENCE_V2_PROPOSED'
results = []

V2_CONTRACT_FIELDS = (
    'schema_version', 'mission_id', 'task_id', 'uav_id', 'attempt',
    'executor_id', 'executor_version', 'result', 'roi_id', 'started_at',
    'completed_at', 'timestamp_source', 'clock_domain', 'raw_camera_refs',
    'roi_detection_refs', 'gps_refs', 'evidence_file_path', 'retention_root',
    'canonical_sha256', 'producer_id', 'verifier_id', 'verifier_status',
    'confidence', 'confidence_status', 'failure_reason',
)


class V2ContractError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest(value):
    core = {key: item for key, item in value.items() if key != 'canonical_sha256'}
    return hashlib.sha256(canonical(core)).hexdigest()


def write_raw(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    return path


def write_v2(path, record):
    record = dict(record)
    record['canonical_sha256'] = digest(record)
    write_raw(path, record)
    return path, record


def make_record(name, mid, **changes):
    now = time.time()
    path = ROOT / f'{name}.json'
    record = {
        'schema_version': SCHEMA_VERSION,
        'mission_id': mid, 'task_id': 'roi_8', 'uav_id': 1, 'attempt': 1,
        'executor_id': 'TEST_ONLY_EXECUTOR', 'executor_version': 'TEST_ONLY_v0',
        'result': 'COMPLETED', 'roi_id': 'roi_8',
        'started_at': now - 10.0, 'completed_at': now - 5.0,
        'timestamp_source': 'WALL_TIME', 'clock_domain': 'WALL_TIME',
        'raw_camera_refs': ['TEST_ONLY://raw/uav1_frame1'],
        'roi_detection_refs': ['TEST_ONLY://detection/roi_8'],
        'gps_refs': [],
        'evidence_file_path': str(path), 'retention_root': str(ROOT),
        'producer_id': 'TEST_ONLY_PRODUCER',
        'verifier_id': 'TEST_ONLY_VERIFIER', 'verifier_status': 'PENDING',
        'confidence': None, 'confidence_status': 'NOT_AVAILABLE',
        'failure_reason': None, 'approvals_present': False,
    }
    record.update(changes)
    return write_v2(path, record)


def v2_validate(record, *, expected_mission_id, expected_task_id,
                expected_uav_id, expected_attempt, now=None,
                require_completion=True, require_approvals=False):
    """TEST ONLY reference validator for the proposed V2 rules."""
    current = time.time() if now is None else float(now)
    if not math.isfinite(current):
        raise V2ContractError('invalid verification time')
    for field in V2_CONTRACT_FIELDS:
        if field not in record:
            raise V2ContractError(f'missing contract field: {field}')
    if record['schema_version'] != SCHEMA_VERSION:
        raise V2ContractError('unsupported schema version')
    for field in ('mission_id', 'task_id', 'executor_id', 'executor_version',
                  'roi_id', 'producer_id', 'verifier_id', 'timestamp_source',
                  'clock_domain', 'evidence_file_path', 'retention_root'):
        if not isinstance(record[field], str) or not record[field]:
            raise V2ContractError(f'{field} missing')
    expected = {'mission_id': expected_mission_id, 'task_id': expected_task_id,
                'uav_id': int(expected_uav_id), 'attempt': int(expected_attempt)}
    for key, value in expected.items():
        if record[key] != value:
            raise V2ContractError(f'{key} mismatch')
    for key in ('started_at', 'completed_at'):
        try:
            value = float(record[key])
        except (TypeError, ValueError):
            raise V2ContractError(f'{key} must be numeric')
        if not math.isfinite(value):
            raise V2ContractError(f'{key} must be finite')
    start, end = float(record['started_at']), float(record['completed_at'])
    if not start < end:
        raise V2ContractError('start timestamp must precede completion timestamp')
    if end > current + 1.0 or current - end > 300.0:
        raise V2ContractError('completion timestamp stale or future')
    if record['timestamp_source'] != record['clock_domain']:
        raise V2ContractError('clock-domain mismatch')
    if record['result'] not in ('COMPLETED', 'FAILED', 'INTERRUPTED'):
        raise V2ContractError('invalid execution result')
    if require_completion and record['result'] != 'COMPLETED':
        raise V2ContractError('executor did not report completion')
    if record['result'] != 'COMPLETED' and not record['failure_reason']:
        raise V2ContractError('failure/interruption reason required')
    for key in ('raw_camera_refs', 'roi_detection_refs'):
        refs = record[key]
        if (not isinstance(refs, list) or not refs
                or not all(isinstance(item, str) and item for item in refs)):
            raise V2ContractError(f'{key} missing')
    gps_refs = record['gps_refs']
    if not isinstance(gps_refs, list) or not all(
            isinstance(item, str) and item for item in gps_refs):
        raise V2ContractError('gps_refs invalid')
    if record['confidence'] is not None and record['confidence_status'] != 'COMPUTED':
        raise V2ContractError('confidence without genuine computation')
    if record['verifier_status'] == 'REJECTED':
        raise V2ContractError('verifier rejection')
    if record['verifier_status'] not in ('PENDING', 'VERIFIED', 'REJECTED'):
        raise V2ContractError('invalid verifier status')
    if require_approvals and not record.get('approvals_present'):
        raise V2ContractError('operator approvals missing')
    path = Path(record['evidence_file_path'])
    if Path(record['retention_root']).resolve() != path.parent.resolve():
        raise V2ContractError('retention root mismatch')
    if not path.is_file():
        raise V2ContractError('evidence retention file unavailable')
    retained = json.loads(path.read_text(encoding='utf-8'))
    if retained != record:
        raise V2ContractError('loaded record differs from retained bytes')
    if record['canonical_sha256'] != digest(retained):
        raise V2ContractError('canonical SHA256 mismatch from retained bytes')
    return {'status': 'PASS', 'classification': 'TEST_ONLY',
            'evidence_sha256': digest(retained)}


def validate(record, mid, **kwargs):
    return v2_validate(record, expected_mission_id=mid, expected_task_id='roi_8',
                       expected_uav_id=1, expected_attempt=1, **kwargs)


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('r1-v2-contract', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(
        task_id='roi_8', task_type='survey_roi',
        payload={'aruco_id': 8, 'roi_id': 'roi_8',
                 'execution_mode': 'BOOKKEEPING_ONLY',
                 'task_execution_verified': False,
                 'survey_plan': {'executable': False}}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def expect_reject(fn, reason):
    try:
        fn()
    except V2ContractError as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc), 'classification': 'TEST_ONLY'}
    raise AssertionError(f'{reason} was not rejected')


def guarded_handoff(engine, path, mid, approvals_present):
    """TEST ONLY approval gate; never calls the real completion adapter."""
    if not approvals_present:
        raise V2ContractError('operator approvals missing')
    return 'WOULD_CALL_complete_task_from_execution_evidence'


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def t_genuine_executor_interface_contract():
    production = '\n'.join(
        p.read_text() for p in SOURCE.glob('*.py')
        if not p.name.startswith('offline_') and not p.name.startswith('r1_'))
    for marker in ('class SurveyExecutor', 'class TaskExecutor',
                   'execute_survey', 'emit_completion_evidence'):
        assert marker not in production, marker
    return {'genuine_executor_found': False,
            'contract_field_count': len(V2_CONTRACT_FIELDS),
            'classification': 'TEST_ONLY'}


def t_absent_executor():
    engine, mid = engine_with_task()
    path, record = make_record('absent_executor', mid, executor_id='')
    return expect_reject(lambda: validate(record, mid), 'executor_id missing')


def t_missing_start_event():
    engine, mid = engine_with_task()
    path, record = make_record('no_start', mid)
    del record['started_at']
    write_raw(path, record)
    return expect_reject(lambda: validate(record, mid), 'missing contract field: started_at')


def t_missing_completion_event():
    engine, mid = engine_with_task()
    path, record = make_record('no_completion', mid)
    del record['completed_at']
    write_raw(path, record)
    return expect_reject(lambda: validate(record, mid), 'missing contract field: completed_at')


def t_missing_raw_evidence():
    engine, mid = engine_with_task()
    path, record = make_record('no_raw', mid, raw_camera_refs=[])
    return expect_reject(lambda: validate(record, mid), 'raw_camera_refs missing')


def t_missing_retention_file():
    engine, mid = engine_with_task()
    path, record = make_record('no_retention', mid)
    path.unlink()
    return expect_reject(lambda: validate(record, mid), 'evidence retention file unavailable')


def t_altered_evidence_bytes_hash():
    engine, mid = engine_with_task()
    path, record = make_record('altered_bytes', mid)
    tampered = dict(record)
    tampered['roi_id'] = 'TAMPERED_ROI'
    write_raw(path, tampered)
    a = expect_reject(lambda: validate(record, mid), 'loaded record differs from retained bytes')
    path, record = make_record('altered_hash', mid)
    bad = dict(record)
    bad['canonical_sha256'] = '0' * 64
    write_raw(path, bad)
    b = expect_reject(lambda: validate(bad, mid), 'canonical SHA256 mismatch from retained bytes')
    return {'altered_bytes_rejected': True, 'altered_hash_rejected': True,
            'classification': 'TEST_ONLY', 'detail': [a, b]}


def t_wrong_mission_task_uav_attempt():
    engine, mid = engine_with_task()
    cases = [
        ('wrong_mission', {'mission_id': 'other-mission'}, 'mission_id mismatch'),
        ('wrong_task', {'task_id': 'other_task'}, 'task_id mismatch'),
        ('wrong_uav', {'uav_id': 2}, 'uav_id mismatch'),
        ('wrong_attempt', {'attempt': 2}, 'attempt mismatch'),
    ]
    details = []
    for name, changes, reason in cases:
        path, record = make_record(name, mid, **changes)
        details.append(expect_reject(lambda r=record: validate(r, mid), reason))
    return {'all_rejected': True, 'classification': 'TEST_ONLY', 'detail': details}


def t_stale_or_duplicate_attempt():
    engine, mid = engine_with_task()
    now = time.time()
    path, stale = make_record('stale', mid, started_at=now - 1010.0,
                              completed_at=now - 1000.0)
    a = expect_reject(lambda: validate(stale, mid), 'completion timestamp stale or future')
    path, duplicate = make_record('duplicate_attempt', mid, attempt=2)
    b = expect_reject(lambda: validate(duplicate, mid), 'attempt mismatch')
    return {'stale_rejected': True, 'duplicate_attempt_rejected': True,
            'classification': 'TEST_ONLY', 'detail': [a, b]}


def t_invalid_timestamp_ordering():
    engine, mid = engine_with_task()
    now = time.time()
    path, record = make_record('bad_order', mid, started_at=now - 1.0,
                               completed_at=now - 5.0)
    return expect_reject(lambda: validate(record, mid),
                         'start timestamp must precede completion timestamp')


def t_clock_domain_mismatch():
    engine, mid = engine_with_task()
    path, record = make_record('bad_clock', mid, clock_domain='SIM_TIME')
    return expect_reject(lambda: validate(record, mid), 'clock-domain mismatch')


def t_executor_failure_interruption():
    engine, mid = engine_with_task()
    path, record = make_record('executor_failed', mid, result='FAILED',
                               failure_reason='TEST_ONLY interruption')
    a = expect_reject(lambda: validate(record, mid), 'executor did not report completion')
    b = validate(record, mid, require_completion=False)
    assert b['status'] == 'PASS'
    assert engine._missions[mid].tasks[0].status == TaskStatus.RUNNING
    return {'completion_rejected': True, 'failure_record_valid': True,
            'task_still_running': True, 'classification': 'TEST_ONLY'}


def t_verifier_rejection():
    engine, mid = engine_with_task()
    path, record = make_record('verifier_rejected', mid, verifier_status='REJECTED')
    return expect_reject(lambda: validate(record, mid), 'verifier rejection')


def t_retention_failure():
    engine, mid = engine_with_task()
    path, record = make_record('retention_root', mid,
                               retention_root=str(ROOT / 'other_root'))
    return expect_reject(lambda: validate(record, mid), 'retention root mismatch')


def t_guarded_completion_rejection_missing_approvals():
    engine, mid = engine_with_task()
    path, record = make_record('approval_gate', mid)
    denied = expect_reject(
        lambda: guarded_handoff(engine, path, mid, approvals_present=False),
        'operator approvals missing')
    marker = guarded_handoff(engine, path, mid, approvals_present=True)
    assert marker == 'WOULD_CALL_complete_task_from_execution_evidence'
    assert engine._missions[mid].tasks[0].status == TaskStatus.RUNNING
    assert engine.progress(mid)['completed'] == 0
    return {'approvals_missing_rejected': True, 'adapter_not_called': True,
            'task_still_running': True, 'classification': 'TEST_ONLY', 'detail': denied}


def t_no_live_pipeline_wiring():
    pipeline = (SOURCE / 'pipeline.py').read_text()
    forbidden = ('r1_execution_evidence', 'complete_task_from_execution_evidence',
                 'complete_task_with_evidence', 'class SurveyExecutor')
    for marker in forbidden:
        assert marker not in pipeline, marker
    core = (SOURCE / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    return {'live_pipeline_wired': False, 'complete_task_disabled': True,
            'classification': 'TEST_ONLY'}


for name, fn in [
    ('genuine_executor_interface_contract', t_genuine_executor_interface_contract),
    ('absent_executor', t_absent_executor),
    ('missing_start_event', t_missing_start_event),
    ('missing_completion_event', t_missing_completion_event),
    ('missing_raw_evidence', t_missing_raw_evidence),
    ('missing_retention_file', t_missing_retention_file),
    ('altered_evidence_bytes_hash', t_altered_evidence_bytes_hash),
    ('wrong_mission_task_uav_attempt', t_wrong_mission_task_uav_attempt),
    ('stale_or_duplicate_attempt', t_stale_or_duplicate_attempt),
    ('invalid_timestamp_ordering', t_invalid_timestamp_ordering),
    ('clock_domain_mismatch', t_clock_domain_mismatch),
    ('executor_failure_interruption', t_executor_failure_interruption),
    ('verifier_rejection', t_verifier_rejection),
    ('retention_failure', t_retention_failure),
    ('guarded_completion_rejection_missing_approvals', t_guarded_completion_rejection_missing_approvals),
    ('no_live_pipeline_wiring', t_no_live_pipeline_wiring),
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
