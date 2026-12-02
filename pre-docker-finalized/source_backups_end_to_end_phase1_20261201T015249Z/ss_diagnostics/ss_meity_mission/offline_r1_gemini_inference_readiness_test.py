#!/usr/bin/env python3
"""FOCUSED TEST ONLY — Gemini inference readiness gates.

No API call, no simulation, no credential value handling and no genuine or
fabricated inference is produced. All records are TEST_ONLY fixtures used to
verify that failure/fixture paths are rejected.
"""
from __future__ import annotations

import hashlib, json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_gemini_inference as gemini
import r1_gemini_inference_readiness as ready

NOW = time.time()
PAYLOAD = b'test-only-genuine-shaped-camera-frame' * 4
SHA = hashlib.sha256(PAYLOAD).hexdigest()
MODEL = gemini.model_name()


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def request(**changes):
    args = dict(mode=gemini.CV, payload=PAYLOAD, original_sha256=SHA,
                uav_id=1, event_id='evt-1', session_id='SS_TEST_RUN',
                width=8, height=8, frame_capture_wall_time=NOW - 0.5,
                approved_model=MODEL, now_wall=NOW, context={})
    args.update(changes)
    return ready.validate_request(**args)


def good_output():
    return {'classification': 'survivor', 'priority': 5.0, 'hazard': 'none',
            'recommendation': 'inspect', 'confidence': 0.8}


def good_record(req):
    output = good_output()
    canonical = json.dumps(output, sort_keys=True, separators=(',', ':')).encode()
    return {
        'status': 'INFERENCE_COMPLETED', 'classification': 'GENUINE_GEMINI_INFERENCE',
        'physical_mavlink': False, 'output': output,
        'output_sha256': hashlib.sha256(canonical).hexdigest(),
        'mode': req['mode'], 'uav_id': req['uav_id'], 'event_id': req['event_id'],
        'session_id': req['session_id'], 'model': req['model'],
        'original_sha256': req['original_sha256'], 'input_sha256': req['input_sha256'],
        'request_wall_time': NOW - 0.4, 'response_wall_time': NOW - 0.1,
        'latency_s': 0.3,
    }


def t_secure_credential_status():
    out = ready.secure_credential_status()
    ok = (out['value_disclosed'] is False and out['value_hashed'] is False
          and out['value_logged'] is False and isinstance(out['source'], str))
    return ok, {'source': out['source'], 'present': out['present']}


def t_valid_request_and_result():
    req = request()
    out = ready.validate_result(good_record(req), request=req, now_wall=NOW)
    return out['status'] == 'VALID' and out['ground_truth_read'] is False, {'status': out['status']}


def t_malformed_output():
    req = request()
    ok1, msg1 = expect_error(lambda: gemini.validate_structured('not-json', gemini.CV),
                             'structured output missing')
    bad = good_record(req)
    bad.update({'status': 'UNAVAILABLE', 'classification': 'NO_GENUINE_INFERENCE',
                'output': None, 'output_sha256': None, 'error': 'JSONDecodeError'})
    ok2, msg2 = expect_error(lambda: ready.validate_result(bad, request=req, now_wall=NOW),
                             'no genuine inference')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_invalid_schema():
    ok, msg = expect_error(
        lambda: gemini.validate_structured({'classification': 'survivor'}, gemini.CV),
        'required structured fields')
    return ok, {'detail': msg}


def t_missing_image():
    ok, msg = expect_error(lambda: request(payload=b''), 'camera frame payload missing')
    return ok, {'detail': msg}


def t_hash_mismatch():
    ok, msg = expect_error(lambda: request(original_sha256='a' * 64), 'hash mismatch')
    return ok, {'detail': msg}


def t_timeout_record():
    req = request()
    bad = good_record(req)
    bad.update({'status': 'UNAVAILABLE', 'classification': 'NO_GENUINE_INFERENCE',
                'output': None, 'output_sha256': None, 'error': 'TimeoutError'})
    ok, msg = expect_error(lambda: ready.validate_result(bad, request=req, now_wall=NOW),
                           'no genuine inference')
    return ok, {'detail': msg}


def t_api_failure_record():
    req = request()
    bad = good_record(req)
    bad.update({'status': 'UNAVAILABLE', 'classification': 'NO_GENUINE_INFERENCE',
                'output': None, 'output_sha256': None, 'error': 'ApiException'})
    ok, msg = expect_error(lambda: ready.validate_result(bad, request=req, now_wall=NOW),
                           'no genuine inference')
    return ok, {'detail': msg}


def t_ground_truth_input():
    ok, msg = expect_error(lambda: request(context={'true_enu': [1, 2]}), 'ground-truth')
    return ok, {'detail': msg}


def t_uav_identity():
    ok, msg = expect_error(lambda: request(uav_id=9), 'uav identity')
    return ok, {'detail': msg}


def t_model_identity():
    ok, msg = expect_error(lambda: request(approved_model='not-the-approved-model'),
                           'model identity')
    return ok, {'detail': msg}


def t_output_provenance_tamper():
    req = request()
    bad = good_record(req)
    bad['output']['classification'] = 'tampered'
    ok, msg = expect_error(lambda: ready.validate_result(bad, request=req, now_wall=NOW),
                           'output provenance hash mismatch')
    return ok, {'detail': msg}


def t_gate_bypass_blocked():
    req = request()
    status = ready.validate_result(good_record(req), request=req, now_wall=NOW)
    blocked = ready.assert_no_gate_bypass(
        status, enu_verified=False, gcs_verified=False, safety_verified=False)
    ready_gate = ready.assert_no_gate_bypass(
        status, enu_verified=True, gcs_verified=True, safety_verified=True)
    ok = (blocked['mission_gate_status'] == 'BLOCKED'
          and blocked['inference_result_accepted_as_gate'] is False
          and blocked['runtime_authorization_granted'] is False
          and ready_gate['mission_gate_status'] == 'READY_FOR_SEPARATE_VERIFICATION')
    return ok, {'blocked': blocked['mission_gate_status']}


TESTS = [
    ('secure_credential_status', t_secure_credential_status),
    ('valid_request_and_result', t_valid_request_and_result),
    ('malformed_output', t_malformed_output),
    ('invalid_schema', t_invalid_schema),
    ('missing_image', t_missing_image),
    ('hash_mismatch', t_hash_mismatch),
    ('timeout_record', t_timeout_record),
    ('api_failure_record', t_api_failure_record),
    ('ground_truth_input', t_ground_truth_input),
    ('uav_identity', t_uav_identity),
    ('model_identity', t_model_identity),
    ('output_provenance_tamper', t_output_provenance_tamper),
    ('gate_bypass_blocked', t_gate_bypass_blocked),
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
