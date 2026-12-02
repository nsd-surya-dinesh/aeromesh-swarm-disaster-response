#!/usr/bin/env python3
"""TEST ONLY seven-adapter integration tests."""
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_pipeline_integration as pi
import r1_planner_waypoint_assignment as wpa
import r1_execution_evidence as ee
import ss_world_geometry as wg
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_adapters')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_integration_adapters_results.json')
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=pi.IntegrationError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def observation(**changes):
    now = time.time()
    base = {
        'validation_status': 'VALID', 'association_status': 'ASSOCIATED',
        'camera_id': 0, 'raw_observation_sha256': 'a' * 64,
        'original_image': {'path': 'TEST_ONLY://raw/frame', 'sha256': 'a' * 64,
                           'width': 640, 'height': 480, 'encoding': 'rgb8'},
        'source_provenance': {'source': 'opencv_aruco_image_detection'},
        'detector_parameters': {}, 'detector_started_wall_time': now - 1.0,
        'detector_completed_wall_time': now, 'event_id': 'obs-1',
        'roi_id': 'roi_8', 'confidence': None, 'confidence_status': 'NOT_AVAILABLE',
        'gps': None,
    }
    base.update(changes)
    return base


def approval(**changes):
    params = {'approval_id': 'R1_TEST_APPROVAL', 'scope': pi.ALLOWED_APPROVAL_SCOPE,
              'gates': {g: True for g in pi.REQUIRED_GATES},
              'verifier_id': 'INDEPENDENT_VERIFIER', 'retention_root': str(ROOT),
              'timestamp_source': 'WALL_TIME', 'expiry_utc': '2026-11-30T00:00:00Z'}
    params.update(changes)
    return pi.R1ApprovalContext(**params)


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('adapter-test', vehicle_ids=[1, 2, 3, 4]).mission_id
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


def t_camera_adapter_valid():
    result = pi.camera_provider(observation(), uav_id=1, task_id='roi_8',
                                attempt=1, now=time.time())
    assert result['observation_event_ids'] == ['obs-1']
    assert result['task_correlation']['attempt'] == 1
    return {'raw_refs': result['raw_camera_refs'], 'event': 'obs-1'}


def t_camera_adapter_altered_image():
    obs = observation(raw_observation_sha256='b' * 64)
    return expect_error(lambda: pi.camera_provider(
        obs, uav_id=1, task_id='roi_8', attempt=1, now=time.time()), 'altered image evidence')


def t_camera_adapter_stale():
    obs = observation(detector_completed_wall_time=time.time() - 100.0)
    return expect_error(lambda: pi.camera_provider(
        obs, uav_id=1, task_id='roi_8', attempt=1, now=time.time()), 'stale or invalid camera frame')


def t_pose_adapter_valid():
    now = time.time()
    telemetry = {1: ((0.0, 0.0, -15.0), now)}
    result = pi.pose_provider(telemetry, uav_id=1, target_enu=(0.0, 0.0), now=now)
    assert result['position_enu'] == (0.0, 0.0) and result['valid'] is True
    return result


def t_pose_adapter_wrong_sysid_and_stale():
    now = time.time()
    a = expect_error(lambda: pi.pose_provider(
        {2: ((0.0, 0.0, -15.0), now)}, uav_id=1, target_enu=(0.0, 0.0), now=now),
        'pose missing')
    b = expect_error(lambda: pi.pose_provider(
        {1: ((0.0, 0.0, -15.0), now - 100.0)}, uav_id=1,
        target_enu=(0.0, 0.0), now=now), 'stale pose')
    return {'wrong_sysid': a, 'stale': b}


def t_cbba_adapter_valid():
    geometry = wg.WorldGeometry()
    snap = wg.make_immutable_snapshot(geometry, mission_id='m', attempt=1,
                                      source_hash='a' * 64).record()
    wp = wpa.build(mission_id='m', task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
                   waypoints=[(0.0, 0.0), (0.0, 20.0)], altitude_m=15.0,
                   route_m=635.325, duration_s=63.5325, return_m=615.325,
                   gcs_pose_enu=(-615.0, 0.0),
                   geometry_snapshot_sha256=snap['snapshot_sha256'])
    item = {'detection_derived': True, 'accepted': True, 'uav_id': 1, 'attempt': 1,
            'task_id': 'roi_8', 'roi_id': 'roi_8',
            'observation_event_ids': ['obs-1'],
            'observation_provenance': [{'enu': [0.0, 0.0]}]}
    result = pi.cbba_assignment_adapter(
        item, mission_id='m', immutable_snapshot=snap,
        geometry_snapshot=geometry.geometry_identity(), planner_waypoints=wp,
        gcs_pose=(-615.0, 0.0), seen_assignments=set())
    assert result.uav_id == 1 and result.attempt == 1
    assert result.planner_waypoints['assignment_sha256'] == wp['assignment_sha256']
    return {'task_id': result.task_id, 'uav_id': result.uav_id}


def t_cbba_adapter_duplicate_and_fabricated():
    snap = wg.make_immutable_snapshot(
        wg.WorldGeometry(), mission_id='m', attempt=1, source_hash='a' * 64).record()
    item = {'detection_derived': True, 'accepted': True, 'uav_id': 1, 'attempt': 1,
            'task_id': 'roi_8', 'roi_id': 'roi_8', 'observation_event_ids': ['obs-1'],
            'observation_provenance': [{'enu': [0.0, 0.0]}]}
    seen = set()
    pi.cbba_assignment_adapter(item, mission_id='m', immutable_snapshot=snap,
                               geometry_snapshot=wg.WorldGeometry().geometry_identity(),
                               seen_assignments=seen)
    a = expect_error(lambda: pi.cbba_assignment_adapter(
        item, mission_id='m', immutable_snapshot=snap,
        geometry_snapshot=wg.WorldGeometry().geometry_identity(),
        seen_assignments=seen), 'duplicate assignment')
    fake = dict(item, detection_derived=False)
    b = expect_error(lambda: pi.cbba_assignment_adapter(
        fake, mission_id='m', immutable_snapshot=snap,
        geometry_snapshot=wg.WorldGeometry().geometry_identity(),
        seen_assignments=set()), 'not an accepted detection-derived task')
    return {'duplicate': a, 'fabricated': b}


def t_executor_gate_default_disabled():
    result = pi.executor_gate(approval())
    assert result['authorized'] is False and result['commands_issued'] is False
    return result


def t_executor_gate_invalid_approval():
    bad = approval(gates={g: True for g in pi.REQUIRED_GATES if g != 'G7'})
    return expect_error(lambda: pi.executor_gate(bad, enabled=True),
                        'R1 gates not satisfied')


def t_guarded_v2_evidence_success():
    engine, mid = engine_with_task()
    root = ROOT / 'evidence'
    root.mkdir(parents=True, exist_ok=True)
    geometry = wg.WorldGeometry()
    snap = wg.make_immutable_snapshot(geometry, mission_id=mid, attempt=1,
                                      source_hash='a' * 64).record()
    now = time.time()
    record = ee.create_v2_evidence_file(
        root / 'evidence.json', mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', executor_version='V0',
        producer_id='TEST_ONLY_PRODUCER', verifier_id='INDEPENDENT_VERIFIER',
        verifier_status='VERIFIED', roi_id='roi_8', started_at=now - 10.0,
        completed_at=now - 5.0, timestamp_source='WALL_TIME', clock_domain='WALL_TIME',
        raw_camera_refs=['TEST_ONLY://raw'], roi_detection_refs=['TEST_ONLY://roi'],
        gps_refs=[], evidence_file_path=str(root / 'evidence.json'),
        retention_root=str(root), geometry_snapshot=snap,
        classification=ee.V2_PRODUCTION_CLASSIFICATION)
    execution = {'result': 'COMPLETED', 'evidence': record,
                 'evidence_path': str(root / 'evidence.json')}
    result = pi.guarded_v2_evidence(
        engine, execution, approval_context=approval(),
        approved_retention_root=str(root), test_only=False)
    assert result['accepted'] is True
    return {'accepted': True, 'completion_path': result['completion_path']}


def t_guarded_v2_verifier_failure_and_test_only():
    engine, mid = engine_with_task()
    execution = {'result': 'COMPLETED',
                 'evidence': {'schema_version': ee.V2_SCHEMA, 'verifier_status': 'PENDING'},
                 'evidence_path': str(ROOT / 'x.json')}
    a = expect_error(lambda: pi.guarded_v2_evidence(
        engine, execution, approval_context=approval(),
        approved_retention_root=str(ROOT), test_only=False), 'verifier failure')
    b = expect_error(lambda: pi.guarded_v2_evidence(
        engine, execution, approval_context=approval(),
        approved_retention_root=str(ROOT), test_only=True), 'test_only evidence')
    return {'verifier_failure': a, 'test_only_rejected': b}


def t_landing_adapter_success_and_missing():
    manifest = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0]}}
    now = time.time()
    at_pad = {1: ((0.0, -615.0, -10.0), now)}
    ok = pi.landing_evidence_adapter(
        manifest, at_pad, {'landing_verified': True, 'source': 'INDEPENDENT'},
        uav_id=1, now=now)
    assert ok['landing_verified'] is True and ok['rtl_used'] is False
    missing = pi.landing_evidence_adapter(
        manifest, at_pad, {'command_ack': 0}, uav_id=1, now=now)
    assert missing['landing_verified'] is False
    assert missing['reason'] == 'LANDING_EVIDENCE_INCOMPLETE'
    return {'landing_verified': ok['landing_verified'], 'rtl_used': False,
            'missing_evidence': missing['reason']}


def t_panel_status_adapter():
    false_status = pi.panel_status_adapter({'result': 'COMPLETED'}, None)
    assert false_status['task_execution_verified'] is False
    ok = pi.panel_status_adapter(
        {'result': 'COMPLETED'}, {'status': 'PASS', 'schema': ee.V2_SCHEMA,
                                  'evidence_sha256': 'a' * 64})
    assert ok['mission_state'] == 'COMPLETED' and ok['completed_count'] == 1
    return {'planned_not_completed': True, 'verified_state': ok['mission_state']}


def t_no_pipeline_wiring_and_allowlists():
    pipeline = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission/pipeline.py').read_text()
    for marker in ('r1_pipeline_integration', 'complete_task_with_evidence'):
        assert marker not in pipeline
    assert len(ee.V1_ALLOWED_FIELDS) == 15 and len(ee.V2_ALLOWED_FIELDS) == 35
    assert pi.R1_INTEGRATION_ENABLED is False
    return {'pipeline_unwired': True, 'default_disabled': True,
            'allowlists_preserved': True}


for name, fn in [
    ('camera_adapter_valid', t_camera_adapter_valid),
    ('camera_adapter_altered_image', t_camera_adapter_altered_image),
    ('camera_adapter_stale', t_camera_adapter_stale),
    ('pose_adapter_valid', t_pose_adapter_valid),
    ('pose_adapter_wrong_sysid_and_stale', t_pose_adapter_wrong_sysid_and_stale),
    ('cbba_adapter_valid', t_cbba_adapter_valid),
    ('cbba_adapter_duplicate_and_fabricated', t_cbba_adapter_duplicate_and_fabricated),
    ('executor_gate_default_disabled', t_executor_gate_default_disabled),
    ('executor_gate_invalid_approval', t_executor_gate_invalid_approval),
    ('guarded_v2_evidence_success', t_guarded_v2_evidence_success),
    ('guarded_v2_verifier_failure_and_test_only', t_guarded_v2_verifier_failure_and_test_only),
    ('landing_adapter_success_and_missing', t_landing_adapter_success_and_missing),
    ('panel_status_adapter', t_panel_status_adapter),
    ('no_pipeline_wiring_and_allowlists', t_no_pipeline_wiring_and_allowlists),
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
