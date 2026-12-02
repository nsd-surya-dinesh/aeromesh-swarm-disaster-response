#!/usr/bin/env python3
"""TEST ONLY §7 mission logger coverage."""
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_mission_logger as ml

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_logger')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_mission_logger_results.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
results = []
ORIGINAL_ROOT = ml.APPROVED_RETENTION_ROOT
ml.APPROVED_RETENTION_ROOT = (ROOT / 'approved_root').resolve()
ml.APPROVED_RETENTION_ROOT.mkdir(parents=True, exist_ok=True)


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


def manifest():
    return {'vehicles': [{'name': 'ardupilot_iris_gimbal_0', 'sysid': 1},
                         {'name': 'ardupilot_iris_gimbal_1', 'sysid': 2}]}


def logger(name):
    return ml.MissionLogger(ml.APPROVED_RETENTION_ROOT / f'TEST_ONLY_{name}',
                            manifest=manifest())


def t_manifest_resolver():
    assert ml.resolve_vehicle(manifest(), 1)['name'] == 'ardupilot_iris_gimbal_0'
    bad = expect_error(lambda: ml.resolve_vehicle(manifest(), 9), 'manifest SYSID missing or ambiguous')
    return {'resolved': True, 'wrong_sysid': bad}


def t_mission_start_end():
    log = logger('start_end')
    a = log.mission_event('start', time_value=10.0, note='TEST_ONLY start',
                          vehicle='ardupilot_iris_gimbal_0')
    b = log.mission_event('end', time_value=20.0, note='TEST_ONLY end')
    assert a['kind'] == 'mission' and b['event'] == 'end'
    assert a['sim_time'] == 10.0 and a['clock_domain'] == 'ROS_CLOCK'
    return {'start': a['event'], 'end': b['event'], 'sim_time': [a['sim_time'], b['sim_time']]}


def t_mission_abort():
    log = logger('abort')
    log.mission_event('start', time_value=10.0, note='TEST_ONLY')
    a = log.mission_event('abort', time_value=15.0, note='TEST_ONLY stop')
    assert a['event'] == 'abort'
    return {'abort_recorded': True}


def t_mission_ordering():
    log = logger('order')
    a = expect_error(lambda: log.mission_event('end', time_value=10.0, note='TEST_ONLY'),
                     'mission end/abort before start')
    log.mission_event('start', time_value=1.0, note='TEST_ONLY')
    b = expect_error(lambda: log.mission_event('start', time_value=2.0, note='TEST_ONLY'),
                     'duplicate mission start')
    return {'early_end': a, 'duplicate_start': b}


def t_site_report_provenance():
    log = logger('report')
    record = log.site_report(
        marker_id=8, image_path='TEST_ONLY://raw/frame',
        image_sha256='a' * 64, observation_event_id='obs-8',
        time_value=12.0, vehicle='ardupilot_iris_gimbal_0',
        relay_vehicles=['ardupilot_iris_gimbal_1', 'ardupilot_iris_gimbal_2'])
    assert record['kind'] == 'report' and record['image']['sha256'] == 'a' * 64
    assert record['vehicles'] == ['ardupilot_iris_gimbal_1', 'ardupilot_iris_gimbal_2']
    return {'marker_id': record['marker_id'], 'relay_order': record['vehicles']}


def t_site_report_duplicate_and_hash():
    log = logger('report_bad')
    params = dict(marker_id=8, image_path='x', image_sha256='a' * 64,
                  observation_event_id='obs-8', time_value=12.0, vehicle='uav1')
    log.site_report(**params)
    a = expect_error(lambda: log.site_report(**params), 'duplicate site report')
    bad = dict(params, marker_id=9, image_sha256='short')
    b = expect_error(lambda: log.site_report(**bad), 'invalid image sha256')
    return {'duplicate': a, 'bad_hash': b}


def t_comms_and_command():
    log = logger('comms')
    c = log.comms_event(from_vehicle='uav1', to_vehicle='uav2', msg_type='detection',
                        summary='TEST_ONLY handover', time_value=13.0)
    cmd = log.command_event(vehicle='uav1', msg='TEST_ONLY_GUIDED', fields={},
                            time_value=14.0)
    assert c['kind'] == 'comms' and cmd['kind'] == 'command'
    return {'comms': c['type'], 'command': cmd['msg']}


def t_sim_time_validation():
    a = expect_error(lambda: ml.sim_time(float('nan'), 'ROS_CLOCK'), 'finite and non-negative')
    b = expect_error(lambda: ml.sim_time('2026-11-27', 'ROS_CLOCK'), 'must be numeric')
    c = expect_error(lambda: ml.sim_time(10.0, 'WALL_TIME'), 'unsupported clock domain')
    assert ml.sim_time(10.0, 'CAMERA_HEADER') == 10.0
    return {'nan': a, 'string': b, 'wall_clock': c, 'camera_header_ok': True}


def t_camera_header_logger():
    log = ml.MissionLogger(ml.APPROVED_RETENTION_ROOT / 'TEST_ONLY_camera',
                           clock_domain='CAMERA_HEADER', manifest=manifest())
    rec = log.mission_event('start', time_value=111.8, note='TEST_ONLY header')
    assert rec['clock_domain'] == 'CAMERA_HEADER'
    return {'clock_domain': rec['clock_domain'], 'sim_time': rec['sim_time']}


def t_archive_reference():
    archive = ROOT / 'TEST_ONLY_run.tar.gz'
    archive.write_bytes(b'TEST_ONLY_ARCHIVE_BYTES')
    before = hashlib.sha256(archive.read_bytes()).hexdigest()
    log = logger('archive')
    ref = log.reference_organizer_archive(archive)
    after = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert ref['sha256'] == before == after and ref['modified'] is False
    return {'archive_sha256': ref['sha256'], 'unmodified': before == after}


def t_finalize_manifest():
    log = logger('finalize')
    log.mission_event('start', time_value=1.0, note='TEST_ONLY')
    log.site_report(marker_id=8, image_path='x', image_sha256='b' * 64,
                    observation_event_id='obs', time_value=2.0, vehicle='uav1')
    manifest_record = log.finalize()
    sums = log.root / 'SHA256SUMS.txt'
    for line in sums.read_text().splitlines():
        digest, rel = line.split(None, 1)
        assert digest == hashlib.sha256((log.root / rel).read_bytes()).hexdigest()
    assert len(manifest_record['files']) >= 2
    return {'files': len(manifest_record['files']),
            'record_count': manifest_record['record_count']}


def t_folder_layout_and_guide():
    log = logger('layout')
    guide = log.reading_guide()
    assert 'JSON object per line' in guide and 'sim_time' in guide
    assert log.log_dir.parent == log.root and log.archive_dir.parent == log.root
    return {'separate_log_folder': True, 'guide_topics': ['kind', 'sim_time', 'vehicle']}


def t_no_pipeline_wiring():
    pipeline = (SOURCE / 'pipeline.py').read_text()
    for marker in ('r1_mission_logger', 'complete_task_with_evidence'):
        assert marker not in pipeline
    core = (SOURCE / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    return {'pipeline_unwired': True, 'complete_task_disabled': True}


for name, fn in [
    ('manifest_resolver', t_manifest_resolver),
    ('mission_start_end', t_mission_start_end),
    ('mission_abort', t_mission_abort),
    ('mission_ordering', t_mission_ordering),
    ('site_report_provenance', t_site_report_provenance),
    ('site_report_duplicate_and_hash', t_site_report_duplicate_and_hash),
    ('comms_and_command', t_comms_and_command),
    ('sim_time_validation', t_sim_time_validation),
    ('camera_header_logger', t_camera_header_logger),
    ('archive_reference', t_archive_reference),
    ('finalize_manifest', t_finalize_manifest),
    ('folder_layout_and_guide', t_folder_layout_and_guide),
    ('no_pipeline_wiring', t_no_pipeline_wiring),
]:
    check(name, fn)

passed = sum(1 for item in results if item['status'] == 'PASS')
ml.APPROVED_RETENTION_ROOT = ORIGINAL_ROOT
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
