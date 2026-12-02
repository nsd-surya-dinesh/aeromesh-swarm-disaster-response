#!/usr/bin/env python3
"""FOCUSED TEST ONLY — ENU strictness and GCS preflight contracts.

All values are TEST_ONLY in-memory fixtures. No certificate, key, endpoint or
trust root is created. No live network or runtime is used.
"""
from __future__ import annotations
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_enu_projection as enu
import r1_gcs_preflight as gcs

BASE = Path(__file__).resolve().parent
SHA = 'a' * 64
ENV = 'SS_ENU_PROJECTION_ENABLED'


def enu_calibration():
    return {
        'approval_status': 'OPERATOR_APPROVED', 'calibration_id': 'CAL-TEST',
        'approval_reference': 'REF-TEST', 'method': 'MATH_UNIT_CHECK',
        'measurement_class': 'MEASURED',
        'source_assets': {'model.sdf': SHA}, 'source_sha256': SHA,
        'intrinsics': {'fx': 200.0, 'fy': 200.0, 'cx': 320.0, 'cy': 240.0,
                       'width': 640.0, 'height': 480.0},
        'camera_to_body': [[1, 0, 0], [0, -1, 0], [0, 0, -1]],
        'body_to_enu': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
    }


def enu_project(**changes):
    cal = enu_calibration()
    args = dict(corner_px=[320.0, 240.0], calibration=cal,
                uav_position_enu=[0.0, 0.0, 15.0], target_plane_z_m=0.0,
                observation_sim_time_s=10.0, telemetry_sim_time_s=10.0,
                run_id='RUN-TEST', image_sha256=SHA)
    args.update(changes)
    return enu.project_corner_to_enu(**args)


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:140]
    return False, 'no exception'


def t_enu_valid_projection():
    import os
    os.environ[ENV] = '1'
    try:
        out = enu_project()
        ok = (out['enu'] == [0.0, 0.0] and out['ground_truth_read'] is False
              and out['coordinates_invented'] is False)
    finally:
        os.environ.pop(ENV, None)
    return ok, {}


def t_enu_missing_calibration_rejected():
    import os
    os.environ[ENV] = '1'
    cal = enu_calibration(); cal.pop('source_assets')
    ok, _ = expect_error(lambda: enu_project(calibration=cal), 'source assets missing')
    os.environ.pop(ENV, None)
    return ok, {}


def t_enu_unapproved_rejected():
    import os
    os.environ[ENV] = '1'
    cal = enu_calibration(); cal['approval_status'] = None
    ok, _ = expect_error(lambda: enu_project(calibration=cal), 'not operator approved')
    os.environ.pop(ENV, None)
    return ok, {}


def t_enu_stale_timestamp_rejected():
    import os
    os.environ[ENV] = '1'
    ok, _ = expect_error(lambda: enu_project(telemetry_sim_time_s=20.0), 'timestamp mismatch')
    os.environ.pop(ENV, None)
    return ok, {}


def t_enu_out_of_bounds_rejected():
    import os
    os.environ[ENV] = '1'
    ok, _ = expect_error(lambda: enu_project(corner_px=[700.0, 240.0]), 'outside image')
    os.environ.pop(ENV, None)
    return ok, {}


def t_enu_ground_truth_source_rejected():
    # ENU source label is fixed; ground truth cannot enter as a source.
    return enu.ENU_SOURCE == 'VERIFIED_GEOMETRIC_PROJECTION' and 'GROUND' not in enu.ENU_SOURCE, {}


def gcs_env(**changes):
    now = time.time()
    trust = {'mode': 'APPROVED_PRIVATE_NETWORK', 'policy_id': 'POLICY-TEST',
             'approved_by': 'SS_OFFLINE_TEST', 'evidence_ref': 'REF-TEST',
             'verified_at': now, 'expires_at': now + 3600.0, 'max_age_s': 3600.0}
    clock = {'method': 'NTP', 'clock_domain': 'WALL_TIME', 'source': 'TEST',
             'measured_at': now, 'offset_s': 0.0, 'uncertainty_s': 0.01,
             'evidence_ref': 'fixture://clock', 'verifier': 'TEST', 'evidence_id': SHA}
    value = {
        'SS_GCS_HOST': '127.0.0.1', 'SS_GCS_PORT': '15000',
        'SS_GCS_TRUST_POLICY_JSON': json.dumps(trust),
        'SS_GCS_CLOCK_EVIDENCE_JSON': json.dumps(clock),
        'SS_GCS_DESTINATION_ID': 'ORG_GCS', 'SS_GCS_RECEIVER_ID': 'GCS_A',
        'SS_GCS_EVIDENCE_JOURNAL': '/evidence/gcs.jsonl',
        'SS_GCS_ANCHOR_TRUST_ROOT_ID': 'ROOT-TEST',
        'SS_GCS_ANCHOR_ATTESTATION_PATH': '/evidence/anchor.json',
        'SS_GCS_ANCHOR_KEY_FILE': '/secure/anchor.key',
        'SS_GCS_VERIFIER_ID': 'VERIFIER-TEST',
        'SS_GCS_VERIFIER_PROCEDURE_REF': 'PROCEDURE-TEST',
    }
    value.update(changes)
    return value


def t_gcs_valid_config():
    out = gcs.validate_gcs_preflight(env=gcs_env(), now=time.time(), check_files=False)
    ok = out['status'] == 'READY_FOR_LIVE_VERIFICATION' and not out['missing'] and not out['errors']
    return ok, {'status': out['status']}


def t_gcs_missing_config():
    env = gcs_env(); env.pop('SS_GCS_TRUST_POLICY_JSON')
    out = gcs.validate_gcs_preflight(env=env, now=time.time(), check_files=False)
    return out['status'] == 'BLOCKED' and 'SS_GCS_TRUST_POLICY_JSON_OR_PATH' in out['missing'], {}


def t_gcs_invalid_trust():
    env = gcs_env()
    trust = json.loads(env['SS_GCS_TRUST_POLICY_JSON']); trust['mode'] = 'INVALID'
    env['SS_GCS_TRUST_POLICY_JSON'] = json.dumps(trust)
    out = gcs.validate_gcs_preflight(env=env, now=time.time(), check_files=False)
    return out['status'] == 'BLOCKED' and any('TRUST' in e or 'trust' in e for e in out['errors']), {'errors': out['errors'][:2]}


def t_gcs_clock_failure():
    env = gcs_env()
    clock = json.loads(env['SS_GCS_CLOCK_EVIDENCE_JSON']); clock['measured_at'] = time.time() - 10000
    env['SS_GCS_CLOCK_EVIDENCE_JSON'] = json.dumps(clock)
    out = gcs.validate_gcs_preflight(env=env, now=time.time(), check_files=False)
    return (out['status'] == 'BLOCKED'
            and any('CLOCK_EVIDENCE_STALE' in e for e in out['errors'])), {'errors': out['errors'][:2]}


def t_gcs_verifier_failure():
    env = gcs_env(); env['SS_GCS_VERIFIER_ID'] = 'TEST_ONLY'
    out = gcs.validate_gcs_preflight(env=env, now=time.time(), check_files=False)
    return out['status'] == 'BLOCKED' and any('placeholder' in e.lower() for e in out['errors']), {'errors': out['errors'][:2]}


def t_gcs_verifier_args_preserved():
    env = gcs_env()
    argv = gcs.verifier_command_from_env(env)
    ok = ('--anchor-key-file' in argv and '/secure/anchor.key' in argv
          and '--trust-root-id' in argv and 'ROOT-TEST' in argv)
    return ok, {'arg_count': len(argv)}


TESTS = [
    ('enu_valid_projection', t_enu_valid_projection),
    ('enu_missing_calibration_rejected', t_enu_missing_calibration_rejected),
    ('enu_unapproved_rejected', t_enu_unapproved_rejected),
    ('enu_stale_timestamp_rejected', t_enu_stale_timestamp_rejected),
    ('enu_out_of_bounds_rejected', t_enu_out_of_bounds_rejected),
    ('enu_ground_truth_source_rejected', t_enu_ground_truth_source_rejected),
    ('gcs_valid_config', t_gcs_valid_config),
    ('gcs_missing_config', t_gcs_missing_config),
    ('gcs_invalid_trust', t_gcs_invalid_trust),
    ('gcs_clock_failure', t_gcs_clock_failure),
    ('gcs_verifier_failure', t_gcs_verifier_failure),
    ('gcs_verifier_args_preserved', t_gcs_verifier_args_preserved),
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
