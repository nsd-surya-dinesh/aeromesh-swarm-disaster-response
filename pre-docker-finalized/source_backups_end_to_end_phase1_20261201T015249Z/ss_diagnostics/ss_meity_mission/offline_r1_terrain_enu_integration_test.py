#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 5 terrain/dynamic ENU mission integration."""
from __future__ import annotations

import hashlib, json, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_terrain_provider as tp
import r1_terrain_enu_mission_integration as tem
import r1_command_safety_gate as gate
import r1_enu_projection as enu
import ss_world_geometry as wg
import pipeline

TMP = Path(tempfile.mkdtemp(prefix='ss_terrain_enu_step5_'))
NOW = time.time()
RUN = 'SS_TEST_RUN'
OLD = {k: os.environ.get(k) for k in (tp.OPTIN_ENV, enu.OPTIN_ENV, tem.OPTIN_ENV)}
for k in OLD:
    os.environ[k] = '1'


def calibration():
    doc = {'approval_status': 'OPERATOR_APPROVED', 'calibration_id': 'SS_TEST_CAL_TERRAIN',
           'approval_reference': 'SS_TEST_REF', 'method': 'MEASURED_CHECKERBOARD_FIXTURE',
           'measurement_class': 'MEASURED', 'source_assets': {'target': 'a' * 64},
           'intrinsics': {'fx': 500.0, 'fy': 500.0, 'cx': 320.0, 'cy': 240.0,
                          'width': 640.0, 'height': 480.0},
           'camera_to_body': [[1, 0, 0], [0, -1, 0], [0, 0, -1]],
           'body_to_enu': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}
    p = TMP / 'cal.json'; p.write_text(json.dumps(doc), encoding='utf-8')
    from r1_enu_observation_producer import load_calibration
    return load_calibration(p)


def samples(when=None, z=0.0):
    at = NOW if when is None else when
    out = []
    for i in range(5):
        for j in range(5):
            s = {'x': 10.0 + i * 1.5, 'y': 20.0 + j * 1.5, 'z': z,
                 'uncertainty_m': 0.05, 'source': 'OPERATOR_APPROVED_TERRAIN_REFERENCE',
                 'provenance': 'TEST_ONLY', 'observed_at_wall': at,
                 'max_age_s': 60.0, 'approval_status': 'OPERATOR_APPROVED'}
            s['sha256'] = tp.sample_integrity_sha256(s)
            out.append(s)
    return out


def context(when=None):
    provider = tp.ApprovedSampleTerrainProvider(samples(when=when), now_wall=NOW)
    return tem.TerrainENUContext(provider=provider, calibration=calibration(),
                                 geometry=wg.WorldGeometry(), run_id=RUN, now_wall=NOW)


def detection():
    return {'session_id': RUN, 'event_id': 'evt-1', 'uav_id': 1,
            'classification': 'survivor', 'priority': 5.0, 'hazard': 'none',
            'recommendation': 'inspect', 'confidence': 0.8,
            'image_region': {'source': 'GEMINI_CV_IMAGE_REGION', 'centroid_px': [320.0, 240.0]},
            'input_sha256': 'a' * 64, 'output_sha256': 'b' * 64, 'model': 'gemini-3.8-flash'}


def telemetry():
    return {'uav_position_enu': [10.0, 20.0, 50.0], 'sim_time_s': 10.0}


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:160]
    return False, 'no exception raised'


def t_successful_validation():
    ctx = context()
    out = ctx.validate_target([10.0, 20.0], [10.0, 20.0, 50.0], NOW)
    return out['coordinate_frame'] in wg.KNOWN_FRAMES and out['terrain_sample']['z_m'] == 0.0, {}


def t_invalid_origin():
    bad = wg.WorldGeometry(origin_x_m=100.0)
    ok, msg = expect_error(lambda: tem.validate_frame_identity(bad), 'origin')
    return ok, {'detail': msg}


def t_frame_mismatch():
    try:
        bad = wg.WorldGeometry(coordinate_frame='NED')
        tem.validate_frame_identity(bad)
    except Exception as exc:
        ok = any(word in str(exc).lower() for word in ('frame', 'coordinate'))
        return ok, {'detail': str(exc)[:150]}
    return False, 'frame mismatch not rejected'


def t_stale_terrain():
    ctx = context(when=NOW - 100)
    ok, msg = expect_error(
        lambda: ctx.validate_target([10.0, 20.0], [10.0, 20.0, 50.0], NOW), 'terrain')
    return ok, {'detail': msg}


def t_missing_elevation():
    bad = samples()
    bad[0].pop('z')
    ok, msg = expect_error(
        lambda: tp.ApprovedSampleTerrainProvider(bad, now_wall=NOW), 'integrity')
    return ok, {'detail': msg}


def t_coordinate_transform_error():
    ctx = context()
    bad = telemetry(); bad['uav_position_enu'] = [10.0, 20.0]
    ok, msg = expect_error(
        lambda: ctx.resolve_target(detection=detection(), telemetry=bad, sim_time=10.0,
                                   wall_time=NOW, image_sha256='a' * 64), 'origin')
    return ok, {'detail': msg}


def t_boundary_violation():
    ctx = context()
    ok, msg = expect_error(lambda: ctx.validate_target([2000.0, 2000.0],
                                                       [10.0, 20.0, 50.0], NOW), 'boundary')
    return ok, {'detail': msg}


def t_ground_truth_rejected():
    d = detection(); d['true_enu'] = [1, 2]
    ctx = context()
    ok, msg = expect_error(
        lambda: ctx.resolve_target(detection=d, telemetry=telemetry(), sim_time=10.0,
                                   wall_time=NOW, image_sha256='a' * 64), 'ground-truth')
    return ok, {'detail': msg}


def t_command_gate_not_bypassed():
    class Safety:
        separation_m = 20.0; vertical_layer_m = 5.0; telemetry_age_s = 5.0
        battery_reserve = 0.20; endurance_s = 1080.0; budget_s = 864.0
        tree_clearance_m = 5.0; link_loss_timeout_s = 10.0; landing_distance_m = 2.0
        abort_owner = 'TEST'; estop_owner = 'TEST'
        def validate(self): return {'status': 'PASS'}
    class Delegate:
        sysid = 1
        def __init__(self): self.calls = []
        def navigate_enu(self, *a, **k): self.calls.append((a, k)); return {'status': 'SENT'}
    fleet = {'runtime_manifest': True, 'vehicles': [
        {'name': 'ardupilot_iris_gimbal_0', 'sysid': 1,
         'telemetry': 'udp:127.0.0.1:14650', 'command': '127.0.0.1:14651',
         'camera_topic': '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw',
         'spawn_enu': (-606.0, -15.0, 0.195)}]}
    d = Delegate()
    guarded = gate.GuardedCommandBridge(d, fleet=fleet, safety_config=Safety())
    guarded.set_climb_verified(True)
    guarded.set_terrain_height(10.0)
    guarded.set_climb_feasible(True)
    ok, msg = expect_error(
        lambda: guarded.navigate_enu(10.0, 20.0, 15.0, battery_ratio=0.8, telemetry_age_s=1.0),
        'terrain-relative')
    return ok and not d.calls, {'detail': msg}


def t_pipeline_fail_closed():
    class Safety:
        def validate(self): return {'status': 'PASS'}
    old = pipeline.TERRAIN_ENU_CONTEXT
    pipeline.TERRAIN_ENU_CONTEXT = None
    try:
        ok, msg = expect_error(
            lambda: pipeline._run_live(1, TMP, safety_config=Safety()),
            'TERRAIN_INPUT_UNAVAILABLE')
    finally:
        pipeline.TERRAIN_ENU_CONTEXT = old
    return ok, {'detail': msg}


TESTS = [
    ('successful_validation', t_successful_validation),
    ('invalid_origin', t_invalid_origin),
    ('frame_mismatch', t_frame_mismatch),
    ('stale_terrain', t_stale_terrain),
    ('missing_elevation', t_missing_elevation),
    ('coordinate_transform_error', t_coordinate_transform_error),
    ('boundary_violation', t_boundary_violation),
    ('ground_truth_rejected', t_ground_truth_rejected),
    ('command_gate_not_bypassed', t_command_gate_not_bypassed),
    ('pipeline_fail_closed', t_pipeline_fail_closed),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    for key, value in OLD.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    sys.exit(0 if all(ok for _, ok in results) else 1)
