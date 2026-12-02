#!/usr/bin/env python3
"""TEST ONLY: genuine detection-to-completion lifecycle adversarial tests.

Uses one preserved genuine raw camera frame. No ground truth is read and no
runtime evidence is fabricated; V2 completion fixtures are TEST_ONLY evidence
for validation of the guarded boundary only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(ROOT / 'uavsim'))

import pipeline
import r1_genuine_task_lifecycle as life
import r1_execution_evidence as evidence
import r1_pipeline_integration as integration
import ss_world_geometry as wg
import sim_command_bridge as bridge
import run_offline_regressions as runner
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

RAW = (ROOT / 'final_evidence/ss_roi8live_20261125T175722Z/adapter/live/detections/'
       'uav1_frame87_73697e81174f.raw')
TMP = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_task6_lifecycle')
TMP.mkdir(parents=True, exist_ok=True)
OUT = ROOT / 'final_evidence/task6_lifecycle_offline_results.json'
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect(fn, reason, exc=Exception):
    try:
        fn()
    except exc as error:
        assert reason in str(error), (reason, str(error))
        return {'rejected': True, 'reason': str(error)}
    raise AssertionError(f'{reason} not rejected')


def fleet():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
                         'telemetry': f'udp:127.0.0.1:{14650 + 10 * i}',
                         'command': f'127.0.0.1:{14651 + 10 * i}',
                         'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
                         'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195)})
    return {'runtime_manifest': True, 'vehicles': vehicles, 'gcs_pose_enu': (-615.0, 0.0)}


def genuine_frame():
    data = RAW.read_bytes()
    markers, _ = pipeline.detect(data, 'bgr8', 640, 480)
    assert markers and int(markers[0][0]) == 8
    return {'data': data, 'sha256': hashlib.sha256(data).hexdigest(),
            'uav_id': 1, 'camera_id': 0,
            'topic': fleet()['vehicles'][0]['camera_topic'],
            'wall_time': time.time(), 'sim_time_s': 100.0,
            'roi_id': 'roi_8', 'corners': markers[0][1],
            'event_id': 'task6-genuine-obs-8',
            'original_image_path': str(RAW),
            'provenance': {'source': life.PROVENANCE_SOURCE,
                           'detector_parameters': {'dictionary': 'DICT_4X4_50'}}}


def validate(frame=None, **changes):
    value = dict(frame or genuine_frame())
    value.update(changes)
    return life.validate_frame(value, fleet=fleet(), now_wall=time.time(),
                               known_rois={'roi_8'}, seen_event_ids=set())


def engine_with_task():
    engine = GuardedMissionExecutionEngine()
    mid = engine.create_mission('task6-genuine', vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(task_id='roi_8', task_type='survey_roi',
                                     payload={'aruco_id': 8, 'roi_id': 'roi_8'}))
    return engine, mid


def approval(root):
    return {'approval_id': 'TASK6_OFFLINE_APPROVAL', 'scope': 'R1_SIMULATION_ONLY',
            'gates': {f'G{i}': True for i in range(1, 13)},
            'verifier_id': 'OFFLINE_VERIFIER', 'retention_root': str(root),
            'timestamp_source': 'WALL_TIME', 'expiry_utc': '2099-01-01T00:00:00Z'}


def v2_evidence(mid, root, *, uav=1, task='roi_8', attempt=1,
                completed_at=None, event_ids=None, status='VERIFIED'):
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'evidence.json'
    geometry = wg.WorldGeometry()
    snap = wg.make_immutable_snapshot(
        geometry, mission_id=mid, attempt=attempt,
        source_hash='a' * 64).record()
    stamp = time.time() if completed_at is None else float(completed_at)
    record = evidence.create_v2_evidence_file(
        path, mission_id=mid, task_id=task, uav_id=uav, attempt=attempt,
        executor_id='OFFLINE_EXECUTOR', executor_version='OFFLINE_V0',
        producer_id='OFFLINE_PRODUCER', verifier_id='OFFLINE_VERIFIER',
        verifier_status=status, roi_id='roi_8',
        started_at=stamp - 1.0, completed_at=stamp,
        timestamp_source='WALL_TIME', clock_domain='WALL_TIME',
        raw_camera_refs=['OFFLINE://raw/roi_8'],
        roi_detection_refs=['OFFLINE://roi/roi_8'], gps_refs=[],
        evidence_file_path=str(path), retention_root=str(root),
        geometry_snapshot=snap,
        classification=evidence.V2_PRODUCTION_CLASSIFICATION,
        coverage={'covered_cells': 1, 'total_cells': 1,
                  'unvisited_cells': 0, 'claimed_complete_coverage': False})
    record['observation_event_ids'] = list(event_ids or ['task6-genuine-obs-8'])
    record['canonical_sha256'] = evidence.v2_digest(record)
    path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n',
                    encoding='utf-8')
    return path, snap, record


def complete(engine, mid, root, **kwargs):
    os.environ[life.OPTIN_ENV] = '1'
    path, snap, _ = v2_evidence(mid, root, **kwargs)
    return life.guard_completion(
        engine, mission_id=mid, task_id=kwargs.get('task', 'roi_8'),
        uav_id=kwargs.get('uav', 1), attempt=kwargs.get('attempt', 1),
        evidence_path=path, approval=approval(root), retention_root=root,
        observed_event_ids=['task6-genuine-obs-8'], geometry_snapshot=snap,
        fleet=fleet(), seen_completion=set())


# --- tests -------------------------------------------------------------------
def t_genuine_frame_accepted():
    observation = validate()
    assert observation['raw_image_sha256'].startswith('73697e81')
    assert observation['uav_id'] == 1 and observation['roi_id'] == 'roi_8'
    assert observation['ground_truth_read'] is False
    return {'observation_id': observation['observation_id'], 'sha256': observation['raw_image_sha256']}


def t_modified_image_rejected():
    frame = genuine_frame(); frame['data'] = frame['data'][:-1] + bytes([frame['data'][-1] ^ 1])
    return expect(lambda: life.validate_frame(frame, fleet=fleet(), now_wall=time.time()),
                  'image SHA256 mismatch')


def t_wrong_uav_identity_rejected():
    return expect(lambda: validate(uav_id=2), 'camera/UAV identity mismatch')


def t_wrong_camera_topic_rejected():
    return expect(lambda: validate(topic='/other/cam/image_raw'), 'camera topic mismatch')


def t_wrong_roi_rejected():
    return expect(lambda: validate(roi_id='roi_9'), 'ROI identity mismatch')


def t_missing_attestation_rejected():
    return expect(lambda: life.validate_attestation(
        {'verifier_id': 'v', 'trust_root_ref': '', 'procedure_ref': 'p'}),
        'missing verifier fields')


def t_missing_sha256_rejected():
    return expect(lambda: validate(sha256=None), 'image SHA256 mismatch')


def t_altered_sha256_rejected():
    return expect(lambda: validate(sha256='a' * 64), 'image SHA256 mismatch')


def t_stale_timestamp_rejected():
    return expect(lambda: validate(wall_time=time.time() - 60), 'stale or future camera frame')


def t_duplicate_observation_rejected():
    frame = genuine_frame()
    seen = set()
    life.validate_frame(frame, fleet=fleet(), now_wall=time.time(),
                        seen_event_ids=seen)
    return expect(lambda: life.validate_frame(
        frame, fleet=fleet(), now_wall=time.time(), seen_event_ids=seen),
        'duplicate or replayed observation')


def t_placeholder_coordinates_rejected():
    return expect(lambda: validate(corners=[[0, 0], [0, 0], [0, 0], [0, 0]]),
                  'placeholder detection coordinates')


def t_ground_truth_input_rejected():
    return expect(lambda: validate(ground_truth={'rois': []}), 'ground truth input prohibited')


def t_assignment_success_path():
    engine, mid = engine_with_task()
    observation = validate()
    verdict = life.guard_assignment(observation, 'roi_8', engine=engine,
                                    mission_id=mid, expected_uav_id=1)
    assert verdict['status'] == 'ASSIGNED_AND_STARTED'
    task = engine._missions[mid].tasks[0]
    assert task.status.value == 'running' and task.vehicle_id == 1
    return {'status': verdict['status'], 'task_state': task.status.value}


def t_wrong_uav_completion_rejected():
    engine, mid = engine_with_task()
    life.guard_assignment(validate(), 'roi_8', engine=engine, mission_id=mid,
                          expected_uav_id=1)
    os.environ[life.OPTIN_ENV] = '1'
    return expect(lambda: complete(engine, mid, TMP / 'wrong_uav', uav=2), 'task ownership mismatch')


def t_wrong_task_completion_rejected():
    engine, mid = engine_with_task()
    life.guard_assignment(validate(), 'roi_8', engine=engine, mission_id=mid,
                          expected_uav_id=1)
    os.environ[life.OPTIN_ENV] = '1'
    return expect(lambda: complete(engine, mid, TMP / 'wrong_task', task='roi_9'),
                  'mission or task not found')


def t_completion_without_evidence_rejected():
    engine, mid = engine_with_task()
    life.guard_assignment(validate(), 'roi_8', engine=engine, mission_id=mid,
                          expected_uav_id=1)
    os.environ[life.OPTIN_ENV] = '1'
    return expect(lambda: life.guard_completion(
        engine, mission_id=mid, task_id='roi_8', uav_id=1, attempt=1,
        evidence_path=TMP / 'missing.json', approval=approval(TMP),
        retention_root=TMP, fleet=fleet()), 'retained executor evidence missing')


def t_duplicate_completion_rejected():
    engine, mid = engine_with_task()
    life.guard_assignment(validate(), 'roi_8', engine=engine, mission_id=mid,
                          expected_uav_id=1)
    os.environ[life.OPTIN_ENV] = '1'
    root = TMP / 'duplicate'
    path, snap, _ = v2_evidence(mid, root)
    seen = set()
    kwargs = dict(engine=engine, mission_id=mid, task_id='roi_8', uav_id=1,
                  attempt=1, evidence_path=path, approval=approval(root),
                  retention_root=root, geometry_snapshot=snap, fleet=fleet(),
                  seen_completion=seen, observed_event_ids=['task6-genuine-obs-8'])
    first = life.guard_completion(**kwargs)
    assert first['status'] == 'COMPLETION_VERIFIED'
    return expect(lambda: life.guard_completion(**kwargs), 'duplicate completion rejected')


def t_stale_completion_evidence_rejected():
    engine, mid = engine_with_task()
    life.guard_assignment(validate(), 'roi_8', engine=engine, mission_id=mid,
                          expected_uav_id=1)
    os.environ[life.OPTIN_ENV] = '1'
    return expect(lambda: complete(engine, mid, TMP / 'stale',
                                   completed_at=time.time() - 1000),
                  'stale completion evidence')


def t_panel_success_requires_verification():
    pending = life.panel_status(False, 'RUNNING')
    aborted = life.panel_status(False, 'ABORTED')
    done = life.panel_status(True, 'COMPLETED')
    assert not pending['success'] and not aborted['success'] and done['success']
    return {'pending': pending['status'], 'aborted': aborted['status'],
            'completed': done['status']}


def t_summary_consistency():
    good = life.summary_consistency({'task_execution_verified': True},
                                    {'task_execution_verified': True})
    bad = life.summary_consistency({'task_execution_verified': True},
                                   {'task_execution_verified': False})
    assert good['consistent'] is True and bad['consistent'] is False
    return {'consistent': True, 'mismatch_detected': True}


def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


def t_official_files_unchanged():
    world = hashlib.sha256((ROOT / 'uavsim/build/worlds/rescue.sdf').read_bytes()).hexdigest()
    scenario = hashlib.sha256((ROOT / 'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world == '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world': world, 'scenario': scenario}


def t_chain_audit():
    pipe = (BASE / 'pipeline.py').read_text()
    core = (BASE / 'mission_core.py').read_text()
    panel = (BASE / 'control_panel.py').read_text()
    assert 'r1_genuine_task_lifecycle as lifecycle' in pipe
    assert 'def complete_task_with_evidence' in core
    assert 'def update_mission_engine' in panel
    return {'pipeline_gate': True, 'guarded_completion': True, 'panel': True}


def t_default_disabled():
    os.environ.pop(life.OPTIN_ENV, None)
    assert life.ENABLED is False and life.lifecycle_requested() is False
    return {'default': 'disabled'}


def t_runner_includes_suite():
    names = [n for n, _ in runner.TESTS]
    assert 'r1_task6_lifecycle' in names
    assert runner.EXPECTED_CHECKS['r1_task6_lifecycle'] == 25
    return {'suite_count': len(names)}


CASES = [
 ('genuine_frame_accepted', t_genuine_frame_accepted),
 ('modified_image_rejected', t_modified_image_rejected),
 ('wrong_uav_identity_rejected', t_wrong_uav_identity_rejected),
 ('wrong_camera_topic_rejected', t_wrong_camera_topic_rejected),
 ('wrong_roi_rejected', t_wrong_roi_rejected),
 ('missing_attestation_rejected', t_missing_attestation_rejected),
 ('missing_sha256_rejected', t_missing_sha256_rejected),
 ('altered_sha256_rejected', t_altered_sha256_rejected),
 ('stale_timestamp_rejected', t_stale_timestamp_rejected),
 ('duplicate_observation_rejected', t_duplicate_observation_rejected),
 ('placeholder_coordinates_rejected', t_placeholder_coordinates_rejected),
 ('ground_truth_input_rejected', t_ground_truth_input_rejected),
 ('assignment_success_path', t_assignment_success_path),
 ('wrong_uav_completion_rejected', t_wrong_uav_completion_rejected),
 ('wrong_task_completion_rejected', t_wrong_task_completion_rejected),
 ('completion_without_evidence_rejected', t_completion_without_evidence_rejected),
 ('duplicate_completion_rejected', t_duplicate_completion_rejected),
 ('stale_completion_evidence_rejected', t_stale_completion_evidence_rejected),
 ('panel_success_requires_verification', t_panel_success_requires_verification),
 ('summary_consistency', t_summary_consistency),
 ('physical_safety_unchanged', t_physical_safety_unchanged),
 ('official_files_unchanged', t_official_files_unchanged),
 ('chain_audit', t_chain_audit),
 ('default_disabled', t_default_disabled),
 ('runner_includes_suite', t_runner_includes_suite),
]

for name, fn in CASES:
    check(name, fn)
os.environ.pop(life.OPTIN_ENV, None)
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS),
                                       'passed': sum(1 for r in RESULTS if r['status'] == 'PASS'),
                                       'failed': sum(1 for r in RESULTS if r['status'] == 'FAIL')}},
                          indent=2, sort_keys=True))
for item in RESULTS:
    print(item['status'], item['name'], str(item['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', sum(1 for r in RESULTS if r['status'] == 'PASS'),
      'FAIL', sum(1 for r in RESULTS if r['status'] == 'FAIL'))
if any(item['status'] != 'PASS' for item in RESULTS):
    raise SystemExit(1)
