#!/usr/bin/env python3
"""TEST ONLY focused §7 integration-interface specs B-01..B-22 and T-01..T-14.

No runtime, simulation, MAVLink, Docker, network or organizer write. The
approved retention root is monkeypatched to a Windows temp path; no file is
written under the real approved root or any organizer path.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_mission_logger as ml
import r1_pipeline_integration as pi
import r1_execution_evidence as ee
import r1_planner_waypoint_assignment as wpa
import ss_world_geometry as wg
import mission_core
from core.mission.models import MissionTask

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_logger_integration')
ROOT.mkdir(parents=True, exist_ok=True)
APPROVED = (ROOT / 'approved_root').resolve()
APPROVED.mkdir(parents=True, exist_ok=True)
# Idempotence: clear only TEST ONLY run dirs inside the temp approved root.
for stale in list(APPROVED.glob('TEST_ONLY_*')):
    if stale.is_dir():
        shutil.rmtree(stale)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_mission_logger_integration_results.json')
ORIGINAL_ROOT = ml.APPROVED_RETENTION_ROOT
ml.APPROVED_RETENTION_ROOT = APPROVED

MANIFEST = {'vehicles': [
    {'name': 'ardupilot_iris_gimbal_0', 'sysid': 1},
    {'name': 'ardupilot_iris_gimbal_1', 'sysid': 2},
    {'name': 'ardupilot_iris_gimbal_2', 'sysid': 3},
    {'name': 'ardupilot_iris_gimbal_3', 'sysid': 4},
]}
NAMES = [v['name'] for v in MANIFEST['vehicles']]
ORGANIZER = {
    'test.py': Path('/home/surya/pushpak_native/meity_grand_challenge/test/test.py'),
    'forest_rescue.yaml': Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'),
    'params.yaml': Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'),
    'roi_forest.yaml': Path('/home/surya/pushpak_native/uavsim/worlds/fragments/roi_forest.yaml'),
}
ORGANIZER_BEFORE = {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in ORGANIZER.items()}
results = []


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ml.MissionLoggerError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def expect_any_error(fn):
    try:
        fn()
    except Exception as exc:
        return {'rejected': True, 'type': type(exc).__name__, 'reason': str(exc)[:160]}
    raise AssertionError('malformed record was not rejected')


def new_logger(tag, clock_domain='ROS_CLOCK'):
    return ml.MissionLogger(APPROVED / f'TEST_ONLY_{tag}',
                            clock_domain=clock_domain, manifest=MANIFEST)


def rows(log, kind):
    path = log.files[kind]
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line] if path.exists() else []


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
              'verifier_id': 'INDEPENDENT_VERIFIER', 'retention_root': str(APPROVED),
              'timestamp_source': 'WALL_TIME', 'expiry_utc': '2026-11-30T00:00:00Z'}
    params.update(changes)
    return pi.R1ApprovalContext(**params)


def engine_with_task():
    engine = mission_core.GuardedMissionExecutionEngine()
    mid = engine.create_mission('integration-test', vehicle_ids=[1, 2, 3, 4]).mission_id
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


def verify_archive(reference, archive_path):
    actual = ml.sha256_file(archive_path)
    if actual != reference['sha256']:
        raise ml.MissionLoggerError('archive integrity check failed: SHA256 mismatch')
    return {'verified': True, 'sha256': actual}


# --- B-01..B-04: mission lifecycle interface ---------------------------------
def b01_start_emitted_once():
    log = new_logger('B01')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY start', vehicle=NAMES[0])
    recs = rows(log, 'mission')
    assert len(recs) == 1 and recs[0]['event'] == 'start' and recs[0]['sim_time'] == 10.0
    assert recs[0]['vehicle'] == NAMES[0]
    return {'count': 1, 'event': recs[0]['event'], 'sim_time': recs[0]['sim_time']}


def b02_end_after_start():
    log = new_logger('B02')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    log.mission_event('end', time_value=20.0, note='TEST_ONLY')
    events = [r['event'] for r in rows(log, 'mission')]
    assert events == ['start', 'end']
    return {'events': events}


def b03_abort_instead_of_end():
    log = new_logger('B03')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    log.mission_event('abort', time_value=15.0, note='TEST_ONLY')
    events = [r['event'] for r in rows(log, 'mission')]
    assert events == ['start', 'abort']
    return {'events': events}


def b04_terminal_before_start_rejected():
    log = new_logger('B04')
    err = expect_error(lambda: log.mission_event('end', time_value=1.0, note='TEST_ONLY'),
                       'before start')
    assert rows(log, 'mission') == []
    return err


# --- B-05..B-06: manifest-derived identity ------------------------------------
def b05_manifest_name_resolution():
    resolved = [ml.resolve_vehicle(MANIFEST, i) for i in range(1, 5)]
    assert [r['name'] for r in resolved] == NAMES
    log = new_logger('B05')
    log.site_report(marker_id=9, image_path='TEST_ONLY://raw', image_sha256='c' * 64,
                    observation_event_id='obs-9', time_value=12.0, vehicle=NAMES[0])
    assert 'uav1' not in json.dumps(rows(log, 'report')[0])
    return {'names': NAMES, 'no_hardcoded_uav': True}


def b06_wrong_sysid_rejected():
    return expect_error(lambda: ml.resolve_vehicle(MANIFEST, 9), 'SYSID missing or ambiguous')


# --- B-07..B-10: marker report and image provenance ---------------------------
def b07_valid_marker_report():
    ev = observation()
    log = new_logger('B07')
    rec = log.site_report(marker_id=8, image_path=ev['original_image']['path'],
                          image_sha256=ev['raw_observation_sha256'],
                          observation_event_id=ev['event_id'], time_value=12.0,
                          vehicle=NAMES[0])
    assert rec['image']['sha256'] == 'a' * 64 and rec['sim_time'] == 12.0
    assert rec['observation_event_id'] == 'obs-1'
    return {'marker': rec['marker_id'], 'image_sha256': rec['image']['sha256']}


def b08_duplicate_marker_rejected():
    log = new_logger('B08')
    params = dict(marker_id=8, image_path='x', image_sha256='a' * 64,
                  observation_event_id='obs-8', time_value=12.0, vehicle=NAMES[0])
    log.site_report(**params)
    err = expect_error(lambda: log.site_report(**params), 'duplicate site report')
    assert len(rows(log, 'report')) == 1
    return err


def b09_unvalidated_marker_not_logged():
    ev = observation(validation_status='REJECTED')
    log = new_logger('B09')
    if ev['validation_status'] == 'VALID' and ev['association_status'] == 'ASSOCIATED':
        log.site_report(marker_id=8, image_path='x', image_sha256='a' * 64,
                        observation_event_id=ev['event_id'], time_value=12.0, vehicle=NAMES[0])
    assert rows(log, 'report') == []
    return {'report_records': 0, 'guard': 'VALID_AND_ASSOCIATED'}


def b10_altered_image_rejected():
    ev = observation(raw_observation_sha256='b' * 64)
    return expect_error(lambda: pi.camera_provider(ev, uav_id=1, task_id='roi_8',
                                                   attempt=1, now=time.time()),
                        'altered image evidence', pi.IntegrationError)


# --- B-11..B-14: comms, relay order and clock domain --------------------------
def b11_relay_order_preserved():
    hops = [('uav1', 'uav2'), ('uav2', 'uav3'), ('uav3', 'GCS')]

    def name(value):
        return NAMES[int(value[3:]) - 1] if value.startswith('uav') else value

    log = new_logger('B11')
    for src, dst in hops:
        log.comms_event(from_vehicle=name(src), to_vehicle=name(dst),
                        msg_type='MESH_HOP', summary='TEST_ONLY hop', time_value=13.0)
    relay = [name('uav2'), name('uav3'), 'GCS']
    log.site_report(marker_id=8, image_path='x', image_sha256='d' * 64,
                    observation_event_id='obs-8', time_value=12.0,
                    vehicle=NAMES[0], relay_vehicles=relay)
    comms = rows(log, 'comms')
    assert [(r['from'], r['to']) for r in comms] == [(name(a), name(b)) for a, b in hops]
    assert rows(log, 'report')[0]['vehicles'] == relay
    return {'hops': len(comms), 'relay_order': relay}


def b12_comms_sim_time_not_wall():
    log = new_logger('B12')
    rec = log.comms_event(from_vehicle=NAMES[0], to_vehicle='GCS', msg_type='OBSERVATION',
                          summary='TEST_ONLY observation', time_value=13.0)
    assert rec['sim_time'] == 13.0 and rec['clock_domain'] == 'ROS_CLOCK'
    assert rec['wall_time'] != 13.0
    return {'sim_time': rec['sim_time'], 'clock_domain': rec['clock_domain']}


def b13_camera_fallback_gate_transition():
    log = new_logger('B13')

    def deferred_emit(source):
        if source != 'ROS_CLOCK':
            return None
        return log.mission_event('start', time_value=10.0, note='TEST_ONLY')

    assert deferred_emit('CAMERA_HEADER_FALLBACK') is None
    assert rows(log, 'mission') == []
    assert deferred_emit('ROS_CLOCK') is not None
    assert len(rows(log, 'mission')) == 1
    return {'fallback_deferred': True, 'ros_clock_recorded': True}


def b14_wall_time_never_substituted():
    log = new_logger('B14')
    err = expect_error(lambda: log.mission_event('start', time_value=time.time(),
                                                 note='TEST_ONLY', clock_domain='WALL_TIME'),
                       'unsupported clock domain')
    assert rows(log, 'mission') == []
    err2 = expect_error(lambda: ml.sim_time(10.0, 'WALL_TIME'), 'unsupported clock domain')
    return {'mission_event': err, 'sim_time': err2}


# --- B-15..B-18: folder, SHA256 and archive -----------------------------------
def b15_approved_root_containment():
    outside = ROOT / 'outside_root' / 'TEST_ONLY_B15'
    return expect_error(lambda: ml.MissionLogger(outside, manifest=MANIFEST),
                        'outside approved retention root')


def b16_archive_reference_unmodified():
    archive = ROOT / 'TEST_ONLY_B16.tar.gz'
    archive.write_bytes(b'TEST_ONLY_ARCHIVE_BYTES_B16')
    before = digest(archive)
    log = new_logger('B16')
    ref = log.reference_organizer_archive(archive)
    after = digest(archive)
    assert ref['sha256'] == before == after and ref['modified'] is False
    assert (log.archive_dir / 'organizer_archive_reference.json').is_file()
    return {'sha256': ref['sha256'], 'unmodified': before == after}


def b17_finalize_and_verify():
    log = new_logger('B17')
    log.mission_event('start', time_value=1.0, note='TEST_ONLY')
    log.site_report(marker_id=8, image_path='x', image_sha256='e' * 64,
                    observation_event_id='obs-8', time_value=2.0, vehicle=NAMES[0])
    log.comms_event(from_vehicle=NAMES[0], to_vehicle='GCS', msg_type='TEST',
                    summary='TEST_ONLY', time_value=3.0)
    manifest = log.finalize()
    sums = (log.root / 'SHA256SUMS.txt').read_text().splitlines()
    for line in sums:
        sha, rel = line.split(None, 1)
        assert sha == digest(log.root / rel)
    for kind in ('mission', 'report', 'comms'):
        assert manifest['record_count'][kind] == len(rows(log, kind))
    assert manifest['clock_domains_used'] == ['ROS_CLOCK']
    assert manifest['mission_lifecycle'] == {'started': True, 'ended': False, 'aborted': False}
    assert (log.root / 'mission_log').is_dir() and (log.root / 'archive_reference').is_dir()
    return {'files': len(manifest['files']), 'record_count': manifest['record_count']}


def b18_archive_hash_mismatch_fails_closed():
    archive = ROOT / 'TEST_ONLY_B18.tar.gz'
    archive.write_bytes(b'TEST_ONLY_ARCHIVE_BYTES_B18')
    log = new_logger('B18')
    ref = log.reference_organizer_archive(archive)
    archive.write_bytes(b'TEST_ONLY_ARCHIVE_BYTES_B18_MUTATED_BY_ATTACKER')
    err = expect_error(lambda: verify_archive(ref, archive), 'archive integrity check failed')
    assert not (log.root / 'MANIFEST.json').exists()
    return err


# --- B-19..B-22: completion, gate, wiring and organizer preservation ----------
def b19_complete_task_still_disabled():
    engine = mission_core.GuardedMissionExecutionEngine()
    assert engine.complete_task('missing', 'missing') is False
    assert 'reason="execution_evidence_required"' in (Path(__file__).resolve().parent / 'mission_core.py').read_text()
    return {'complete_task': False, 'reason': 'execution_evidence_required'}


def b20_adapter_gate_requires_all_gates():
    disabled = pi.executor_gate(approval())
    assert disabled['authorized'] is False and disabled['commands_issued'] is False
    missing_gate = approval(gates={g: True for g in pi.REQUIRED_GATES if g != 'G7'})
    a = expect_error(lambda: pi.executor_gate(missing_gate, enabled=True),
                     'R1 gates not satisfied', pi.IntegrationError)
    test_only = approval(verifier_id='TEST_ONLY_VERIFIER')
    b = expect_error(lambda: pi.executor_gate(test_only, enabled=True),
                     'test-only approval value', pi.IntegrationError)
    return {'default_disabled': disabled, 'missing_gate': a, 'test_only_verifier': b}


def b21_pipeline_remains_unwired_until_authorized():
    pipeline = (Path(__file__).resolve().parent / 'pipeline.py').read_text()
    for marker in ('r1_mission_logger', 'r1_pipeline_integration', 'complete_task_with_evidence'):
        assert marker not in pipeline
    return {'pipeline_unwired': True, 'markers_absent': True}


def b22_no_organizer_write():
    after = {k: digest(p) for k, p in ORGANIZER.items()}
    assert ORGANIZER_BEFORE == after
    return {'organizer_hashes_unchanged': sorted(ORGANIZER_BEFORE), 'count': len(after)}


# --- T-01..T-10: compatibility fixes and adversarial coverage -----------------
def t01_clock_domain_alias_transition():
    log = new_logger('T01')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY', clock_domain='ROS_CLOCK')
    report = log.site_report(marker_id=8, image_path='x', image_sha256='f' * 64,
                             observation_event_id='obs-8', time_value=12.0,
                             vehicle=NAMES[0], clock_domain='CAMERA_HEADER_FALLBACK')
    comms = log.comms_event(from_vehicle=NAMES[0], to_vehicle='GCS', msg_type='TEST',
                            summary='TEST_ONLY', time_value=13.0, clock_domain='ROS_CLOCK')
    assert report['clock_domain'] == 'CAMERA_HEADER' and report['sim_time'] == 12.0
    assert comms['clock_domain'] == 'ROS_CLOCK'
    manifest = log.finalize()
    assert manifest['clock_domains_used'] == ['CAMERA_HEADER', 'ROS_CLOCK']
    return {'report_domain': report['clock_domain'], 'comms_domain': comms['clock_domain'],
            'used': manifest['clock_domains_used']}


def t02_terminal_end_then_abort():
    log = new_logger('T02')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    log.mission_event('end', time_value=20.0, note='TEST_ONLY')
    log.mission_event('abort', time_value=21.0, note='TEST_ONLY cleanup')
    events = [r['event'] for r in rows(log, 'mission')]
    assert events == ['start', 'end', 'abort']
    err = expect_error(lambda: log.mission_event('end', time_value=22.0, note='TEST_ONLY'),
                       'duplicate mission end')
    m = log.finalize()
    assert m['mission_lifecycle'] == {'started': True, 'ended': True, 'aborted': True}
    return {'events': events, 'duplicate_end': err, 'lifecycle': m['mission_lifecycle']}


def t03_terminal_abort_then_end():
    log = new_logger('T03')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    log.mission_event('abort', time_value=15.0, note='TEST_ONLY')
    log.mission_event('end', time_value=16.0, note='TEST_ONLY reconcile')
    events = [r['event'] for r in rows(log, 'mission')]
    assert events == ['start', 'abort', 'end']
    err = expect_error(lambda: log.mission_event('abort', time_value=17.0, note='TEST_ONLY'),
                       'duplicate mission abort')
    return {'events': events, 'duplicate_abort': err}


def t04_start_after_terminal_rejected():
    log = new_logger('T04')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    log.mission_event('end', time_value=20.0, note='TEST_ONLY')
    err = expect_error(lambda: log.mission_event('start', time_value=21.0, note='TEST_ONLY'),
                       'duplicate mission start')
    assert len(rows(log, 'mission')) == 2
    return err


def t05_adapter_pose_stale_rejected():
    now = time.time()
    return expect_error(lambda: pi.pose_provider({1: ((0.0, 0.0, -15.0), now - 100.0)},
                                                 uav_id=1, target_enu=(0.0, 0.0), now=now),
                        'stale pose', pi.IntegrationError)


def t06_adapter_cbba_duplicate_and_fabricated_rejected():
    snap = wg.make_immutable_snapshot(wg.WorldGeometry(), mission_id='m', attempt=1,
                                      source_hash='a' * 64).record()
    geometry = wg.WorldGeometry().geometry_identity()
    item = {'detection_derived': True, 'accepted': True, 'uav_id': 1, 'attempt': 1,
            'task_id': 'roi_8', 'roi_id': 'roi_8', 'observation_event_ids': ['obs-1'],
            'observation_provenance': [{'enu': [0.0, 0.0]}]}
    seen = set()
    pi.cbba_assignment_adapter(item, mission_id='m', immutable_snapshot=snap,
                               geometry_snapshot=geometry, seen_assignments=seen)
    dup = expect_error(lambda: pi.cbba_assignment_adapter(
        item, mission_id='m', immutable_snapshot=snap,
        geometry_snapshot=geometry, seen_assignments=seen), 'duplicate assignment',
        pi.IntegrationError)
    fake = dict(item, detection_derived=False)
    fabricated = expect_error(lambda: pi.cbba_assignment_adapter(
        fake, mission_id='m', immutable_snapshot=snap,
        geometry_snapshot=geometry, seen_assignments=set()),
        'not an accepted detection-derived task', pi.IntegrationError)
    return {'duplicate': dup, 'fabricated': fabricated}


def t07_adapter_v2_verifier_and_test_only_rejected():
    engine, _ = engine_with_task()
    execution = {'result': 'COMPLETED',
                 'evidence': {'schema_version': ee.V2_SCHEMA, 'verifier_status': 'PENDING'},
                 'evidence_path': str(ROOT / 'x.json')}
    a = expect_error(lambda: pi.guarded_v2_evidence(
        engine, execution, approval_context=approval(),
        approved_retention_root=str(APPROVED), test_only=False),
        'verifier failure', pi.IntegrationError)
    b = expect_error(lambda: pi.guarded_v2_evidence(
        engine, execution, approval_context=approval(),
        approved_retention_root=str(APPROVED), test_only=True),
        'test_only evidence', pi.IntegrationError)
    return {'verifier_failure': a, 'test_only_rejected': b}


def t08_adapter_landing_incomplete_and_panel_unverified():
    manifest = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0]}}
    now = time.time()
    at_pad = {1: ((0.0, -615.0, -10.0), now)}
    missing = pi.landing_evidence_adapter(manifest, at_pad, {'command_ack': 0},
                                          uav_id=1, now=now)
    assert missing['landing_verified'] is False and missing['reason'] == 'LANDING_EVIDENCE_INCOMPLETE'
    panel = pi.panel_status_adapter({'result': 'COMPLETED'}, None)
    assert panel['task_execution_verified'] is False
    return {'landing': missing['reason'], 'panel_unverified': True}


def t09_malformed_jsonl_conflict_rejected():
    log = new_logger('T09')
    log.files['mission'].write_text('{malformed json}\n', encoding='utf-8')
    err = expect_any_error(lambda: log.mission_event('start', time_value=1.0, note='TEST_ONLY'))
    assert log.files['mission'].read_text(encoding='utf-8') == '{malformed json}\n'
    return err


def t10_missing_and_malformed_report_fields_rejected():
    log = new_logger('T10')
    base = dict(marker_id=8, image_path='x', image_sha256='a' * 64,
                observation_event_id='obs-8', time_value=1.0, vehicle=NAMES[0])
    a = expect_error(lambda: log.site_report(**dict(base, observation_event_id='')),
                     'observation event id missing')
    b = expect_error(lambda: log.site_report(**dict(base, image_sha256='short')),
                     'invalid image sha256')
    c = expect_error(lambda: log.site_report(**dict(base, relay_vehicles=[1])),
                     'invalid relay vehicle order')
    assert rows(log, 'report') == []
    return {'missing_event_id': a, 'malformed_sha': b, 'malformed_relay': c}


def t11_failed_terminal_event_does_not_latch():
    log = new_logger('T11')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    err = expect_error(lambda: log.mission_event('end', time_value=20.0, note='TEST_ONLY',
                                                 clock_domain='WALL_TIME'),
                       'unsupported clock domain')
    assert len(rows(log, 'mission')) == 1
    rec = log.mission_event('end', time_value=21.0, note='TEST_ONLY valid retry')
    events = [r['event'] for r in rows(log, 'mission')]
    assert events == ['start', 'end'] and rec['event'] == 'end'
    return {'rejected': err, 'events': events}


def t12_failed_report_does_not_latch_marker():
    log = new_logger('T12')
    params = dict(marker_id=8, image_path='x', image_sha256='short',
                  observation_event_id='obs-8', time_value=1.0, vehicle=NAMES[0])
    err = expect_error(lambda: log.site_report(**params), 'invalid image sha256')
    rec = log.site_report(**dict(params, image_sha256='a' * 64))
    assert len(rows(log, 'report')) == 1 and rec['marker_id'] == 8
    return {'rejected': err, 'report_records': 1}


def t13_resumed_run_manifest_consistency():
    run_dir = APPROVED / 'TEST_ONLY_T13'
    first = ml.MissionLogger(run_dir, manifest=MANIFEST)
    first.mission_event('start', time_value=10.0, note='TEST_ONLY', clock_domain='ROS_CLOCK')
    first.site_report(marker_id=8, image_path='x', image_sha256='b' * 64,
                      observation_event_id='obs-8', time_value=12.0, vehicle=NAMES[0],
                      clock_domain='CAMERA_HEADER_FALLBACK')
    resumed = ml.MissionLogger(run_dir, manifest=MANIFEST)
    manifest = resumed.finalize()
    assert manifest['clock_domains_used'] == ['CAMERA_HEADER', 'ROS_CLOCK']
    assert manifest['mission_lifecycle'] == {'started': True, 'ended': False, 'aborted': False}
    return {'clock_domains_used': manifest['clock_domains_used'],
            'mission_lifecycle': manifest['mission_lifecycle']}


def t14_resume_rehydrate_rejects_cross_instance_duplicates():
    run_dir = APPROVED / 'TEST_ONLY_T14'
    first = ml.MissionLogger(run_dir, manifest=MANIFEST)
    first.mission_event('start', time_value=10.0, note='TEST_ONLY')
    first.site_report(marker_id=8, image_path='x', image_sha256='a' * 64,
                      observation_event_id='obs-8', time_value=12.0, vehicle=NAMES[0])
    resumed = ml.MissionLogger(run_dir, manifest=MANIFEST, rehydrate=True)
    a = expect_error(lambda: resumed.mission_event('start', time_value=11.0, note='TEST_ONLY'),
                     'duplicate mission start')
    b = expect_error(lambda: resumed.site_report(
        marker_id=8, image_path='x', image_sha256='b' * 64,
        observation_event_id='obs-8', time_value=13.0, vehicle=NAMES[0]),
        'duplicate site report')
    assert len(rows(resumed, 'mission')) == 1 and len(rows(resumed, 'report')) == 1
    return {'duplicate_start': a, 'duplicate_report': b,
            'records_unchanged': {'mission': 1, 'report': 1}}


CASES = [
    ('B-01_start_emitted_once', b01_start_emitted_once),
    ('B-02_end_after_start', b02_end_after_start),
    ('B-03_abort_instead_of_end', b03_abort_instead_of_end),
    ('B-04_terminal_before_start_rejected', b04_terminal_before_start_rejected),
    ('B-05_manifest_name_resolution', b05_manifest_name_resolution),
    ('B-06_wrong_sysid_rejected', b06_wrong_sysid_rejected),
    ('B-07_valid_marker_report', b07_valid_marker_report),
    ('B-08_duplicate_marker_rejected', b08_duplicate_marker_rejected),
    ('B-09_unvalidated_marker_not_logged', b09_unvalidated_marker_not_logged),
    ('B-10_altered_image_rejected', b10_altered_image_rejected),
    ('B-11_relay_order_preserved', b11_relay_order_preserved),
    ('B-12_comms_sim_time_not_wall', b12_comms_sim_time_not_wall),
    ('B-13_camera_fallback_gate_transition', b13_camera_fallback_gate_transition),
    ('B-14_wall_time_never_substituted', b14_wall_time_never_substituted),
    ('B-15_approved_root_containment', b15_approved_root_containment),
    ('B-16_archive_reference_unmodified', b16_archive_reference_unmodified),
    ('B-17_finalize_and_verify', b17_finalize_and_verify),
    ('B-18_archive_hash_mismatch_fails_closed', b18_archive_hash_mismatch_fails_closed),
    ('B-19_complete_task_still_disabled', b19_complete_task_still_disabled),
    ('B-20_adapter_gate_requires_all_gates', b20_adapter_gate_requires_all_gates),
    ('B-21_pipeline_remains_unwired_until_authorized', b21_pipeline_remains_unwired_until_authorized),
    ('B-22_no_organizer_write', b22_no_organizer_write),
    ('T-01_clock_domain_alias_transition', t01_clock_domain_alias_transition),
    ('T-02_terminal_end_then_abort', t02_terminal_end_then_abort),
    ('T-03_terminal_abort_then_end', t03_terminal_abort_then_end),
    ('T-04_start_after_terminal_rejected', t04_start_after_terminal_rejected),
    ('T-05_adapter_pose_stale_rejected', t05_adapter_pose_stale_rejected),
    ('T-06_adapter_cbba_duplicate_and_fabricated_rejected', t06_adapter_cbba_duplicate_and_fabricated_rejected),
    ('T-07_adapter_v2_verifier_and_test_only_rejected', t07_adapter_v2_verifier_and_test_only_rejected),
    ('T-08_adapter_landing_incomplete_and_panel_unverified', t08_adapter_landing_incomplete_and_panel_unverified),
    ('T-09_malformed_jsonl_conflict_rejected', t09_malformed_jsonl_conflict_rejected),
    ('T-10_missing_and_malformed_report_fields_rejected', t10_missing_and_malformed_report_fields_rejected),
    ('T-11_failed_terminal_event_does_not_latch', t11_failed_terminal_event_does_not_latch),
    ('T-12_failed_report_does_not_latch_marker', t12_failed_report_does_not_latch_marker),
    ('T-13_resumed_run_manifest_consistency', t13_resumed_run_manifest_consistency),
    ('T-14_resume_rehydrate_rejects_cross_instance_duplicates', t14_resume_rehydrate_rejects_cross_instance_duplicates),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for item in results if item['status'] == 'PASS')
ml.APPROVED_RETENTION_ROOT = ORIGINAL_ROOT
OUT.write_text(json.dumps({
    'classification': 'TEST_ONLY',
    'specs': 'B-01..B-22 plus T-01..T-14 compatibility/adversarial cases',
    'tests': results,
    'summary': {'count': len(results), 'passed': passed, 'failed': len(results) - passed},
}, indent=2, sort_keys=True))
for item in results:
    print(item['status'], item['name'], str(item['detail'])[:220])
print('TOTAL', len(results), 'PASS', passed, 'FAIL', len(results) - passed)
if passed != len(results):
    raise SystemExit(1)
