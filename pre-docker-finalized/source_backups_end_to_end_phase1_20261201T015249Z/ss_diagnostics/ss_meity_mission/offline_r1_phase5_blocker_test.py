#!/usr/bin/env python3
"""TEST ONLY Phase 5 blocker-closure validators. No production values created."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import r1_phase5_external_inputs as ext
import r1_manifest_adapter as adapter
import r1_survey_integration as survey
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_phase5')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_phase5_results.json')
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ext.ExternalInputError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def verifier_fixture():
    return {'verifier_id': 'FIXTURE_VERIFIER_ID',
            'trust_root_ref': 'FIXTURE_TRUST_ROOT',
            'procedure_ref': 'FIXTURE_PROCEDURE'}


def clock_fixture():
    return {'source': 'ROS_CLOCK', 'correlation_ref': 'TEST_ONLY_CORRELATION',
            'max_drift_s': 0.05, 'evidence_sha256': 'a' * 64}


def safety_fixture():
    return {'separation_m': 20.0, 'tree_clearance_m': 5.0,
            'vertical_layer_m': 5.0, 'telemetry_age_s': 5.0,
            'link_loss_timeout_s': 10.0, 'abort_owner': 'SS_SIM_OPERATOR',
            'estop_owner': 'SS_SIM_OPERATOR', 'landing_distance_m': 2.0}


def ack_fixture():
    sha = hashlib.sha256(b'PHASE5_IMAGE').hexdigest()
    return sha, {'external_direct': {'status': 'ACK_CORRELATED',
                                     'payload_sha256': sha,
                                     'image_sha256': sha, 'attempts': 2},
                 'external_receipt_verified': True}


def t_verifier_missing_rejected():
    return expect_error(lambda: ext.validate_verifier({}), 'missing verifier fields')


def t_verifier_test_only_rejected():
    data = verifier_fixture()
    return expect_error(lambda: ext.validate_verifier(dict(data, verifier_id='TEST_ONLY')),
                        'TEST_ONLY value rejected')


def t_verifier_valid_fixture():
    result = ext.validate_verifier(verifier_fixture())
    assert result['status'] == 'EXTERNAL_INPUT_VERIFIED'
    assert result['approval_granted'] is False
    return {'status': result['status'], 'approval': False}


def t_schema_compatibility():
    result = ext.validate_schema_compatibility()
    assert result['status'] == 'TECHNICAL_COMPATIBLE'
    assert result['production_approval'] == 'PENDING_EXTERNAL'
    return {'checks': len(result['checks']), 'approval': 'PENDING_EXTERNAL'}


def t_clock_missing_rejected():
    return expect_error(lambda: ext.validate_clock_correlation({}),
                        'missing clock correlation fields')


def t_clock_wrong_source_rejected():
    data = clock_fixture()
    return expect_error(lambda: ext.validate_clock_correlation(dict(data, source='WALL_TIME')),
                        'must be ROS_CLOCK')


def t_clock_valid_fixture():
    result = ext.validate_clock_correlation(clock_fixture())
    assert result['source'] == 'ROS_CLOCK' and result['approval_granted'] is False
    return {'source': result['source'], 'max_drift_s': result['max_drift_s']}


def t_safety_missing_all_listed():
    err = expect_error(lambda: ext.validate_safety_config_dict({}),
                       'missing G11 safety fields')
    for key in ('abort_owner', 'tree_clearance_m', 'landing_distance_m'):
        assert key in err['reason']
    return {'listed_fields': len(err['reason'].split(': ')[1].split(', '))}


def t_safety_test_only_owner_rejected():
    data = safety_fixture()
    return expect_error(lambda: ext.validate_safety_config_dict(
        dict(data, abort_owner='TEST_ONLY_OWNER')), 'owner missing or TEST_ONLY')


def t_safety_valid_fixture():
    result = ext.validate_safety_config_dict(safety_fixture())
    assert result['status'] == 'OPERATOR_VALUES_VALIDATED'
    assert result['approval_granted'] is False
    return {'status': result['status'], 'approval': False}


def t_ack_missing_rejected():
    sha, _ = ack_fixture()
    return expect_error(lambda: ext.verify_gcs_ack(
        {'external_direct': {'status': 'ACK_TIMEOUT'}}, expected_image_sha256=sha),
        'ACK_CORRELATED absent')


def t_ack_sha_mismatch_rejected():
    sha, record = ack_fixture()
    return expect_error(lambda: ext.verify_gcs_ack(
        record, expected_image_sha256='b' * 64), 'image SHA256 mismatch')


def t_ack_valid_fixture():
    sha, record = ack_fixture()
    result = ext.verify_gcs_ack(record, expected_image_sha256=sha, retries_expected=3)
    assert result['status'] == 'ACK_VERIFIED' and result['attempts'] == 2
    return {'status': result['status'], 'attempts': result['attempts']}


def t_docker_static_pass():
    result = ext.validate_docker_static(
        BASE / 'deployment/Dockerfile.full_mission',
        BASE / 'deployment/full_mission_entrypoint.sh')
    assert result['status'] == 'STATIC_VALIDATION_PASS'
    assert result['image_built'] is False
    return {'checks': len(result['checks']), 'image_built': False}


def t_docker_static_detects_missing_safety():
    text = (BASE / 'deployment/Dockerfile.full_mission').read_text()
    bad = ROOT / 'Dockerfile.bad'
    bad.write_text(text.replace('DRY_RUN=true', 'DRY_RUN=false'))
    ep = BASE / 'deployment/full_mission_entrypoint.sh'
    return expect_error(lambda: ext.validate_docker_static(bad, ep), 'Docker static checks failed')


def t_archive_preflight_valid():
    archive = ROOT / 'phase5.tar.gz'
    archive.write_bytes(b'PHASE5_ARCHIVE')
    result = ext.validate_archive_preflight(archive)
    assert result['modified'] is False and len(result['sha256']) == 64
    return {'sha256': result['sha256'][:16] + '…', 'reference_only': True}


def t_archive_preflight_missing_rejected():
    return expect_error(lambda: ext.validate_archive_preflight(ROOT / 'missing.tar.gz'),
                        'archive missing or not .tar.gz')


def t_pipeline_external_input_wiring():
    text = (BASE / 'pipeline.py').read_text()
    for marker in ('r1_phase5_external_inputs', 'validate_archive_preflight',
                   'schema_status', 'PENDING_EXTERNAL'):
        assert marker in text
    return {'validators_connected': True}


def t_four_uav_manifest_preserved():
    m = adapter.build_manifest()
    assert [int(v['sysid']) for v in m['vehicles']] == [1, 2, 3, 4]
    assert m['organizer_endpoints_consumed'] is False
    return {'uavs': 4, 'organizer_endpoints': False}


def t_poi_schedule_preserved():
    gt = pipeline.load_ground_truth(
        Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_roi8live_20261125T175746Z'))
    plan = survey.build_survey_plan(adapter.build_manifest(), gt,
                                    gcs_pose=(0.0, 0.0))
    assert len(plan['poi_plan']) == 10
    assert all(item['feasible'] for item in plan['poi_plan'])
    assert plan['revisits']['unvisited_sites'] == []
    return {'pois': 10, 'unvisited': []}


def t_completion_fence():
    text = (BASE / 'pipeline.py').read_text()
    core = (BASE / 'mission_core.py').read_text()
    assert all(x not in text for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    assert 'reason="execution_evidence_required"' in core
    return {'guarded_completion': False, 'complete_task': False}


CASES = [
 ('verifier_missing_rejected', t_verifier_missing_rejected),
 ('verifier_test_only_rejected', t_verifier_test_only_rejected),
 ('verifier_valid_fixture', t_verifier_valid_fixture),
 ('schema_compatibility', t_schema_compatibility),
 ('clock_missing_rejected', t_clock_missing_rejected),
 ('clock_wrong_source_rejected', t_clock_wrong_source_rejected),
 ('clock_valid_fixture', t_clock_valid_fixture),
 ('safety_missing_all_listed', t_safety_missing_all_listed),
 ('safety_test_only_owner_rejected', t_safety_test_only_owner_rejected),
 ('safety_valid_fixture', t_safety_valid_fixture),
 ('ack_missing_rejected', t_ack_missing_rejected),
 ('ack_sha_mismatch_rejected', t_ack_sha_mismatch_rejected),
 ('ack_valid_fixture', t_ack_valid_fixture),
 ('docker_static_pass', t_docker_static_pass),
 ('docker_static_detects_missing_safety', t_docker_static_detects_missing_safety),
 ('archive_preflight_valid', t_archive_preflight_valid),
 ('archive_preflight_missing_rejected', t_archive_preflight_missing_rejected),
 ('pipeline_external_input_wiring', t_pipeline_external_input_wiring),
 ('four_uav_manifest_preserved', t_four_uav_manifest_preserved),
 ('poi_schedule_preserved', t_poi_schedule_preserved),
 ('completion_fence', t_completion_fence),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'fixtures are TEST ONLY; no production value created',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
