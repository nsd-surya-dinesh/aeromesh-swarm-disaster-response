#!/usr/bin/env python3
"""FOCUSED TEST ONLY — dynamic terrain-adaptive ENU architecture.

No simulation, sensor stream, API call, ground truth or fabricated terrain
measurement is used. All samples/detections are TEST_ONLY fixtures of genuine
contracts; no mission evidence is claimed.
"""
from __future__ import annotations

import hashlib, json, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_dynamic_terrain_enu as dyn
import r1_enu_projection as enu
import r1_enu_observation_producer as producer

TMP = Path(tempfile.mkdtemp(prefix='ss_dynamic_terrain_test_'))
NOW = time.time()
for key in (dyn.OPTIN_ENV, enu.OPTIN_ENV):
    os.environ[key] = '1'


def calibration():
    doc = {'approval_status': 'OPERATOR_APPROVED', 'calibration_id': 'SS_TEST_CAL_DYN',
           'approval_reference': 'SS_TEST_REF', 'method': 'MEASURED_CHECKERBOARD_FIXTURE',
           'measurement_class': 'MEASURED', 'source_assets': {'target': 'a' * 64},
           'intrinsics': {'fx': 500.0, 'fy': 500.0, 'cx': 320.0, 'cy': 240.0,
                          'width': 640.0, 'height': 480.0},
           'camera_to_body': [[1, 0, 0], [0, -1, 0], [0, 0, -1]],
           'body_to_enu': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}
    path = TMP / 'cal.json'
    path.write_text(json.dumps(doc), encoding='utf-8')
    return producer.load_calibration(path)


CAL = calibration()


def samples(z_fn=lambda x, y: 0.0, when=None, max_age=60.0,
            source='OPERATOR_APPROVED_TERRAIN_SURVEY', approval='OPERATOR_APPROVED'):
    at = NOW if when is None else when
    out = []
    for i in range(-2, 3):
        for j in range(-2, 3):
            x, y = 10.0 + i * 2.0, 20.0 + j * 2.0
            out.append({'x': x, 'y': y, 'z': z_fn(x, y), 'uncertainty_m': 0.05,
                        'source': source, 'sha256': 'c' * 64,
                        'observed_at_wall': at, 'max_age_s': max_age,
                        'approval_status': approval})
    return out


def detection(**changes):
    out = {'classification': 'survivor', 'priority': 5.0, 'hazard': 'none',
           'recommendation': 'inspect', 'confidence': 0.8,
           'input_sha256': 'a' * 64, 'output_sha256': 'b' * 64,
           'model': 'gemini-3.8-flash', 'uav_id': 1, 'event_id': 'evt-1',
           'session_id': 'SS_TEST_RUN',
           'image_region': {'source': 'GEMINI_CV_IMAGE_REGION',
                            'centroid_px': [320.0, 240.0]}}
    out.update(changes)
    return out


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def project(field, ai=None):
    return dyn.project_dynamic_enu(
        ai=ai if ai is not None else detection(), terrain=field, calibration=CAL,
        uav_position_enu=[10.0, 20.0, 50.0], observation_sim_time_s=1.0,
        telemetry_sim_time_s=1.0, image_sha256='a' * 64,
        run_id='SS_TEST_RUN', event_id='evt-1', observation_wall_time=NOW)


def t_flat_terrain():
    field = dyn.TerrainField(samples(lambda x, y: 0.0), now_wall=NOW)
    out = project(field)
    ok = (out['status'] == 'DYNAMIC_ENU_PROJECTED'
          and abs(out['target_height']['z_m']) < 0.1
          and out['fixed_height_used'] is False)
    return ok, {'z': out['target_height']['z_m'], 'enu': out['enu']}


def t_changing_terrain():
    old = samples(lambda x, y: 0.0, when=NOW - 10, max_age=5)
    new = samples(lambda x, y: 5.0, when=NOW, max_age=5)
    field = dyn.TerrainField(old + new, now_wall=NOW)
    old_z = field.sample(10, 20, NOW - 10)['z']
    new_z = field.sample(10, 20, NOW)['z']
    return old_z < 1.0 and new_z > 4.0, {'old': old_z, 'new': new_z}


def t_sloped_terrain():
    slope = lambda x, y: 0.1 * x + 0.05 * y
    field = dyn.TerrainField(samples(slope), now_wall=NOW)
    out = project(field)
    return abs(out['target_height']['z_m'] - 2.0) < 0.2, {
        'z': out['target_height']['z_m']}


def t_missing_terrain_reference():
    ok, msg = expect_error(lambda: dyn.TerrainField([], now_wall=NOW), 'terrain samples missing')
    return ok, {'detail': msg}


def t_stale_height_observation():
    field = dyn.TerrainField(samples(when=NOW - 100, max_age=5), now_wall=NOW)
    ok, msg = expect_error(lambda: project(field), 'stale terrain height')
    return ok, {'detail': msg}


def t_incorrect_height_source():
    ok, msg = expect_error(
        lambda: dyn.TerrainField(samples(source='SIMULATOR_GROUND_TRUTH'), now_wall=NOW),
        'ground-truth')
    return ok, {'detail': msg}


def t_ai_insufficient_geometry():
    det = detection()
    det.pop('image_region')
    ok, msg = expect_error(
        lambda: dyn.project_dynamic_enu(
            ai=det, terrain=dyn.TerrainField(samples(), now_wall=NOW),
            calibration=CAL, uav_position_enu=[10.0, 20.0, 50.0],
            observation_sim_time_s=1.0, telemetry_sim_time_s=1.0,
            image_sha256='a' * 64, run_id='SS_TEST_RUN', event_id='evt-1',
            observation_wall_time=NOW), 'image region missing')
    return ok, {'detail': msg}


def t_valid_dynamic_projection():
    field = dyn.TerrainField(samples(lambda x, y: 1.5), now_wall=NOW)
    out = project(field)
    ok = (out['status'] == 'DYNAMIC_ENU_PROJECTED'
          and len(out['enu']) == 2 and all(abs(v) < 1e6 for v in out['enu'])
          and out['target_height']['converged'] is True
          and out['ground_truth_read'] is False
          and out['coordinates_invented'] is False)
    return ok, {'enu': out['enu'], 'iterations': out['iterations']}


def t_ground_truth_injection():
    ok1, msg1 = expect_error(
        lambda: dyn.validate_ai_detection(
            detection(true_enu=[1.0, 2.0]), expected_session='SS_TEST_RUN',
            expected_event_id='evt-1', expected_uav_id=1), 'ground-truth')
    ok2, msg2 = expect_error(
        lambda: dyn.validate_ai_detection(
            detection(height=1.5), expected_session='SS_TEST_RUN',
            expected_event_id='evt-1', expected_uav_id=1), 'AI metric field')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


TESTS = [
    ('flat_terrain', t_flat_terrain),
    ('changing_terrain_elevation', t_changing_terrain),
    ('sloped_terrain', t_sloped_terrain),
    ('missing_terrain_reference', t_missing_terrain_reference),
    ('stale_height_observation', t_stale_height_observation),
    ('incorrect_height_source', t_incorrect_height_source),
    ('ai_insufficient_geometry', t_ai_insufficient_geometry),
    ('valid_dynamic_projection', t_valid_dynamic_projection),
    ('ground_truth_injection', t_ground_truth_injection),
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
    sys.exit(0 if all(ok for _, ok in results) else 1)
