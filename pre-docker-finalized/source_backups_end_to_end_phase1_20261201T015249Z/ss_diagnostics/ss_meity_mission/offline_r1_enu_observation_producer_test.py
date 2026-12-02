#!/usr/bin/env python3
"""FOCUSED TEST ONLY — SS ENU observation-journal producer.

No socket, process, MAVLink command, live telemetry or ground truth is used.
All frames/calibrations are TEST_ONLY fixtures; no mission evidence is claimed.
"""
from __future__ import annotations

import hashlib, json, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_enu_observation_producer as prod
import r1_enu_projection as enu
import r1_observation_plan_bridge as bridge

TMP = Path(tempfile.mkdtemp(prefix='ss_enu_producer_test_'))
ENV_KEYS = (prod.OPTIN_ENV, enu.OPTIN_ENV, bridge.OPTIN_ENV)
SAVED = {k: os.environ.get(k) for k in ENV_KEYS}
for k in ENV_KEYS:
    os.environ[k] = '1'


def calibration(status='OPERATOR_APPROVED', measurement='MEASURED'):
    doc = {
        'approval_status': status,
        'calibration_id': 'SS_TEST_CAL_001',
        'approval_reference': 'SS_TEST_APPROVAL_REF',
        'method': 'MEASURED_CHECKERBOARD_FIXTURE',
        'measurement_class': measurement,
        'source_assets': {'checkerboard': 'a' * 64},
        'intrinsics': {'fx': 500.0, 'fy': 500.0, 'cx': 320.0, 'cy': 240.0,
                       'width': 640.0, 'height': 480.0},
        'camera_to_body': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        'body_to_enu': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
    }
    p = TMP / ('cal_%s_%s.json' % (status, measurement))
    p.write_text(json.dumps(doc), encoding='utf-8')
    return p


def height(z=0.0, wall=None):
    return {'z_m': z, 'source': 'OPERATOR_SUPPLIED_HEIGHT',
            'provenance': 'TEST_ONLY_INDEPENDENT_MEASUREMENT',
            'sha256': 'b' * 64, 'capture_wall_time': wall if wall is not None else time.time()}


def observation(tag='e1', aruco=1, roi='roi-1', sim_t=10.0, wall=None):
    data = ('test-only-frame-' + tag).encode() * 8
    image_path = TMP / ('frame_%s.raw' % tag)
    image_path.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    return {
        'event_id': 'test-event-' + tag, 'session_id': 'SS_TEST_RUN',
        'aruco_id': aruco, 'roi_id': roi, 'simulation_time_s': sim_t,
        'capture_wall_time': wall if wall is not None else time.time(),
        'raw_observation_sha256': sha,
        'original_image': {'path': str(image_path), 'sha256': sha,
                           'encoding': 'rgb8', 'width': 8, 'height': 8},
        'source_provenance': {'source': 'opencv_aruco_image_detection',
                              'encoding': 'rgb8',
                              'corners': [[1.0, 1.0], [6.0, 1.0], [6.0, 6.0], [1.0, 6.0]]},
        'detector_parameters': {'dictionary': 'DICT_4X4_50'},
        'detection_confidence': None, 'confidence_status': 'NOT_AVAILABLE',
        'gps': {'source': 'MAVLINK_GPS_RAW_INT', 'lat': -353858762,
                'lon': 1492151649, 'alt': 50, 'fix_type': 6,
                'telemetry_sim_time_s': sim_t},
        'telemetry': {'source': 'MAVLINK_TELEMETRY', 'sim_time_s': sim_t,
                      'uav_position_enu': [10.0, 20.0, 50.0],
                      'attitude_quaternion': [0.0, 1.0, 0.0, 0.0],
                      'gimbal_attitude_quaternion': [1.0, 0.0, 0.0, 0.0]},
    }


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def run(tag, obs=None, cal=None, hgt=None, poi=1, journal=None):
    obs = obs if obs is not None else observation(tag)
    cal = cal if cal is not None else prod.load_calibration(calibration())
    hgt = hgt if hgt is not None else height(wall=obs['capture_wall_time'])
    journal = journal or TMP / ('journal_%s.jsonl' % tag)
    return prod.produce_observation(
        observation=obs, calibration=cal, target_height=hgt,
        run_id='SS_TEST_RUN', journal=journal,
        now_wall=obs['capture_wall_time'], window_s=1200.0)


def t_valid_observation():
    result = run('valid')
    ok = (result['status'] == 'PRODUCED'
          and len(result['enu']) == 2 and all(abs(v) < 1e9 for v in result['enu'])
          and result['enu_source'] == enu.ENU_SOURCE
          and result['ground_truth_read'] is False
          and result['coordinates_invented'] is False)
    return ok, {'enu': result['enu'], 'event': result['event_id']}


def t_missing_calibration():
    ok, msg = expect_error(
        lambda: prod.load_calibration(TMP / 'does_not_exist.json'), 'unavailable')
    return ok, {'detail': msg}


def t_unapproved_calibration():
    ok, msg = expect_error(
        lambda: prod.load_calibration(calibration(status='TEST_ONLY')), 'operator approved')
    return ok, {'detail': msg}


def t_missing_attitude():
    obs = observation('no_att')
    obs['telemetry'].pop('attitude_quaternion')
    ok, msg = expect_error(lambda: run('no_att', obs=obs), 'attitude')
    return ok, {'detail': msg}


def t_missing_gimbal():
    obs = observation('no_gim')
    obs['telemetry'].pop('gimbal_attitude_quaternion')
    ok, msg = expect_error(lambda: run('no_gim', obs=obs), 'gimbal')
    return ok, {'detail': msg}


def t_missing_target_plane_height():
    hgt = height()
    hgt.pop('z_m')
    ok, msg = expect_error(lambda: run('no_height', hgt=hgt), 'height')
    return ok, {'detail': msg}


def t_stale_timestamp():
    obs = observation('stale')
    obs['telemetry']['sim_time_s'] = 99.0
    ok, msg = expect_error(lambda: run('stale', obs=obs), 'timestamp mismatch')
    return ok, {'detail': msg}


def t_invalid_projection():
    obs = observation('bad_proj')
    obs['telemetry']['uav_position_enu'] = [10.0, 20.0, 0.0]
    obs['telemetry']['attitude_quaternion'] = [1.0, 0.0, 0.0, 0.0]
    ok, msg = expect_error(lambda: run('bad_proj', obs=obs), 'intersection')
    return ok, {'detail': msg}


def t_ground_truth_injection():
    obs = observation('gt')
    obs['true_enu'] = [123.0, 456.0]
    ok1, msg1 = expect_error(lambda: run('gt', obs=obs), 'ground-truth')
    obs2 = observation('gt2')
    obs2['enu'] = [1.0, 2.0]
    ok2, msg2 = expect_error(lambda: run('gt2', obs=obs2), 'pre-supplied ENU')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_provenance_and_journal_integrity():
    journal = TMP / 'journal_integrity.jsonl'
    wall = time.time()
    o1 = observation('i1', 1, 'roi-1', wall=wall)
    o2 = observation('i2', 2, 'roi-2', wall=wall)
    r1 = run('i1', obs=o1, journal=journal)
    r2 = run('i2', obs=o2, journal=journal)
    checked = prod.verify_journal(journal)
    ok_chain = (checked['status'] == 'OK' and checked['records'] == 2
                and checked['chain_sha256'] == r2['record_sha256'])
    # Tamper detection
    lines = [json.loads(x) for x in journal.read_text(encoding='utf-8').splitlines()]
    lines[1]['enu'] = [999.0, 999.0]
    journal.write_text('\n'.join(json.dumps(x) for x in lines) + '\n', encoding='utf-8')
    ok_tamper = prod.verify_journal(journal)['status'] == 'INVALID'
    journal.write_text('', encoding='utf-8')
    run('i1', obs=o1, journal=journal)
    run('i2', obs=o2, journal=journal)
    plan = prod.integrate_with_plan(
        journal=journal, poi_count=2, run_id='SS_TEST_RUN',
        now_wall=wall, window_s=1200.0)
    ok_plan = (plan['accepted_events'] == 2 and len(plan['detections']) == 2
               and plan['ground_truth_read'] is False
               and set(plan['enu_sources']) == {enu.ENU_SOURCE})
    ok_prov = (r1['calibration_id'] == 'SS_TEST_CAL_001'
               and len(r1['calibration_sha256']) == 64)
    return ok_chain and ok_tamper and ok_plan and ok_prov, {
        'chain': checked['status'], 'tamper': ok_tamper,
        'accepted': plan['accepted_events']}


TESTS = [
    ('valid_observation', t_valid_observation),
    ('missing_calibration', t_missing_calibration),
    ('unapproved_calibration', t_unapproved_calibration),
    ('missing_attitude', t_missing_attitude),
    ('missing_gimbal', t_missing_gimbal),
    ('missing_target_plane_height', t_missing_target_plane_height),
    ('stale_timestamp', t_stale_timestamp),
    ('invalid_projection', t_invalid_projection),
    ('ground_truth_injection', t_ground_truth_injection),
    ('provenance_journal_integrity', t_provenance_and_journal_integrity),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    for key, value in SAVED.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    sys.exit(0 if all(ok for _, ok in results) else 1)
