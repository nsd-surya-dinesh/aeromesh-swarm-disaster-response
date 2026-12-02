#!/usr/bin/env python3
"""FOCUSED TEST ONLY — geometric ENU projection contract.

Synthetic calibration/telemetry below are TEST_ONLY inputs used to validate
the MATH and FAIL-CLOSED guards only. They are NOT mission observations and
are NOT evidence of genuine ENU localization.
"""
from __future__ import annotations
import hashlib, json, math, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_enu_projection as enu

ENV = enu.OPTIN_ENV
SDF = Path('/home/surya/pushpak_native/uavsim/models/gimbal_small_3d/model.sdf')
SHA = 'a' * 64
# TEST_ONLY: 180 deg rotation about optical X -> body z-down camera.
CAM_TO_BODY = [[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]]
BODY_TO_ENU = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


def calibration(approved=True):
    return {
        'calibration_id': 'CAL-MATH-001', 'approval_reference': 'REF-MATH-001',
        'approval_status': 'OPERATOR_APPROVED' if approved else 'DRAFT',
        'method': 'MATH_UNIT_CHECK', 'measurement_class': 'MEASURED',
        'source_assets': {'gimbal_small_3d/model.sdf': SHA},
        'intrinsics': {'fx': 200.0, 'fy': 200.0, 'cx': 320.0, 'cy': 240.0,
                       'width': 640.0, 'height': 480.0},
        'camera_to_body': CAM_TO_BODY, 'body_to_enu': BODY_TO_ENU,
        'source_sha256': 'c' * 64,
    }


def expected_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:130]
    return False, 'no exception'


def project(cal, corner=[320.0, 240.0], uav=[0.0, 0.0, 15.0], plane=0.0,
            obs_t=10.0, tele_t=10.0, run='RUN-MATH-001', image=SHA, event='ev'):
    return enu.project_corner_to_enu(
        corner_px=corner, calibration=cal, uav_position_enu=uav,
        target_plane_z_m=plane, observation_sim_time_s=obs_t,
        telemetry_sim_time_s=tele_t, run_id=run, image_sha256=image,
        event_id=event)


def t_default_disabled():
    os.environ.pop(ENV, None)
    ok, _ = expected_error(lambda: project(calibration()), 'opt-in')
    return ok, {}


def t_intrinsics_derived_from_official_model():
    out = enu.propose_intrinsics_from_official_model(SDF)
    fx = out['intrinsics']['fx']
    ok = (abs(fx - 320.0 / math.tan(1.0)) < 1e-6
          and out['measurement_class'] == 'DERIVED_NOT_MEASURED'
          and out['requires_operator_approval'] is True
          and out['ground_truth_read'] is False)
    return ok, {'fx': round(fx, 4)}


def t_load_approved_calibration_strict():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'cal.json'
        p.write_text(json.dumps(calibration()), encoding='utf-8')
        good = enu.load_approved_calibration(p)
        ok = good['intrinsics']['fx'] == 200.0 and good['ground_truth_read'] is False
        c = calibration(approved=False)
        p.write_text(json.dumps(c), encoding='utf-8')
        rejected, _ = expected_error(lambda: enu.load_approved_calibration(p), 'not operator approved')
        return ok and rejected, {}


def t_center_pixel_maps_to_nadir():
    os.environ[ENV] = '1'
    out = project(calibration())
    ok = (abs(out['enu'][0]) < 1e-9 and abs(out['enu'][1]) < 1e-9
          and out['enu_source'] == enu.ENU_SOURCE
          and out['ground_truth_read'] is False
          and out['coordinates_invented'] is False)
    return ok, {'enu': out['enu']}


def t_offset_pixels_map_linearly():
    os.environ[ENV] = '1'
    right = project(calibration(), corner=[420.0, 240.0])
    down = project(calibration(), corner=[320.0, 340.0])
    ok = (abs(right['enu'][0] - 7.5) < 1e-9 and abs(right['enu'][1]) < 1e-9
          and abs(down['enu'][1] + 7.5) < 1e-9 and abs(down['enu'][0]) < 1e-9)
    return ok, {'right': right['enu'], 'down': down['enu']}


def t_stale_and_missing_inputs_fail_closed():
    os.environ[ENV] = '1'
    stale, _ = expected_error(lambda: project(calibration(), obs_t=20.0), 'timestamp mismatch')
    bad_pixel, _ = expected_error(lambda: project(calibration(), corner=[700.0, 240.0]), 'outside image')
    bad_cal, _ = expected_error(lambda: project(calibration(approved=False)), 'not operator approved')
    bad_sha, _ = expected_error(lambda: project(calibration(), image='not-a-sha'), 'invalid image sha256')
    return stale and bad_pixel and bad_cal and bad_sha, {}


def t_no_ground_truth_field_used():
    os.environ[ENV] = '1'
    out = project(calibration())
    return ('ground_truth' not in out and out['ground_truth_read'] is False), {}


TESTS = [
    ('default_disabled', t_default_disabled),
    ('intrinsics_from_official_model', t_intrinsics_derived_from_official_model),
    ('approved_calibration_strict', t_load_approved_calibration_strict),
    ('center_pixel_nadir', t_center_pixel_maps_to_nadir),
    ('offset_pixels_linear', t_offset_pixels_map_linearly),
    ('stale_missing_fail_closed', t_stale_and_missing_inputs_fail_closed),
    ('no_ground_truth', t_no_ground_truth_field_used),
]

if __name__ == '__main__':
    os.environ.pop(ENV, None)
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:250])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
