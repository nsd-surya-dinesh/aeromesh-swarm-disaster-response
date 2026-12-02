#!/usr/bin/env python3
"""TEST ONLY Phase 1F adversarial schema/retention security tests."""
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_execution_evidence as ee
import ss_world_geometry as wg
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_phase1f')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_phase1f_security_results.json')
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
    mid = engine.create_mission('phase1f', vehicle_ids=[1, 2, 3, 4]).mission_id
    engine.validate_mission(mid)
    engine.start_mission(mid)
    engine.add_task(mid, MissionTask(
        task_id='roi_8', task_type='survey_roi',
        payload={'aruco_id': 8, 'roi_id': 'roi_8',
                 'execution_mode': 'BOOKKEEPING_ONLY',
                 'task_execution_verified': False,
                 'survey_plan': {'executable': False}}))
    engine.assign_task(mid, 'roi_8', 1)
    engine.start_task(mid, 'roi_8')
    return engine, mid


def v2_fixture(case, mid, root=None, **changes):
    root = root or (ROOT / case / 'approved')
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'evidence.json'
    snap = wg.make_immutable_snapshot(
        wg.WorldGeometry(), mission_id=mid, attempt=1, source_hash='a' * 64).record()
    params = {
        'mission_id': mid, 'task_id': 'roi_8', 'uav_id': 1, 'attempt': 1,
        'executor_id': 'TEST_ONLY_EXECUTOR', 'executor_version': 'TEST_ONLY_V0',
        'producer_id': 'TEST_ONLY_PRODUCER', 'verifier_id': 'TEST_ONLY_VERIFIER',
        'verifier_status': 'VERIFIED', 'roi_id': 'roi_8',
        'started_at': 1000.0, 'completed_at': 1001.0,
        'timestamp_source': 'TEST_ONLY_WALL_TIME', 'clock_domain': 'TEST_ONLY_WALL_TIME',
        'raw_camera_refs': ['TEST_ONLY://raw/roi_8'],
        'roi_detection_refs': ['TEST_ONLY://roi/roi_8'], 'gps_refs': [],
        'evidence_file_path': str(path), 'retention_root': str(root),
        'geometry_snapshot': dict(snap), 'classification': 'TEST_ONLY_EXECUTOR_EVIDENCE',
        'coverage': {'covered_cells': 4, 'total_cells': 4, 'unvisited_cells': 0,
                     'claimed_complete_coverage': False},
    }
    params.update(changes)
    payload = ee.create_v2_evidence_file(path, **params)
    return path, payload, snap, root


def approval(root):
    return {'approvals_present': True, 'verifier_id': 'TEST_ONLY_VERIFIER',
            'test_only': True, 'retention_root': str(root),
            'approval_id': 'TEST_ONLY_APPROVAL_1H',
            'approved_retention_root': str(root)}


def complete(engine, path, mid, snap, root, **kwargs):
    opts = {'approval': approval(root), 'test_only': True,
            'expected_geometry_snapshot': snap, 'approved_retention_root': root,
            'now': 1001.5}
    opts.update(kwargs)
    return ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1, **opts)


def rehash(payload, key='canonical_sha256'):
    payload[key] = ee.v2_digest(payload)
    return payload


def raw_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')


def t_v1_marker_only():
    engine, mid = engine_with_task()
    path = ROOT / 'v1_only' / 'evidence.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_SOURCE',
        source_ref=path.name, evidence_refs=['TEST_ONLY://traj'], timestamp=1000.0)
    assert payload['schema'] == ee.SCHEMA and 'schema_version' not in payload
    return {'marker': 'V1', 'created': True}


def t_v2_marker_only():
    _, payload, _, _ = v2_fixture('v2_only', 'm-v2')
    assert payload['schema_version'] == ee.V2_SCHEMA and 'schema' not in payload
    return {'marker': 'V2', 'created': True}


def t_both_markers():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('both', mid)
    payload['schema'] = ee.SCHEMA
    rehash(payload)
    raw_write(path, payload)
    rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                            'conflicting V1/V2 schema markers')
    return {'dual_marker_rejected': True, 'detail': rejected}


def t_missing_discriminator():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('no_marker', mid)
    del payload['schema_version']
    raw_write(path, payload)
    rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                            'missing schema discriminator')
    return {'missing_discriminator_rejected': True, 'detail': rejected}


def t_unsupported_schema_version():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('bad_version', mid)
    payload['schema_version'] = 'SS_R1_EXECUTION_EVIDENCE_V9'
    rehash(payload)
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'unsupported schema version')


def t_unknown_v1_field():
    engine, mid = engine_with_task()
    path = ROOT / 'v1_unknown' / 'evidence.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_SOURCE',
        source_ref=path.name, evidence_refs=['TEST_ONLY://traj'], timestamp=1000.0)
    payload['surprise_field'] = 'TEST_ONLY'
    payload['computed_sha256'] = ee.evidence_digest(payload)
    raw_write(path, payload)
    rejected = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1000.5),
        'unknown V1 field: surprise_field')
    return {'unknown_v1_rejected': True, 'detail': rejected}


def t_unknown_v2_field():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('v2_unknown', mid)
    payload['surprise_field'] = 'TEST_ONLY'
    rehash(payload)
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'unknown V2 field: surprise_field')


def t_extension_field_collision():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('ext_collision', mid)
    payload['extensions'] = {'verifier_id': 'FAKE_VERIFIER'}
    rehash(payload)
    raw_write(path, payload)
    rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                            'extension key collides with reserved semantics: verifier_id')
    return {'collision_rejected': True, 'detail': rejected}


def t_versioned_extension_allowed():
    path, payload, snap, root = v2_fixture('ext_ok', 'm-ext',
                                          extensions={'TEST_ONLY_extension_v1': {'note': 'TEST_ONLY'}})
    assert payload['extensions']['TEST_ONLY_extension_v1']['note'] == 'TEST_ONLY'
    return {'extension_accepted_by_producer': True}


def t_symlink_inside_root():
    engine, mid = engine_with_task()
    root = ROOT / 'symlink_inside' / 'approved'
    outside = ROOT / 'symlink_inside' / 'outside'
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    link = root / 'evidence.json'
    target = outside / 'evidence.json'
    _, payload, snap, _ = v2_fixture('sym_inside_src', mid, root=outside)
    payload['evidence_file_path'] = str(link)
    payload['retention_root'] = str(root)
    rehash(payload)
    raw_write(target, payload)
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(target)
    return expect_error(lambda: complete(engine, link, mid, snap, root),
                        'symlink evidence path rejected')


def t_nested_symlink_escape():
    engine, mid = engine_with_task()
    root = ROOT / 'nested' / 'approved'
    outside = ROOT / 'nested' / 'outside'
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    nested = root / 'subdir'
    if nested.exists() or nested.is_symlink():
        nested.unlink()
    nested.symlink_to(outside, target_is_directory=True)
    link_path = nested / 'evidence.json'
    _, payload, snap, _ = v2_fixture('nested_src', mid, root=outside)
    payload['evidence_file_path'] = str(link_path)
    payload['retention_root'] = str(root)
    rehash(payload)
    raw_write(outside / 'evidence.json', payload)
    return expect_error(lambda: complete(engine, link_path, mid, snap, root),
                        'symlink in evidence parent path')


def t_parent_traversal():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('traversal', mid)
    payload['evidence_file_path'] = str(root / '..' / 'approved' / 'evidence.json')
    rehash(payload)
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'parent traversal in evidence path')


def t_absolute_path_substitution():
    engine, mid = engine_with_task()
    outside = ROOT / 'absolute_outside'
    outside.mkdir(parents=True, exist_ok=True)
    path = outside / 'evidence.json'
    _, payload, snap, approved_root = v2_fixture('abs_src', mid)
    payload['evidence_file_path'] = str(path)
    rehash(payload)
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, approved_root),
                        'evidence resolves outside approved retention root')


def t_symlink_replacement_race():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('race', mid)
    original = ee._read_retained_file
    calls = []

    def flaky(target, approved):
        value = original(target, approved)
        calls.append(value)
        if len(calls) == 2:
            return (value[0], (value[1][0], value[1][1] + 1, value[1][2]), value[2])
        return value

    ee._read_retained_file = flaky
    try:
        rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                                'evidence file replaced between validation and use')
    finally:
        ee._read_retained_file = original
    return {'race_rejected': True, 'detail': rejected}


def t_file_replacement_between_validation_and_use():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('replacement', mid)
    original = ee._read_retained_file
    calls = []

    def flaky(target, approved):
        value = original(target, approved)
        calls.append(value)
        if len(calls) == 2:
            return (value[0], value[1], '0' * 64)
        return value

    ee._read_retained_file = flaky
    try:
        rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                                'evidence file replaced between validation and use')
    finally:
        ee._read_retained_file = original
    return {'replacement_rejected': True, 'detail': rejected}


def t_valid_retained_file():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('valid', mid)
    result = complete(engine, path, mid, snap, root)
    assert result['accepted'] is True
    assert engine._missions[mid].tasks[0].status.value == 'completed'
    return {'accepted': True, 'retained_identity': result['verification']['retained_identity']}


def t_missing_or_unapproved_retention_root():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('no_root', mid)
    rejected = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1001.5,
            approval=approval(root), test_only=True,
            expected_geometry_snapshot=snap, approved_retention_root=None),
        'approved retention root required')
    return {'missing_root_rejected': True, 'detail': rejected}


def t_existing_v1_regression():
    engine, mid = engine_with_task()
    path = ROOT / 'v1_regression' / 'evidence.json'
    ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_SOURCE',
        source_ref=path.name, evidence_refs=['TEST_ONLY://traj'], timestamp=1000.0)
    result = ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1, now=1000.5)
    assert result['accepted'] is True and result['verification']['schema'] == ee.SCHEMA
    return {'v1_compatible': True}


def t_valid_v2_completion():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('v2_complete', mid)
    result = complete(engine, path, mid, snap, root)
    stored = engine._missions[mid].tasks[0].payload['completion_evidence']
    assert stored['schema_version'] == ee.V2_SCHEMA and 'schema' not in stored
    return {'v2_compatible': True, 'stored_schema': stored['schema_version']}


def t_altered_retained_hash():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('altered', mid)
    payload['canonical_sha256'] = '0' * 64
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'evidence SHA256 mismatch')


def t_unauthorized_completion():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('unauthorized', mid)
    rejected = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1001.5,
            approval=None, test_only=True, expected_geometry_snapshot=snap,
            approved_retention_root=root),
        'operator approvals missing')
    assert engine.complete_task(mid, 'roi_8') is False
    assert engine.progress(mid)['completed'] == 0
    return {'unauthorized_rejected': True, 'complete_task_disabled': True,
            'detail': rejected}


def t_canonical_determinism():
    a = ee.v2_digest({'b': 1, 'a': {'d': 2, 'c': 3}})
    b = ee.v2_digest({'a': {'c': 3, 'd': 2}, 'b': 1})
    assert a == b
    return {'digest': a, 'stable': True}


def t_all_allowlists_explicit():
    assert len(ee.V1_ALLOWED_FIELDS) == 15
    assert len(ee.V2_ALLOWED_FIELDS) == len(ee.V2_REQUIRED_FIELDS) + len(ee.V2_OPTIONAL_FIELDS)
    return {'v1_allowed': len(ee.V1_ALLOWED_FIELDS),
            'v2_allowed': len(ee.V2_ALLOWED_FIELDS)}


for name, fn in [
    ('v1_marker_only', t_v1_marker_only),
    ('v2_marker_only', t_v2_marker_only),
    ('both_markers_present', t_both_markers),
    ('missing_discriminator', t_missing_discriminator),
    ('unsupported_schema_version', t_unsupported_schema_version),
    ('unknown_v1_field', t_unknown_v1_field),
    ('unknown_v2_field', t_unknown_v2_field),
    ('extension_field_collision', t_extension_field_collision),
    ('versioned_extension_allowed', t_versioned_extension_allowed),
    ('symlink_inside_root_pointing_outside', t_symlink_inside_root),
    ('nested_symlink_escape', t_nested_symlink_escape),
    ('parent_traversal', t_parent_traversal),
    ('absolute_path_substitution', t_absolute_path_substitution),
    ('symlink_replacement_race', t_symlink_replacement_race),
    ('evidence_replacement_between_validation_and_use', t_file_replacement_between_validation_and_use),
    ('valid_retained_file_inside_root', t_valid_retained_file),
    ('missing_or_unapproved_retention_root', t_missing_or_unapproved_retention_root),
    ('existing_v1_regression_compatibility', t_existing_v1_regression),
    ('valid_v2_completion_evidence', t_valid_v2_completion),
    ('altered_retained_evidence_hash', t_altered_retained_hash),
    ('unauthorized_completion_attempt', t_unauthorized_completion),
    ('canonical_json_determinism', t_canonical_determinism),
    ('explicit_field_allowlists', t_all_allowlists_explicit),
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
