#!/usr/bin/env python3
"""TEST ONLY Phase 1H residual-retention hardening adversarial suite."""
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

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_phase1h')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_phase1h_security_results.json')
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
    mid = engine.create_mission('phase1h', vehicle_ids=[1, 2, 3, 4]).mission_id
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
            'test_only': True, 'approval_id': 'TEST_ONLY_APPROVAL_1H',
            'approved_retention_root': str(root)}


def complete(engine, path, mid, snap, root, **overrides):
    opts = {'approval': approval(root), 'test_only': True,
            'expected_geometry_snapshot': snap, 'approved_retention_root': root,
            'now': 1001.5}
    opts.update(overrides)
    return ee.complete_task_from_execution_evidence(
        engine, path, expected_mission_id=mid, expected_task_id='roi_8',
        expected_uav_id=1, expected_attempt=1, **opts)


def raw_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')


def rehash(payload):
    payload['canonical_sha256'] = ee.v2_digest(payload)
    return payload


def t_caller_root_differs_from_declared():
    engine, mid = engine_with_task()
    other = ROOT / 'other_root'
    other.mkdir(parents=True, exist_ok=True)
    path, payload, snap, root = v2_fixture('root_diff', mid)
    payload['retention_root'] = str(other)
    rehash(payload)
    raw_write(path, payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'declared retention root differs from approved root')


def t_approval_identity_mismatch():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('approval_identity', mid)
    rejected = expect_error(
        lambda: complete(engine, path, mid, snap, root,
                         approval=dict(approval(root), approval_id='')),
        'approval identity missing')
    root_mismatch = expect_error(
        lambda: complete(engine, path, mid, snap, root,
                         approval=dict(approval(root), approved_retention_root=str(ROOT))),
        'approval retention root mismatch')
    return {'approval_id_rejected': True, 'root_binding_rejected': True,
            'detail': [rejected, root_mismatch]}


def t_parent_symlink_race_backstop():
    engine, mid = engine_with_task()
    root = ROOT / 'parent_race' / 'approved'
    outside = ROOT / 'parent_race' / 'outside'
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    nested = root / 'subdir'
    if nested.exists() or nested.is_symlink():
        nested.unlink()
    nested.symlink_to(outside, target_is_directory=True)
    path = nested / 'evidence.json'
    _, payload, snap, _ = v2_fixture('parent_race_src', mid, root=outside)
    payload['evidence_file_path'] = str(path)
    payload['retention_root'] = str(root)
    rehash(payload)
    raw_write(outside / 'evidence.json', payload)
    original_is_symlink = Path.is_symlink

    def fake_is_symlink(self):
        if self.name == 'subdir':
            return False  # simulate check/race gap
        return original_is_symlink(self)

    Path.is_symlink = fake_is_symlink
    try:
        rejected = expect_error(lambda: complete(engine, path, mid, snap, root),
                                'contained directory traversal failed')
    finally:
        Path.is_symlink = original_is_symlink
    return {'descriptor_backstop_rejected': True, 'detail': rejected}


def t_nested_symlink_escape():
    engine, mid = engine_with_task()
    root = ROOT / 'nested_1h' / 'approved'
    outside = ROOT / 'nested_1h' / 'outside'
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    nested = root / 'subdir'
    if nested.exists() or nested.is_symlink():
        nested.unlink()
    nested.symlink_to(outside, target_is_directory=True)
    path = nested / 'evidence.json'
    _, payload, snap, _ = v2_fixture('nested_1h_src', mid, root=outside)
    payload['evidence_file_path'] = str(path)
    payload['retention_root'] = str(root)
    rehash(payload)
    raw_write(outside / 'evidence.json', payload)
    return expect_error(lambda: complete(engine, path, mid, snap, root),
                        'symlink in evidence parent path')


def t_hard_link_alias():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('hardlink', mid)
    alias = root / 'alias.json'
    if alias.exists():
        alias.unlink()
    os.link(path, alias)
    try:
        return expect_error(lambda: complete(engine, path, mid, snap, root),
                            'hard-linked evidence file rejected')
    finally:
        alias.unlink()


def t_file_replacement_during_validation():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('replacement_1h', mid)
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
        return expect_error(lambda: complete(engine, path, mid, snap, root),
                            'evidence file replaced between validation and use')
    finally:
        ee._read_retained_file = original


def t_oversized_evidence():
    engine, mid = engine_with_task()
    root = ROOT / 'oversized' / 'approved'
    root.mkdir(parents=True, exist_ok=True)
    snap = wg.make_immutable_snapshot(
        wg.WorldGeometry(), mission_id=mid, attempt=1, source_hash='a' * 64).record()
    huge = ['TEST_ONLY://raw/' + ('x' * 1_200_000)]
    return expect_error(
        lambda: ee.create_v2_evidence_file(
            root / 'evidence.json', mission_id=mid, task_id='roi_8', uav_id=1,
            attempt=1, executor_id='TEST_ONLY_EXECUTOR', executor_version='V0',
            producer_id='TEST_ONLY_PRODUCER', verifier_id='TEST_ONLY_VERIFIER',
            roi_id='roi_8', started_at=1000.0, completed_at=1001.0,
            timestamp_source='TEST_ONLY_WALL_TIME', clock_domain='TEST_ONLY_WALL_TIME',
            raw_camera_refs=huge, roi_detection_refs=['TEST_ONLY://roi'], gps_refs=[],
            evidence_file_path=str(root / 'evidence.json'), retention_root=str(root),
            geometry_snapshot=snap, classification='TEST_ONLY_EXECUTOR_EVIDENCE'),
        'evidence exceeds serialized size limit')


def t_excessive_extension_nesting():
    nested = {'a': {'b': {'c': {'d': {'e': {'f': 'TEST_ONLY'}}}}}}
    return expect_error(lambda: ee._validate_extensions(nested),
                        'extension nesting too deep')


def t_excessive_evidence_references():
    return expect_error(
        lambda: ee._check_resource_limits(
            {'raw_camera_refs': ['TEST_ONLY://r'] * 300}, '/tmp/evidence.json'),
        'too many evidence references in raw_camera_refs')


def t_v1_downgrade_into_v2():
    engine, mid = engine_with_task()
    path = ROOT / 'downgrade' / 'evidence.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_SOURCE',
        source_ref=path.name, evidence_refs=['TEST_ONLY://traj'], timestamp=1000.0)
    payload['schema_version'] = ee.V2_SCHEMA
    raw_write(path, payload)
    dual = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1000.5),
        'conflicting V1/V2 schema markers')
    del payload['schema_version']
    payload['geometry_snapshot'] = {'immutable': True}
    payload['computed_sha256'] = ee.evidence_digest(payload)
    raw_write(path, payload)
    confusion = expect_error(
        lambda: ee.complete_task_from_execution_evidence(
            engine, path, expected_mission_id=mid, expected_task_id='roi_8',
            expected_uav_id=1, expected_attempt=1, now=1000.5),
        'schema confusion: V2 field in V1 record')
    return {'dual_marker_rejected': True, 'v2_field_in_v1_rejected': True,
            'detail': [dual, confusion]}


def t_unsupported_platform():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('no_platform', mid)
    original = ee.PROC_FD_ROOT
    ee.PROC_FD_ROOT = ROOT / 'does_not_exist'
    try:
        return expect_error(lambda: complete(engine, path, mid, snap, root),
                            'safe containment unavailable on this platform')
    finally:
        ee.PROC_FD_ROOT = original


def t_valid_evidence_inside_root():
    engine, mid = engine_with_task()
    path, payload, snap, root = v2_fixture('valid_1h', mid)
    result = complete(engine, path, mid, snap, root)
    assert result['accepted'] is True
    assert result['verification']['approved_root'] == str(root.resolve())
    assert result['verification']['approval_id'] == 'TEST_ONLY_APPROVAL_1H'
    return {'accepted': True, 'approved_root_bound': True, 'approval_bound': True}


for name, fn in [
    ('caller_root_differs_from_declared', t_caller_root_differs_from_declared),
    ('approval_identity_mismatch', t_approval_identity_mismatch),
    ('parent_symlink_race_backstop', t_parent_symlink_race_backstop),
    ('nested_symlink_escape', t_nested_symlink_escape),
    ('hard_link_alias', t_hard_link_alias),
    ('file_replacement_during_validation', t_file_replacement_during_validation),
    ('oversized_evidence', t_oversized_evidence),
    ('excessive_extension_nesting', t_excessive_extension_nesting),
    ('excessive_evidence_references', t_excessive_evidence_references),
    ('v1_downgrade_into_v2', t_v1_downgrade_into_v2),
    ('unsupported_filesystem_platform', t_unsupported_platform),
    ('valid_evidence_inside_approved_root', t_valid_evidence_inside_root),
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
