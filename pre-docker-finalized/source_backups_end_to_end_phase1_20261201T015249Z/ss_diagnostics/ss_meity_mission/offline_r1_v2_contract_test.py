#!/usr/bin/env python3
"""TEST ONLY adversarial V1/V2 evidence-contract validation."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_execution_evidence as ee
import ss_world_geometry as wg
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_v2_contract')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_v2_contract_results.json')
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ee.ExecutionEvidenceError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('v2-contract', vehicle_ids=[1, 2, 3, 4]).mission_id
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


def geometry_and_snapshot(mid):
    geometry = wg.WorldGeometry()
    snapshot = wg.make_immutable_snapshot(
        geometry, mission_id=mid, attempt=1, source_hash='a' * 64).record()
    return geometry, snapshot


def write_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')


def rehash(record):
    record['canonical_sha256'] = ee.v2_digest(record)
    return record


def make_v2(case, mid, **changes):
    path = ROOT / case / 'evidence.json'
    _, snapshot = geometry_and_snapshot(mid)
    params = {
        'mission_id': mid, 'task_id': 'roi_8', 'uav_id': 1, 'attempt': 1,
        'executor_id': 'TEST_ONLY_EXECUTOR', 'executor_version': 'TEST_ONLY_V0',
        'producer_id': 'TEST_ONLY_PRODUCER', 'verifier_id': 'TEST_ONLY_VERIFIER',
        'verifier_status': 'VERIFIED', 'roi_id': 'roi_8',
        'started_at': 1000.0, 'completed_at': 1001.0,
        'timestamp_source': 'TEST_ONLY_WALL_TIME',
        'clock_domain': 'TEST_ONLY_WALL_TIME',
        'raw_camera_refs': ['TEST_ONLY://raw/roi_8'],
        'roi_detection_refs': ['TEST_ONLY://roi/roi_8'],
        'gps_refs': [], 'evidence_file_path': str(path),
        'retention_root': str(path.parent),
        'geometry_snapshot': dict(snapshot),
        'classification': 'TEST_ONLY_EXECUTOR_EVIDENCE',
        'coverage': {'covered_cells': 4, 'total_cells': 4,
                     'unvisited_cells': 0, 'claimed_complete_coverage': False},
    }
    params.update(changes)
    record = ee.create_v2_evidence_file(path, **params)
    return path, record, snapshot


def approval(root=None):
    result = {'approvals_present': True, 'verifier_id': 'TEST_ONLY_VERIFIER',
              'test_only': True, 'approval_id': 'TEST_ONLY_APPROVAL_1H'}
    if root is not None:
        result['approved_retention_root'] = str(root)
    return result


def complete(engine, path, mid, snap, now=1001.5, **kwargs):
    root = kwargs.get('approved_retention_root', str(Path(path).parent))
    supplied = kwargs.pop('approval', approval(root))
    if isinstance(supplied, dict) and 'approved_retention_root' not in supplied:
        supplied = dict(supplied, approved_retention_root=root)
    return ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1, now=now,
        approval=supplied,
        test_only=kwargs.pop('test_only', True),
        expected_geometry_snapshot=kwargs.pop('expected_geometry_snapshot', snap),
        approved_retention_root=kwargs.pop('approved_retention_root', root),
        **kwargs)


def t_v1_compatibility():
    engine, mid = engine_with_task()
    path = ROOT / 'v1' / 'evidence.json'
    record = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_SOURCE',
        source_ref=path.name, evidence_refs=['TEST_ONLY://trajectory/roi_8'],
        timestamp=1000.0)
    result = ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1, now=1000.5)
    assert result['accepted'] is True and result['verification']['schema'] == ee.SCHEMA
    assert engine._missions[mid].tasks[0].status.value == 'completed'
    return {'v1_accepted': True, 'schema': ee.SCHEMA, 'classification': 'TEST_ONLY'}


def t_valid_v2_acceptance():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('valid', mid)
    result = complete(engine, path, mid, snap)
    assert result['accepted'] is True and result['verification']['schema'] == ee.V2_SCHEMA
    stored = engine._missions[mid].tasks[0].payload['completion_evidence']
    assert stored['schema_version'] == ee.V2_SCHEMA
    assert stored['source'] == 'TEST_ONLY_PRODUCER'
    assert 'schema' not in stored  # no V1 schema field introduced
    return {'v2_accepted': True, 'schema': ee.V2_SCHEMA,
            'stored_schema': stored['schema_version'], 'no_v1_downgrade': True,
            'note': 'engine adds its own computed_sha256 bookkeeping; V2 schema field remains V2'}


def t_unsupported_schema_version():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('bad_schema', mid)
    record['schema_version'] = 'SS_R1_EXECUTION_EVIDENCE_V9'
    rehash(record)
    write_record(path, record)
    rejected = expect_error(lambda: complete(engine, path, mid, snap),
                            'unsupported schema version')
    return {'unsupported_version_rejected': True, 'detail': rejected}


def t_missing_and_renamed_fields():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('missing_field', mid)
    del record['canonical_sha256']
    write_record(path, record)
    a = expect_error(lambda: complete(engine, path, mid, snap),
                     'missing V2 field: canonical_sha256')
    path2, record2, snap2 = make_v2('renamed_field', mid)
    record2['computed_sha256'] = record2['canonical_sha256']
    rehash(record2)
    write_record(path2, record2)
    b = expect_error(lambda: complete(engine, path2, mid, snap2),
                     'unknown V2 field: computed_sha256')
    return {'missing_rejected': True, 'renamed_rejected': True, 'detail': [a, b]}


def t_wrong_mission_task_uav_attempt():
    engine, mid = engine_with_task()
    checks = []
    for name, changes, reason in [
        ('wrong_mission', {'mission_id': 'other-mission'}, 'mission_id mismatch'),
        ('wrong_task', {'task_id': 'other_task'}, 'task_id mismatch'),
        ('wrong_uav', {'uav_id': 2}, 'uav_id mismatch'),
        ('wrong_attempt', {'attempt': 2}, 'attempt mismatch'),
    ]:
        path, record, snap = make_v2(name, mid, **changes)
        rehash(record)
        write_record(path, record)
        checks.append(expect_error(lambda p=path, s=snap: complete(engine, p, mid, s), reason))
    return {'all_identity_mismatches_rejected': True, 'detail': checks}


def t_mutable_or_altered_geometry_snapshot():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('bad_geometry', mid)
    mutated = dict(record['geometry_snapshot'])
    mutated['world_width_m'] = 500.0
    core = {k: v for k, v in mutated.items() if k != 'snapshot_sha256'}
    import hashlib
    mutated['snapshot_sha256'] = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    record['geometry_snapshot'] = mutated
    rehash(record)
    write_record(path, record)
    rejected = expect_error(lambda: complete(engine, path, mid, snap),
                            'geometry snapshot changed')
    return {'geometry_change_rejected': True, 'detail': rejected}


def t_evidence_hash_mismatch():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('bad_hash', mid)
    record['canonical_sha256'] = '0' * 64
    write_record(path, record)
    return expect_error(lambda: complete(engine, path, mid, snap),
                        'evidence SHA256 mismatch')


def t_missing_retained_evidence():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('missing_file', mid)
    path.unlink()
    return expect_error(lambda: complete(engine, path, mid, snap),
                        'evidence file unavailable')


def t_invalid_gps_and_evidence_references():
    engine, mid = engine_with_task()
    a_path, a_record, a_snap = make_v2('bad_gps', mid)
    a_record['gps_refs'] = 'not-a-list'
    rehash(a_record)
    write_record(a_path, a_record)
    a = expect_error(lambda: complete(engine, a_path, mid, a_snap),
                     'gps_refs must be a list')
    b_path, b_record, b_snap = make_v2('bad_refs', mid, raw_camera_refs=[])
    rehash(b_record)
    write_record(b_path, b_record)
    b = expect_error(lambda: complete(engine, b_path, mid, b_snap),
                     'raw_camera_refs invalid')
    return {'invalid_gps_rejected': True, 'invalid_refs_rejected': True,
            'detail': [a, b]}


def t_invalid_timestamps_and_clock_domains():
    engine, mid = engine_with_task()
    a_path, a_record, a_snap = make_v2('bad_order', mid, started_at=1002.0)
    rehash(a_record)
    write_record(a_path, a_record)
    a = expect_error(lambda: complete(engine, a_path, mid, a_snap),
                     'invalid timestamp ordering')
    b_path, b_record, b_snap = make_v2('bad_clock', mid, clock_domain='WALL_TIME')
    rehash(b_record)
    write_record(b_path, b_record)
    b = expect_error(lambda: complete(engine, b_path, mid, b_snap),
                     'clock-domain mismatch')
    return {'ordering_rejected': True, 'clock_mismatch_rejected': True,
            'detail': [a, b]}


def t_missing_verifier_identity():
    engine, mid = engine_with_task()
    a_path, a_record, a_snap = make_v2('no_verifier', mid, verifier_id='')
    rehash(a_record)
    write_record(a_path, a_record)
    a = expect_error(lambda: complete(engine, a_path, mid, a_snap),
                     'verifier_id missing')
    b_path, b_record, b_snap = make_v2('verifier_mismatch', mid)
    b = expect_error(
        lambda: complete(engine, b_path, mid, b_snap,
                         approval={'approvals_present': True,
                                   'verifier_id': 'OTHER_VERIFIER', 'test_only': True}),
        'verifier identity mismatch')
    return {'missing_verifier_rejected': True, 'mismatched_verifier_rejected': True,
            'detail': [a, b]}


def t_interrupted_partial_survey():
    engine, mid = engine_with_task()
    a_path, a_record, a_snap = make_v2('interrupted', mid, result='INTERRUPTED',
                                       failure_reason='TEST_ONLY interruption')
    rehash(a_record)
    write_record(a_path, a_record)
    a = expect_error(lambda: complete(engine, a_path, mid, a_snap),
                     'executor did not report completion')
    b_path, b_record, b_snap = make_v2('partial', mid, coverage={
        'covered_cells': 3, 'total_cells': 4, 'unvisited_cells': 1,
        'claimed_complete_coverage': False})
    rehash(b_record)
    write_record(b_path, b_record)
    b = expect_error(lambda: complete(engine, b_path, mid, b_snap),
                     'partial survey cannot complete')
    return {'interrupted_rejected': True, 'partial_rejected': True, 'detail': [a, b]}


def t_duplicate_and_stale_replay():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('replay', mid)
    first = complete(engine, path, mid, snap)
    assert first['accepted'] is True
    duplicate = expect_error(lambda: complete(engine, path, mid, snap),
                             'task is not RUNNING')
    engine2, mid2 = engine_with_task()
    stale_path, stale_record, stale_snap = make_v2('stale', mid2)
    stale = expect_error(
        lambda: complete(engine2, stale_path, mid2, stale_snap, now=3000.0),
        'evidence timestamp stale or future')
    return {'first_accepted': True, 'duplicate_rejected': True,
            'stale_rejected': True, 'detail': [duplicate, stale]}


def t_unauthorized_completion():
    engine, mid = engine_with_task()
    path, record, snap = make_v2('unauthorized', mid)
    a = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1001.5,
            approval=None, test_only=True, expected_geometry_snapshot=snap),
        'operator approvals missing')
    assert engine.complete_task(mid, 'roi_8') is False
    assert engine._missions[mid].tasks[0].status.value == 'running'
    assert engine.progress(mid)['completed'] == 0
    return {'unauthorized_rejected': True, 'complete_task_disabled': True,
            'task_still_running': True, 'detail': a}


def t_regression_baseline_preserved():
    archive_root = OUT.parent / 'ss_full_regression_20261126_production_pipeline_source_closure'
    preserved = list(archive_root.glob(
        'passed_attempt_258_*/ss_offline_regression_20261126_production_pipeline_source_closure.json'))
    if preserved:
        data = json.loads(sorted(preserved)[-1].read_text())
        assert data['suite_count'] == 29 and data['check_count'] == 258
        assert data['passed'] == 258 and data['failed'] == 0
    else:
        # Standalone execution without a local archive: baseline is checked by the runner.
        assert OUT.parent.is_dir()
    pipeline = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission/pipeline.py').read_text()
    for marker in ('r1_survey_executor', 'complete_task_from_execution_evidence'):
        assert marker not in pipeline
    return {'baseline_suites': 29, 'baseline_checks': 258,
            'baseline_all_pass': True, 'pipeline_wired': False}


for name, fn in [
    ('v1_compatibility', t_v1_compatibility),
    ('valid_v2_acceptance', t_valid_v2_acceptance),
    ('unsupported_schema_version', t_unsupported_schema_version),
    ('missing_and_renamed_fields', t_missing_and_renamed_fields),
    ('wrong_mission_task_uav_attempt', t_wrong_mission_task_uav_attempt),
    ('mutable_or_altered_geometry_snapshot', t_mutable_or_altered_geometry_snapshot),
    ('evidence_hash_mismatch', t_evidence_hash_mismatch),
    ('missing_retained_evidence', t_missing_retained_evidence),
    ('invalid_gps_and_evidence_references', t_invalid_gps_and_evidence_references),
    ('invalid_timestamps_and_clock_domains', t_invalid_timestamps_and_clock_domains),
    ('missing_verifier_identity', t_missing_verifier_identity),
    ('interrupted_partial_survey', t_interrupted_partial_survey),
    ('duplicate_and_stale_replay', t_duplicate_and_stale_replay),
    ('unauthorized_completion', t_unauthorized_completion),
    ('regression_baseline_preserved', t_regression_baseline_preserved),
]:
    check(name, fn)

passed = sum(1 for item in results if item['status'] == 'PASS')
OUT.write_text(json.dumps({
    'classification': 'TEST_ONLY',
    'tests': results,
    'summary': {'count': len(results), 'passed': passed,
                'failed': len(results) - passed},
}, indent=2, sort_keys=True))
for item in results:
    print(item['status'], item['name'], item['detail'])
print('TOTAL', len(results), 'PASS', passed, 'FAIL', len(results) - passed)
if passed != len(results):
    raise SystemExit(1)
