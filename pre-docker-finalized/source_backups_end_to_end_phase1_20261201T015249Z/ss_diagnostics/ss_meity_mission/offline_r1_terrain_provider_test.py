#!/usr/bin/env python3
"""FOCUSED TEST ONLY — reusable TerrainProvider and current-world availability.

No socket, process, MAVLink command, simulation, ground truth or fabricated
sensor measurement. All samples are TEST_ONLY fixtures; no mission evidence.
"""
from __future__ import annotations

import json, math, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_terrain_provider as tp
import r1_dynamic_terrain_enu as dyn
import r1_enu_projection as enu
import r1_enu_observation_producer as producer

TMP = Path(tempfile.mkdtemp(prefix='ss_terrain_provider_test_'))
NOW = time.time()
for key in (tp.OPTIN_ENV, dyn.OPTIN_ENV, enu.OPTIN_ENV):
    os.environ[key] = '1'


def calibration():
    doc = {'approval_status': 'OPERATOR_APPROVED', 'calibration_id': 'SS_TEST_CAL_PROV',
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


def profile(name):
    if name == 'flat':
        return lambda x, y: 0.0
    if name == 'sloped':
        return lambda x, y: 0.1 * x + 0.05 * y
    if name == 'uneven':
        return lambda x, y: 0.02 * x + 0.03 * y + 0.1 * math.sin(x / 5) * math.cos(y / 5)
    return lambda x, y: 0.0


def samples(name='flat', count=5, when=None, max_age=60.0,
            source='OPERATOR_APPROVED_TERRAIN_REFERENCE',
            approval='OPERATOR_APPROVED', corrupt_hash=False):
    fn = profile(name)
    at = NOW if when is None else when
    out = []
    for i in range(count):
        for j in range(count):
            x, y = 10.0 + i * 1.5, 20.0 + j * 1.5
            item = {'x': x, 'y': y, 'z': fn(x, y), 'uncertainty_m': 0.05,
                    'source': source, 'provenance': 'TEST_ONLY_OPERATOR_REFERENCE',
                    'observed_at_wall': at, 'max_age_s': max_age,
                    'approval_status': approval}
            item['sha256'] = 'f' * 64 if corrupt_hash else tp.sample_integrity_sha256(item)
            out.append(item)
    return out


def provider(name='flat', **changes):
    return tp.ApprovedSampleTerrainProvider(
        samples(name, **changes), now_wall=NOW)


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


def project(prov, ai=None):
    return dyn.project_dynamic_enu(
        ai=ai if ai is not None else detection(), provider=prov, calibration=CAL,
        uav_position_enu=[10.0, 20.0, 50.0], observation_sim_time_s=1.0,
        telemetry_sim_time_s=1.0, image_sha256='a' * 64,
        run_id='SS_TEST_RUN', event_id='evt-1', observation_wall_time=NOW)


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def t_current_world_unavailable():
    out = dyn.project_dynamic_enu(
        ai=detection(), calibration=CAL, uav_position_enu=[10.0, 20.0, 50.0],
        observation_sim_time_s=1.0, telemetry_sim_time_s=1.0,
        image_sha256='a' * 64, run_id='SS_TEST_RUN', event_id='evt-1',
        observation_wall_time=NOW)
    ok = (out['status'] == tp.UNAVAILABLE and out['fixed_height_used'] is False
          and 'operator-approved terrain reference' in out['missing_input'])
    return ok, {'status': out['status']}


def t_valid_approved_samples():
    prov = provider('flat')
    out = project(prov)
    ok = (out['status'] == 'DYNAMIC_ENU_PROJECTED'
          and out['fixed_height_used'] is False
          and len(prov.integrity_digest()) == 64)
    return ok, {'digest': prov.integrity_digest()[:12]}


def t_changing_terrain():
    prov = provider('flat')
    before = project(prov)['target_height']['z_m']
    status = prov.update(samples('sloped'))
    after = project(prov)['target_height']['z_m']
    ok = (status['status'] == 'TERRAIN_UPDATED' and after > before + 1.0)
    return ok, {'before': round(before, 3), 'after': round(after, 3)}


def t_sloped_uneven():
    out = {}
    ok = True
    for name in ('sloped', 'uneven'):
        try:
            res = project(provider(name))
            out[name] = round(res['target_height']['z_m'], 3)
            ok = ok and res['fixed_height_used'] is False
        except Exception as exc:
            out[name] = repr(exc)
            ok = False
    return ok, out


def t_stale_samples():
    ok, msg = expect_error(lambda: project(provider(when=NOW - 100, max_age=5)),
                           'stale terrain height')
    return ok, {'detail': msg}


def t_invalid_hashes():
    ok, msg = expect_error(lambda: provider(corrupt_hash=True),
                           'integrity hash mismatch')
    return ok, {'detail': msg}


def t_insufficient_samples():
    prov = provider(count=1)
    ok, msg = expect_error(lambda: prov.sample(10, 20, NOW), 'insufficient terrain samples')
    return ok, {'detail': msg}


def t_ground_truth_injection():
    ok1, msg1 = expect_error(
        lambda: provider(source='SIMULATOR_GROUND_TRUTH'), 'ground-truth')
    ok2, msg2 = expect_error(
        lambda: dyn.validate_ai_detection(
            detection(true_enu=[1, 2]), expected_session='SS_TEST_RUN',
            expected_event_id='evt-1', expected_uav_id=1), 'ground-truth')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_missing_inputs():
    ok1, msg1 = expect_error(lambda: tp.ApprovedSampleTerrainProvider([], now_wall=NOW),
                             'terrain samples missing')
    ok2, msg2 = expect_error(lambda: tp.sample_integrity_sha256({'x': 1}),
                             'integrity fields missing')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_ai_metric_rejected():
    ok, msg = expect_error(
        lambda: dyn.validate_ai_detection(
            detection(height=3.0), expected_session='SS_TEST_RUN',
            expected_event_id='evt-1', expected_uav_id=1), 'AI metric field')
    return ok, {'detail': msg}


def t_current_world_with_approved_reference():
    path = TMP / 'approved_terrain.json'
    path.write_text(json.dumps({'source_identity': 'TEST_ONLY_APPROVED_REFERENCE',
                                'samples': samples('flat')}), encoding='utf-8')
    env = {tp.REFERENCE_FILE_ENV: str(path)}
    out = tp.current_world_availability(env=env)
    return (out['status'] == 'TERRAIN_AVAILABLE'
            and out['fixed_height_used'] is False), {'status': out['status']}


TESTS = [
    ('current_world_unavailable', t_current_world_unavailable),
    ('valid_approved_samples', t_valid_approved_samples),
    ('changing_terrain', t_changing_terrain),
    ('sloped_uneven_terrain', t_sloped_uneven),
    ('stale_samples', t_stale_samples),
    ('invalid_hashes', t_invalid_hashes),
    ('insufficient_samples', t_insufficient_samples),
    ('ground_truth_injection', t_ground_truth_injection),
    ('missing_inputs', t_missing_inputs),
    ('ai_metric_rejected', t_ai_metric_rejected),
    ('current_world_with_approved_reference', t_current_world_with_approved_reference),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:240])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
