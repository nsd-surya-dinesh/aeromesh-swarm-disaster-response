#!/usr/bin/env python3
"""TEST ONLY Phase 1B executor suite updated for the authoritative V2 contract."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_reusable_navigation as nav
import r1_survey_pattern as sp
import r1_survey_executor as ex
import ss_world_geometry as wg
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_phase1b_v2')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_executor_implementation_results.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, exc_type, reason):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def nav_config(**changes):
    params = {
        'runtime_approval_id': 'TEST_ONLY_APPROVAL', 'sysid': 1,
        'endpoint': 'udp:127.0.0.1:14651',
        'approved_endpoints': ('udp:127.0.0.1:14651',), 'timeout_s': 1.0,
    }
    params.update(changes)
    return nav.NavigationConfig(**params)


def metadata_for(retention_dir):
    return {
        'timestamp_source': 'TEST_ONLY_WALL_TIME',
        'clock_domain': 'TEST_ONLY_WALL_TIME',
        'producer_id': 'TEST_ONLY_PRODUCER',
        'verifier_id': 'TEST_ONLY_VERIFIER',
        'verifier_status': 'VERIFIED',
        'classification': 'TEST_ONLY_EXECUTOR_EVIDENCE',
        'retention_root': str(retention_dir),
    }


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('phase1b-test', vehicle_ids=[1, 2, 3, 4]).mission_id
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


def make_assignment(mid, geometry=None, **changes):
    geometry = geometry or wg.WorldGeometry()
    params = {
        'mission_id': mid, 'task_id': 'roi_8', 'uav_id': 1, 'attempt': 1,
        'roi_id': 'roi_8', 'roi_center': (0.0, 0.0), 'roi_radius_m': 20.0,
        'geometry_snapshot': geometry.snapshot(mid, 'a' * 64),
    }
    params.update(changes)
    immutable = wg.make_immutable_snapshot(
        geometry, mission_id=params['mission_id'],
        attempt=params['attempt'], source_hash='a' * 64)
    params['immutable_snapshot'] = immutable.record()
    return ex.ExecutionAssignment(**params)


def camera_ok(assignment):
    return {
        'raw_camera_refs': [f'TEST_ONLY://raw/{assignment.uav_id}_roi_8'],
        'roi_detection_refs': ['TEST_ONLY://detection/roi_8'],
        'observation_event_ids': [f'roi_8_attempt{assignment.attempt}_obs'],
        'gps_refs': [],
        'classification': 'TEST_ONLY_CAMERA_EVIDENCE',
    }


def pose_at_target(uav, point, now):
    return {'sysid': uav, 'position_enu': (point[0], point[1]),
            'timestamp': now, 'valid': True, 'classification': 'TEST_ONLY_POSE'}


def build_executor(geometry=None):
    geometry = geometry or wg.WorldGeometry()
    wrapper = nav.NavigationWrapper(nav_config())
    return geometry, ex.SurveyExecutor(
        geometry, sp.SurveyPatternPlanner(geometry), wrapper,
        executor_id='TEST_ONLY_EXECUTOR')


def run_success(case_name, geometry=None, **assignment_changes):
    engine, mid = engine_with_task()
    geometry, executor = build_executor(geometry)
    assignment = make_assignment(mid, geometry, **assignment_changes)
    retention = ROOT / case_name
    result = executor.execute(
        assignment, engine=engine, pose_provider=pose_at_target,
        camera_provider=camera_ok, retention_dir=retention,
        started_at=1000.0, now=1005.0, evidence_metadata=metadata_for(retention))
    assert result['status'] == 'COMPLETED'
    return engine, mid, geometry, executor, assignment, result


def t_navigation_wrapper_fail_closed():
    wrapper = nav.NavigationWrapper(nav_config())
    a = expect_error(wrapper.connect, nav.NavigationApprovalError,
                     'runtime connection not authorized')
    prepared = wrapper.prepare_command(
        'POSITION_TARGET', {'target_enu': [0, 0]}, mission_id='m', task_id='roi_8',
        uav_id=1, attempt=1)
    b = expect_error(lambda: wrapper.send(prepared), nav.NavigationApprovalError,
                     'command execution not authorized')
    c = expect_error(lambda: nav_config(runtime_approval_id=''),
                     nav.NavigationApprovalError, 'runtime approval configuration missing')
    assert nav.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False, 'dry_run': True}
    return {'connect_rejected': True, 'send_rejected': True, 'ack_is_arrival': False,
            'classification': 'TEST_ONLY', 'detail': [a, b, c]}


def t_localhost_only_enforcement():
    assert nav.is_localhost_endpoint('udp:127.0.0.1:14651')
    assert nav.is_localhost_endpoint('tcp:localhost:14651')
    for endpoint in ('udp:0.0.0.0:14550', 'udp:192.168.1.5:14550',
                     'udp://127.0.0.1:14651', 'udp:*:14651'):
        assert not nav.is_localhost_endpoint(endpoint), endpoint
    rejected = expect_error(lambda: nav_config(endpoint='udp:0.0.0.0:14550'),
                            nav.NavigationError, 'endpoint must be localhost-only')
    return {'localhost_only': True, 'remote_endpoint_rejected': True, 'detail': rejected}


def t_sysid_mismatch():
    wrapper = nav.NavigationWrapper(nav_config())
    rejected = expect_error(lambda: wrapper.confirm_sysid(2), nav.NavigationError,
                            'SYSID mismatch')
    assert wrapper.confirm_sysid(1)['confirmed'] is True
    owner = expect_error(
        lambda: wrapper.validate_assignment(mission_id='m', task_id='roi_8',
                                            uav_id=2, attempt=1),
        nav.NavigationError, 'UAV identity does not match approved navigation SYSID')
    return {'sysid_confirmed': True, 'mismatch_rejected': True,
            'detail': [rejected, owner]}


def t_invalid_endpoint():
    a = expect_error(
        lambda: nav_config(endpoint='udp:127.0.0.1:14651',
                           approved_endpoints=('udp:127.0.0.1:14661',)),
        nav.NavigationError, 'endpoint not present in approved endpoint configuration')
    b = expect_error(
        lambda: nav_config(approved_endpoints=('udp:127.0.0.1:14651',
                                               'udp:0.0.0.0:14550')),
        nav.NavigationError, 'approved endpoint list contains a non-localhost endpoint')
    return {'unapproved_endpoint_rejected': True, 'wildcard_list_rejected': True,
            'detail': [a, b]}


def t_ack_vs_arrival():
    wrapper = nav.NavigationWrapper(nav_config())
    prepared = wrapper.prepare_command(
        'GUIDED', {}, mission_id='m', task_id='roi_8', uav_id=1, attempt=1)
    ack = wrapper.record_ack(prepared, 0, sysid=1, wall_time=1000.0)
    assert ack['proof_of_arrival'] is False
    far = wrapper.verify_arrival(
        target_enu=(0.0, 0.0), observed_enu=(500.0, 500.0), observed_sysid=1,
        observed_time=1000.0, now=1000.1, tolerance_m=2.0, max_age_s=2.0)
    assert far['verified'] is False and far['ack_not_used'] is True
    return {'ack_is_not_arrival': True, 'far_pose_rejected': True,
            'classification': 'TEST_ONLY'}


def t_pose_freshness_arrival_tolerance():
    wrapper = nav.NavigationWrapper(nav_config())
    ok = wrapper.verify_arrival(
        target_enu=(0.0, 0.0), observed_enu=(1.0, 1.0), observed_sysid=1,
        observed_time=1000.0, now=1001.0, tolerance_m=2.0, max_age_s=2.0)
    assert ok['verified'] is True
    outside = wrapper.verify_arrival(
        target_enu=(0.0, 0.0), observed_enu=(3.0, 0.0), observed_sysid=1,
        observed_time=1000.0, now=1001.0, tolerance_m=2.0, max_age_s=2.0)
    assert outside['verified'] is False and outside['reason'] == 'OUTSIDE_TOLERANCE'
    stale = wrapper.verify_arrival(
        target_enu=(0.0, 0.0), observed_enu=(0.0, 0.0), observed_sysid=1,
        observed_time=990.0, now=1001.0, tolerance_m=2.0, max_age_s=2.0)
    assert stale['verified'] is False and stale['reason'] == 'STALE_POSE'
    return {'within_tolerance': True, 'outside_tolerance_rejected': True,
            'stale_pose_rejected': True}


def t_survey_grid_generation():
    geometry, executor = build_executor()
    engine, mid = engine_with_task()
    assignment = make_assignment(mid, geometry)
    plan = executor.planner.plan(
        mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
        roi_center=assignment.roi_center, roi_radius_m=assignment.roi_radius_m,
        geometry_snapshot=assignment.geometry_snapshot, lane_spacing_m=10.0)
    assert len(plan.waypoints) >= 2
    xmin, xmax, ymin, ymax = geometry.effective_mission_boundary()
    assert all(xmin <= x <= xmax and ymin <= y <= ymax for x, y in plan.waypoints)
    return {'waypoint_count': len(plan.waypoints), 'lane_spacing_m': plan.lane_spacing_m,
            'all_inside_boundary': True}


def t_geometry_1000x1000():
    geometry, executor = build_executor()
    assert geometry.world_width_m == 1000.0 and geometry.mission_area_m2() == 1_000_000.0
    assert geometry.world_boundary_m() == (-500.0, 500.0, -500.0, 500.0)
    _, _, _, _, _, result = run_success('geometry_1000')
    return {'area_m2': geometry.mission_area_m2(),
            'route_distance_m': result['plan']['route_distance_m'],
            'baseline': geometry.baseline_id}


def t_geometry_500x500():
    geometry = wg.WorldGeometry(world_width_m=500.0, world_height_m=500.0)
    _, executor = build_executor(geometry)
    engine, mid = engine_with_task()
    assignment = make_assignment(mid, geometry, roi_radius_m=15.0)
    plan = executor.planner.plan(
        mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
        roi_center=assignment.roi_center, roi_radius_m=15.0,
        geometry_snapshot=assignment.geometry_snapshot)
    assert geometry.world_boundary_m() == (-250.0, 250.0, -250.0, 250.0)
    assert geometry.mission_area_m2() == 250_000.0
    assert all(-250.0 <= x <= 250.0 for x, _ in plan.waypoints)
    return {'boundary_m': list(geometry.world_boundary_m()),
            'waypoint_count': len(plan.waypoints)}


def t_larger_rectangular_world():
    geometry = wg.WorldGeometry(world_width_m=2000.0, world_height_m=1000.0)
    _, executor = build_executor(geometry)
    engine, mid = engine_with_task()
    assignment = make_assignment(mid, geometry, roi_radius_m=50.0)
    plan = executor.planner.plan(
        mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
        roi_center=assignment.roi_center, roi_radius_m=50.0,
        geometry_snapshot=assignment.geometry_snapshot)
    assert geometry.world_width_m != geometry.world_height_m
    assert geometry.mission_area_m2() == 2_000_000.0
    assert plan.geometry_snapshot['world_width_m'] == 2000.0
    return {'boundary_m': list(geometry.world_boundary_m()),
            'waypoint_count': len(plan.waypoints)}


def t_boundary_margin_violations():
    geometry = wg.WorldGeometry(boundary_margin_m=50.0)
    geometry.validate()
    _, executor = build_executor(geometry)
    engine, mid = engine_with_task()
    assignment = make_assignment(mid, geometry)
    rejected = expect_error(
        lambda: executor.planner.plan(
            mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
            roi_center=(0.0, 0.0), roi_radius_m=20.0,
            geometry_snapshot=assignment.geometry_snapshot,
            subarea=(-600.0, 600.0, -100.0, 100.0)),
        sp.SurveyPatternError, 'subarea outside configured world boundary')
    assert geometry.mission_boundary_m() == (-450.0, 450.0, -450.0, 450.0)
    return {'mission_boundary_m': list(geometry.mission_boundary_m()),
            'overflow_rejected': True, 'detail': rejected}


def t_roi_coverage_accounting():
    _, _, _, _, _, result = run_success('coverage')
    coverage = result['plan']['coverage']
    assert coverage['covered_cells'] + coverage['unvisited_cells'] == coverage['total_cells']
    assert coverage['claimed_complete_coverage'] is False
    return {'coverage': coverage}


def t_route_feasibility_endurance():
    geometry, executor = build_executor()
    engine, mid = engine_with_task()
    assignment = make_assignment(mid, geometry, roi_radius_m=450.0)
    plan = executor.planner.plan(
        mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
        roi_center=(0.0, 0.0), roi_radius_m=450.0,
        geometry_snapshot=assignment.geometry_snapshot, lane_spacing_m=5.0)
    assert plan.endurance_ok is False
    retention = ROOT / 'endurance_fail'
    result = executor.execute(
        assignment, engine=engine, pose_provider=pose_at_target,
        camera_provider=camera_ok, retention_dir=retention,
        started_at=1000.0, now=1005.0, evidence_metadata=metadata_for(retention))
    assert result['status'] == 'FAILED' and result['reason'] == 'ROUTE_EXCEEDS_ENDURANCE'
    return {'endurance_ok': False, 'reason': result['reason'],
            'duration_s': plan.estimated_duration_s}


def t_task_uav_attempt_identity_mismatch():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    wrong_uav = make_assignment(mid, geometry, uav_id=2)
    a = expect_error(
        lambda: executor.execute(
            wrong_uav, engine=engine, pose_provider=pose_at_target,
            camera_provider=camera_ok, retention_dir=ROOT / 'wrong_uav',
            started_at=1000.0, now=1005.0,
            evidence_metadata=metadata_for(ROOT / 'wrong_uav')),
        ex.ExecutionError, 'UAV ownership mismatch')
    wrong_task = make_assignment(mid, geometry, task_id='other_task')
    b = expect_error(
        lambda: executor.execute(
            wrong_task, engine=engine, pose_provider=pose_at_target,
            camera_provider=camera_ok, retention_dir=ROOT / 'wrong_task',
            started_at=1000.0, now=1005.0,
            evidence_metadata=metadata_for(ROOT / 'wrong_task')),
        ex.ExecutionError, 'mission or task not found')
    return {'wrong_uav_rejected': True, 'wrong_task_rejected': True,
            'detail': [a, b]}


def t_missing_camera_evidence():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    assignment = make_assignment(mid, geometry)
    retention = ROOT / 'no_camera'
    result = executor.execute(
        assignment, engine=engine, pose_provider=pose_at_target,
        camera_provider=lambda _assignment: {}, retention_dir=retention,
        started_at=1000.0, now=1005.0, evidence_metadata=metadata_for(retention))
    assert result['status'] == 'FAILED' and result['reason'] == 'MISSING_CAMERA_EVIDENCE'
    return {'reason': result['reason'], 'task_still_running': True}


def t_missing_pose_evidence():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    assignment = make_assignment(mid, geometry)
    retention = ROOT / 'no_pose'
    result = executor.execute(
        assignment, engine=engine, pose_provider=lambda *_args: None,
        camera_provider=camera_ok, retention_dir=retention,
        started_at=1000.0, now=1005.0, evidence_metadata=metadata_for(retention))
    assert result['status'] == 'FAILED' and result['reason'] == 'MISSING_POSE_EVIDENCE'
    return {'reason': result['reason']}


def t_interrupted_execution():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    assignment = make_assignment(mid, geometry)
    interrupted = lambda *_args: {'interrupted': True, 'valid': True}
    retention = ROOT / 'interrupted'
    result = executor.execute(
        assignment, engine=engine, pose_provider=interrupted,
        camera_provider=camera_ok, retention_dir=retention,
        started_at=1000.0, now=1005.0, evidence_metadata=metadata_for(retention))
    assert result['status'] == 'FAILED' and result['reason'] == 'EXECUTION_INTERRUPTED'
    return {'reason': result['reason'], 'task_still_running': True}


def t_stale_execution_attempt():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    assignment = make_assignment(mid, geometry, attempt=2)
    rejected = expect_error(
        lambda: executor.execute(
            assignment, engine=engine, pose_provider=pose_at_target,
            camera_provider=camera_ok, retention_dir=ROOT / 'stale_attempt',
            started_at=1000.0, now=1005.0,
            evidence_metadata=metadata_for(ROOT / 'stale_attempt')),
        ex.ExecutionError, 'stale execution attempt')
    return {'stale_attempt_rejected': True, 'detail': rejected}


def t_invalid_timestamps():
    engine, mid = engine_with_task()
    geometry, executor = build_executor()
    assignment = make_assignment(mid, geometry)
    a = expect_error(
        lambda: executor.execute(
            assignment, engine=engine, pose_provider=pose_at_target,
            camera_provider=camera_ok, retention_dir=ROOT / 'nan_time',
            started_at=float('nan'), now=1005.0,
            evidence_metadata=metadata_for(ROOT / 'nan_time')),
        ex.ExecutionError, 'started_at must be finite')
    plan = executor.planner.plan(
        mission_id=mid, task_id='roi_8', uav_id=1, attempt=1, roi_id='roi_8',
        roi_center=(0.0, 0.0), roi_radius_m=20.0,
        geometry_snapshot=assignment.geometry_snapshot)
    b = expect_error(
        lambda: executor._build_evidence(
            assignment=assignment, plan=plan, started_at=1005.0,
            completed_at=1000.0, camera=camera_ok(assignment), arrivals=[],
            retention_dir=ROOT / 'bad_order', metadata=metadata_for(ROOT / 'bad_order'),
            result='COMPLETED', reason=None, now=1005.0),
        ex.ExecutionError, 'invalid execution timestamp ordering')
    return {'nonfinite_rejected': True, 'ordering_rejected': True, 'detail': [a, b]}


def t_altered_evidence_hash():
    _, _, _, _, _, result = run_success('altered_hash')
    record = dict(result['evidence'])
    record['canonical_sha256'] = '0' * 64
    Path(result['evidence_path']).write_text(
        json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n',
        encoding='utf-8')
    rejected = expect_error(
        lambda: ex.verify_evidence_record(record, result['evidence_path']),
        ex.ExecutionError, 'evidence SHA256 mismatch')
    return {'altered_hash_rejected': True, 'detail': rejected}


def t_missing_retention_file():
    _, _, _, _, _, result = run_success('missing_retention')
    Path(result['evidence_path']).unlink()
    a = expect_error(
        lambda: ex.verify_evidence_record(result['evidence'], result['evidence_path']),
        ex.ExecutionError, 'evidence retention file unavailable')
    _, executor = build_executor()
    approval = {'approvals_present': True, 'verifier_id': 'TEST_ONLY_VERIFIER',
                'test_only': True}
    b = expect_error(
        lambda: executor.submit_completion(None, result, approval=approval),
        ex.ExecutorApprovalError, 'retained evidence file unavailable')
    return {'retention_missing_rejected': True, 'submission_rejected': True,
            'detail': [a, b]}


def t_guarded_completion_rejection_without_approval():
    engine, mid, geometry, executor, _, result = run_success('no_approval')
    rejected = expect_error(
        lambda: executor.submit_completion(
            engine, result, approval={'approvals_present': False}),
        ex.ExecutorApprovalError, 'operator approvals missing')
    assert engine._missions[mid].tasks[0].status.value == 'running'
    assert engine.progress(mid)['completed'] == 0
    return {'approval_gate_rejected': True, 'task_still_running': True,
            'adapter_not_called': True, 'detail': rejected}


def t_no_unauthorized_live_pipeline_wiring():
    pipeline = (SOURCE / 'pipeline.py').read_text()
    for marker in ('r1_survey_executor', 'r1_reusable_navigation',
                   'complete_task_from_execution_evidence',
                   'complete_task_with_evidence'):
        assert marker not in pipeline, marker
    core = (SOURCE / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    assert '"execution_mode": "BOOKKEEPING_ONLY"' in core
    assert '"executable": False' in core
    assert (SOURCE / 'ss_world_geometry.py').read_text().count('1000.0') >= 2
    return {'live_pipeline_wired': False, 'complete_task_disabled': True,
            'bookkeeping_only': True, 'survey_plan_executable': False,
            'geometry_config_unchanged': True}


for name, fn in [
    ('navigation_wrapper_fail_closed', t_navigation_wrapper_fail_closed),
    ('localhost_only_enforcement', t_localhost_only_enforcement),
    ('sysid_mismatch', t_sysid_mismatch),
    ('invalid_endpoint', t_invalid_endpoint),
    ('ack_vs_arrival', t_ack_vs_arrival),
    ('pose_freshness_arrival_tolerance', t_pose_freshness_arrival_tolerance),
    ('survey_grid_generation', t_survey_grid_generation),
    ('geometry_1000x1000', t_geometry_1000x1000),
    ('geometry_500x500', t_geometry_500x500),
    ('larger_rectangular_world', t_larger_rectangular_world),
    ('boundary_margin_violations', t_boundary_margin_violations),
    ('roi_coverage_accounting', t_roi_coverage_accounting),
    ('route_feasibility_endurance', t_route_feasibility_endurance),
    ('task_uav_attempt_identity_mismatch', t_task_uav_attempt_identity_mismatch),
    ('missing_camera_evidence', t_missing_camera_evidence),
    ('missing_pose_evidence', t_missing_pose_evidence),
    ('interrupted_execution', t_interrupted_execution),
    ('stale_execution_attempt', t_stale_execution_attempt),
    ('invalid_timestamps', t_invalid_timestamps),
    ('altered_evidence_hash', t_altered_evidence_hash),
    ('missing_retention_file', t_missing_retention_file),
    ('guarded_completion_rejection_without_approval', t_guarded_completion_rejection_without_approval),
    ('no_unauthorized_live_pipeline_wiring', t_no_unauthorized_live_pipeline_wiring),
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
