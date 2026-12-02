#!/usr/bin/env python3
"""FOCUSED TEST ONLY — virtual sensor adapters -> ENU producer.

No topic subscription, process, MAVLink command or live sensor is used. All
messages are TEST_ONLY fixtures of the genuine message shapes; no mission
evidence or sensor measurement is fabricated.
"""
from __future__ import annotations

import hashlib, json, math, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_virtual_sensor_integration as integ
import r1_enu_observation_producer as prod
import r1_enu_projection as enu

TMP = Path(tempfile.mkdtemp(prefix='ss_virtual_sensor_test_'))
ENV_KEYS = (integ.OPTIN_ENV, prod.OPTIN_ENV, enu.OPTIN_ENV)
SAVED = {k: os.environ.get(k) for k in ENV_KEYS}
for k in ENV_KEYS:
    os.environ[k] = '1'
WALL = time.time()


def calibration():
    doc = {'approval_status': 'OPERATOR_APPROVED', 'calibration_id': 'SS_TEST_CAL_001',
           'approval_reference': 'SS_TEST_APPROVAL_REF', 'method': 'MEASURED_CHECKERBOARD_FIXTURE',
           'measurement_class': 'MEASURED', 'source_assets': {'checkerboard': 'a' * 64},
           'intrinsics': {'fx': 500.0, 'fy': 500.0, 'cx': 320.0, 'cy': 240.0,
                          'width': 640.0, 'height': 480.0},
           'camera_to_body': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
           'body_to_enu': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}
    p = TMP / 'calibration.json'
    p.write_text(json.dumps(doc), encoding='utf-8')
    return prod.load_calibration(p)


def camera(wall=WALL, topic=None, sha=None):
    data = b'test-only-camera-frame' * 4
    path = TMP / ('frame_%d.raw' % (int(wall * 1000) % 1000000))
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return {
        'event_id': 'test-event-camera', 'session_id': 'SS_TEST_RUN', 'uav_id': 1,
        'topic': topic if topic is not None else '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw',
        'aruco_id': 1, 'roi_id': 'roi-1', 'simulation_time_s': 10.0,
        'capture_wall_time': wall,
        'raw_observation_sha256': sha if sha is not None else digest,
        'original_image': {'path': str(path), 'sha256': digest, 'encoding': 'rgb8',
                           'width': 8, 'height': 8},
        'source_provenance': {'source': 'opencv_aruco_image_detection', 'encoding': 'rgb8',
                              'corners': [[1.0, 1.0], [6.0, 1.0], [6.0, 6.0], [1.0, 6.0]],
                              'topic': topic if topic is not None else '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw'},
        'detector_parameters': {'dictionary': 'DICT_4X4_50'},
        'detection_confidence': None, 'confidence_status': 'NOT_AVAILABLE',
        'gps': {'source': 'MAVLINK_GPS_RAW_INT', 'lat': -353858762, 'lon': 1492151649,
                'alt': 50, 'fix_type': 6, 'telemetry_sim_time_s': 10.0},
    }


def attitude(wall=WALL, q=(1.0, 0.0, 0.0, 0.0), sysid=1):
    return {'type': 'ATTITUDE', 'sysid': sysid, 'q1': q[0], 'q2': q[1],
            'q3': q[2], 'q4': q[3], 'sim_time_s': 10.0, 'capture_wall_time': wall}


def position(wall=WALL):
    return {'type': 'LOCAL_POSITION_NED', 'sysid': 1, 'x': 10.0, 'y': -20.0,
            'z': -50.0, 'sim_time_s': 10.0, 'capture_wall_time': wall}


def gimbal(wall=WALL, topic=None, positions=(0.0, 0.0, 0.0), source='GAZEBO_JOINT_STATE'):
    return {'topic': topic if topic is not None else
            '/world/rescue/model/ardupilot_iris_gimbal_0/joint_state',
            'name': ['yaw_joint', 'roll_joint', 'pitch_joint'],
            'position': list(positions), 'capture_wall_time': wall, 'source': source}


REFS = {'yaw_joint': 0.0, 'roll_joint': 0.0, 'pitch_joint': 0.0}


def height(wall=WALL):
    return {'z_m': 0.0, 'source': 'OPERATOR_SUPPLIED_HEIGHT', 'sha256': 'b' * 64,
            'capture_wall_time': wall}


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def t_camera_parsing():
    out = integ.parse_camera_message(camera(), expected_sysid=1, now_wall=WALL)
    return (out['source'] == integ.CAMERA_SOURCE
            and len(out['raw_observation_sha256']) == 64), {}


def t_camera_topic_missing():
    obs = camera(topic=None)
    obs.pop('topic')
    obs['source_provenance'].pop('topic')
    ok, msg = expect_error(
        lambda: integ.parse_camera_message(obs, expected_sysid=1, now_wall=WALL), 'topic')
    return ok, {'detail': msg}


def t_attitude_frame_conversion():
    out = integ.parse_attitude_message(attitude(), expected_sysid=1, now_wall=WALL)
    wanted = list(integ.NED_TO_ENU_QUAT)
    ok = (out['frame_conversion'] == 'BODY_NED_TO_BODY_ENU'
          and all(abs(a - b) < 1e-9 for a, b in zip(out['attitude_quaternion'], wanted)))
    return ok, {'q_enu': out['attitude_quaternion']}


def t_attitude_invalid_quaternion():
    ok, msg = expect_error(
        lambda: integ.parse_attitude_message(attitude(q=(0, 0, 0, 0)),
                                             expected_sysid=1, now_wall=WALL), 'normalized')
    return ok, {'detail': msg}


def t_attitude_sysid_mismatch():
    ok, msg = expect_error(
        lambda: integ.parse_attitude_message(attitude(sysid=2),
                                             expected_sysid=1, now_wall=WALL), 'sysid mismatch')
    return ok, {'detail': msg}


def t_position_ned_to_enu():
    out = integ.parse_position_message(position(), expected_sysid=1, now_wall=WALL)
    return out['uav_position_enu'] == [10.0, 20.0, 50.0], {'enu': out['uav_position_enu']}


def t_gimbal_feedback():
    out = integ.parse_gimbal_feedback(gimbal(), expected_sysid=1,
                                      joint_reference=REFS, now_wall=WALL)
    q = out['gimbal_attitude_quaternion']
    return (out['source'] == integ.GIMBAL_SOURCE
            and all(abs(a - b) < 1e-9 for a, b in zip(q, (1.0, 0.0, 0.0, 0.0)))
            and len(out['joint_reference_sha256']) == 64), {'q': q}


def t_gimbal_commanded_rejected():
    ok1, msg1 = expect_error(
        lambda: integ.parse_gimbal_feedback(
            gimbal(topic='/model/ardupilot_iris_gimbal_0/joint/cmd_force'),
            expected_sysid=1, joint_reference=REFS, now_wall=WALL), 'commanded')
    ok2, msg2 = expect_error(
        lambda: integ.parse_gimbal_feedback(
            gimbal(source='JOINT_COMMAND_FEEDBACK'),
            expected_sysid=1, joint_reference=REFS, now_wall=WALL), 'commanded')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_gimbal_missing_reference():
    ok, msg = expect_error(
        lambda: integ.parse_gimbal_feedback(gimbal(), expected_sysid=1, now_wall=WALL),
        'operator joint reference')
    return ok, {'detail': msg}


def t_stale_timestamps():
    ok, msg = expect_error(
        lambda: integ.parse_camera_message(camera(wall=WALL + 5.0),
                                           expected_sysid=1, now_wall=WALL), 'stale')
    return ok, {'detail': msg}


def t_invalid_sensor_data():
    ok1, msg1 = expect_error(
        lambda: integ.parse_camera_message(camera(sha='z' * 64),
                                           expected_sysid=1, now_wall=WALL), 'invalid frame sha256')
    obs = camera()
    obs['source_provenance'].pop('corners')
    ok2, msg2 = expect_error(
        lambda: integ.parse_camera_message(obs, expected_sysid=1, now_wall=WALL),
        'detector provenance')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_end_to_end():
    journal = TMP / 'journal_integration.jsonl'
    result = integ.produce_from_sensors(
        camera=camera(), attitude=attitude(), position=position(), gimbal=gimbal(),
        target_height=height(), calibration=calibration(), joint_reference=REFS,
        run_id='SS_TEST_RUN', journal=journal, now_wall=WALL, expected_sysid=1)
    checked = prod.verify_journal(journal)
    ok = (result['status'] == 'PRODUCED' and checked['status'] == 'OK'
          and result['enu_source'] == enu.ENU_SOURCE
          and result['ground_truth_read'] is False)
    return ok, {'status': result['status'], 'chain': checked['status'], 'enu': result['enu']}


TESTS = [
    ('camera_message_parsing', t_camera_parsing),
    ('camera_topic_missing_rejected', t_camera_topic_missing),
    ('attitude_ned_to_enu_conversion', t_attitude_frame_conversion),
    ('attitude_invalid_quaternion', t_attitude_invalid_quaternion),
    ('attitude_sysid_mismatch', t_attitude_sysid_mismatch),
    ('position_ned_to_enu', t_position_ned_to_enu),
    ('gimbal_feedback_parsing', t_gimbal_feedback),
    ('gimbal_commanded_rejected', t_gimbal_commanded_rejected),
    ('gimbal_missing_reference', t_gimbal_missing_reference),
    ('stale_timestamps', t_stale_timestamps),
    ('invalid_sensor_data', t_invalid_sensor_data),
    ('end_to_end_integration', t_end_to_end),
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
