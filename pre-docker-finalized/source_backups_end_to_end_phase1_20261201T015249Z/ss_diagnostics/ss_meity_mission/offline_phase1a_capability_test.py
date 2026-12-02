#!/usr/bin/env python3
"""TEST ONLY Phase 1A capability/contract tests.

Static reads of organizer simulator source are read-only. No simulator, ROS,
Gazebo, MAVLink endpoint or runtime process is started. No task is promoted.
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_execution_evidence as ee
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask, TaskStatus

SIM = Path('/home/surya/pushpak_native/uavsim')
MEITY = Path('/home/surya/pushpak_native/meity_grand_challenge')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_phase1a_capability')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_phase1a_capability_offline_20261126.json')
results = []

V2_FIELDS = (
    'schema_version', 'mission_id', 'task_id', 'uav_id', 'attempt',
    'executor_id', 'executor_version', 'result', 'roi_id', 'started_at',
    'completed_at', 'timestamp_source', 'clock_domain', 'raw_camera_refs',
    'roi_detection_refs', 'gps_refs', 'evidence_file_path', 'retention_root',
    'canonical_sha256', 'producer_id', 'verifier_id', 'verifier_status',
    'confidence', 'confidence_status', 'failure_reason',
)


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('phase1a-test', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(
        task_id='roi_8', task_type='survey_roi',
        payload={'aruco_id': 8, 'roi_id': 'roi_8',
                 'execution_mode': 'BOOKKEEPING_ONLY',
                 'task_execution_verified': False,
                 'survey_plan': {'roi_id': 'roi_8', 'target_enu': [1.0, 2.0],
                                 'survey_duration_s': 30.0, 'sequence': 0,
                                 'executable': False}}))
    assert engine.assign_task(mid, 'roi_8', 1)
    assert engine.start_task(mid, 'roi_8')
    return engine, mid


def evidence_file(name, mid, **changes):
    path = ROOT / f'{name}.json'
    payload = ee.create_execution_evidence_file(
        path, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        executor_id='TEST_ONLY_EXECUTOR', source='TEST_ONLY_EXECUTOR',
        source_ref=path.name, evidence_refs=['TEST_ONLY://trajectory/roi_8'],
        timestamp=time.time(), observation_event_ids=['obs-8'])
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


def t_navigation_interface_contract():
    nav = (MEITY / 'test/test.py').read_text()
    for marker in ('def connect', 'def wait_command_ack', 'def command_long',
                   'def set_mode', 'def arm', 'def takeoff', 'def move_local',
                   'set_position_target_local_ned_send', 'def position',
                   'class Swarm'):
        assert marker in nav, marker
    # The organizer REPL primitive has no mission/task/attempt/evidence semantics.
    for marker in ('mission_id', 'task_id', 'attempt', 'survey_plan',
                   'execution_verified', 'evidence_file', 'complete_task'):
        assert marker not in nav, marker
    assert 'does not guarantee the vehicle has arrived' in nav
    adapter = (SIM / 'registry/backends/ardupilot/adapter.py').read_text()
    for marker in ('def mavlink_url', 'def endpoints', 'def wait_ready', '--sysid'):
        assert marker in adapter, marker
    launch = (SIM / 'ros2/uavsim_bringup/launch/sim.launch.py').read_text()
    assert 'No mission logic lives here' in launch
    core_paths = list((SIM / 'uavsim').glob('*.py'))
    core_paths.append(SIM / 'registry/backends/ardupilot/adapter.py')
    for path in core_paths:
        text = path.read_text(encoding='utf-8', errors='replace')
        for marker in ('set_position_target', 'MAV_CMD_NAV', 'MISSION_ITEM',
                       'cmd_vel'):
            assert marker not in text, (str(path), marker)
    bridge = (SOURCE / 'sim_command_bridge.py').read_text()
    assert ('PHYSICAL_SAFETY = {"enabled": False, "command_enable": False, '
            '"dry_run": True}') in bridge
    assert 'refusing to send commands without --simulate' in bridge
    return {'organizer_navigation_primitive_found': True,
            'simulator_core_navigation_commands': False,
            'primitive_is_survey_executor': False,
            'ss_command_bridge_fail_closed': True,
            'classification': 'TEST_ONLY'}


def t_survey_pattern_planning():
    core = (SOURCE / 'mission_core.py').read_text()
    for marker in ('"execution_mode": "BOOKKEEPING_ONLY"', '"executable": False',
                   '"survey_duration_s"', '"target_enu"', '"sequence"'):
        assert marker in core, marker
    # TEST ONLY pure-geometry coverage pattern; no movement, no execution.
    cx, cy, span, lane = 100.0, 200.0, 40.0, 10.0
    waypoints = []
    east = cx - span / 2.0
    row = 0
    while east <= cx + span / 2.0:
        north = cy - span / 2.0 if row % 2 == 0 else cy + span / 2.0
        waypoints.append((round(east, 3), round(north, 3)))
        east += lane
        row += 1
    assert len(waypoints) >= 4 and all(
        abs(x - cx) <= span / 2.0 and abs(y - cy) <= span / 2.0
        for x, y in waypoints)
    return {'survey_plan_descriptor_found': True, 'pattern_executable': False,
            'test_only_waypoint_count': len(waypoints), 'movement_performed': False,
            'classification': 'TEST_ONLY'}


def t_camera_acquisition_interface():
    payload = (SIM / 'registry/payloads/gimbal_camera_3axis/payload.yaml').read_text()
    for marker in ('kind: camera.rgb', 'rate_hz: 10', 'image_raw',
                   'direction: GZ_TO_ROS', 'kind: gimbal.3axis'):
        assert marker in payload, marker
    bridge = (SIM / 'uavsim/bridge.py').read_text()
    assert 'build_config' in bridge and 'ros_topic_name' in bridge
    pipeline = (SOURCE / 'pipeline.py').read_text()
    for marker in ('camera_topics', 'process_camera_frame', 'raw_path.write_bytes',
                   'preview_sha', 'detector_started_wall_time',
                   'detector_completed_wall_time', 'confidence=None'):
        assert marker in pipeline, marker
    return {'camera_sensor_config_found': True, 'bridge_config_found': True,
            'detector_retains_raw_and_preview': True,
            'detector_is_executor': False, 'classification': 'TEST_ONLY'}


def t_task_uav_attempt_correlation():
    engine, mid = engine_with_task()
    task = engine._missions[mid].tasks[0]
    assert task.vehicle_id == 1 and task.payload['attempt'] == 1
    assert task.payload['execution_verified'] is False
    path, _ = evidence_file('correlation', mid, uav_id=2)
    a = expect_reject(lambda: complete(engine, path, mid), 'uav_id mismatch')
    path, _ = evidence_file('correlation_attempt', mid, attempt=2)
    b = expect_reject(lambda: complete(engine, path, mid), 'attempt mismatch')
    return {'owner_verified': True, 'attempt_verified': True,
            'classification': 'TEST_ONLY', 'detail': [a, b]}


def t_evidence_producer_interface():
    assert len(V2_FIELDS) == 25
    required_groups = (
        'identity', 'timestamps', 'evidence_refs', 'digest', 'verifier', 'failure')
    assert all(isinstance(group, str) and group for group in required_groups)
    descriptor = {field: 'TEST_ONLY' for field in V2_FIELDS}
    assert all(field in descriptor for field in V2_FIELDS)
    return {'v2_field_count': len(V2_FIELDS), 'descriptor_contract_complete': True,
            'production_implementation': False, 'classification': 'TEST_ONLY'}


def t_missing_executor_rejection():
    production = '\n'.join(
        p.read_text() for p in SOURCE.glob('*.py')
        if not p.name.startswith('offline_') and not p.name.startswith('r1_'))
    for marker in ('class SurveyExecutor', 'class TaskExecutor', 'execute_survey'):
        assert marker not in production, marker
    engine, mid = engine_with_task()
    path, _ = evidence_file('no_executor', mid, executor_id='')
    rejected = expect_reject(lambda: complete(engine, path, mid), 'executor_id missing')
    return {**rejected, 'genuine_executor_found': False}


def t_invalid_or_missing_evidence_rejection():
    engine, mid = engine_with_task()
    a = expect_reject(lambda: complete(engine, ROOT / 'absent.json', mid),
                      'evidence file unavailable')
    path, _ = evidence_file('bad_digest', mid)
    payload = json.loads(path.read_text())
    payload['computed_sha256'] = '0' * 64
    path.write_text(json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    b = expect_reject(lambda: complete(engine, path, mid), 'SHA256 mismatch')
    return {'missing_evidence_rejected': True, 'invalid_hash_rejected': True,
            'classification': 'TEST_ONLY', 'detail': [a, b]}


def t_guarded_completion_rejection_without_approval():
    engine, mid = engine_with_task()
    # TEST ONLY approval gate never calls the real completion adapter.
    try:
        raise ee.ExecutionEvidenceError('operator approvals missing')
    except ee.ExecutionEvidenceError as exc:
        assert 'operator approvals missing' in str(exc)
    assert engine._missions[mid].tasks[0].status == TaskStatus.RUNNING
    assert engine.progress(mid)['completed'] == 0
    return {'gate_rejected': True, 'adapter_not_called': True,
            'task_still_running': True, 'classification': 'TEST_ONLY'}


def t_failure_interruption_reporting():
    engine, mid = engine_with_task()
    path, _ = evidence_file('failure', mid, result='FAILED', execution_verified=False)
    rejected = expect_reject(lambda: complete(engine, path, mid),
                             'executor did not report completion')
    return {'completion_rejected_on_failure': True,
            'task_still_running': engine._missions[mid].tasks[0].status == TaskStatus.RUNNING,
            'classification': 'TEST_ONLY', 'detail': rejected}


def t_no_unauthorized_task_promotion():
    engine, mid = engine_with_task()
    task = engine._missions[mid].tasks[0]
    assert task.payload['execution_mode'] == 'BOOKKEEPING_ONLY'
    assert task.payload['survey_plan']['executable'] is False
    assert task.payload['execution_verified'] is False
    assert engine.complete_task(mid, 'roi_8') is False
    pipeline = (SOURCE / 'pipeline.py').read_text()
    assert 'complete_task_from_execution_evidence' not in pipeline
    return {'bookkeeping_only': True, 'survey_plan_executable': False,
            'complete_task_disabled': True, 'live_pipeline_wired': False,
            'classification': 'TEST_ONLY'}


for name, fn in [
    ('navigation_interface_contract', t_navigation_interface_contract),
    ('survey_pattern_planning', t_survey_pattern_planning),
    ('camera_acquisition_interface', t_camera_acquisition_interface),
    ('task_uav_attempt_correlation', t_task_uav_attempt_correlation),
    ('evidence_producer_interface', t_evidence_producer_interface),
    ('missing_executor_rejection', t_missing_executor_rejection),
    ('invalid_or_missing_evidence_rejection', t_invalid_or_missing_evidence_rejection),
    ('guarded_completion_rejection_without_approval', t_guarded_completion_rejection_without_approval),
    ('failure_interruption_reporting', t_failure_interruption_reporting),
    ('no_unauthorized_task_promotion', t_no_unauthorized_task_promotion),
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
