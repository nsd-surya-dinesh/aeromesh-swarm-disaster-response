#!/usr/bin/env python3
"""FOCUSED TEST ONLY — AI adapter contract. No real inference, no runtime claim."""
from __future__ import annotations
import hashlib, json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_ai_inference_adapter as ai

ENV = ai.OPTIN_ENV


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:140]
    return False, 'no exception'


def t_default_disabled():
    os.environ.pop(ENV, None)
    ok, _ = expect_error(
        lambda: ai.infer(mode=ai.CV, payload=b'x', uav_id=1, event_id='e',
                         session_id='s', runner=lambda c, p: {'ok': True}), 'opt-in')
    return ok, {}


def t_artifact_hash_verification():
    os.environ[ENV] = '1'
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'model.bin'
        p.write_bytes(b'genuine-model-artifact')
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        os.environ[ai.MODEL_NAME_ENV] = 'test-model'
        os.environ[ai.MODEL_VERSION_ENV] = '1.0'
        os.environ[ai.ARTIFACT_PATH_ENV] = str(p)
        os.environ[ai.ARTIFACT_SHA_ENV] = '0' * 64
        ok, _ = expect_error(lambda: ai.model_configuration(), 'sha256 mismatch')
        os.environ[ai.ARTIFACT_SHA_ENV] = digest
        cfg = ai.model_configuration()
        good = (cfg['artifact_sha256'] == digest
                and cfg.get('credential_present') is False
                and cfg.get('endpoint_sha256') is None)
        os.environ.pop(ai.ARTIFACT_PATH_ENV, None)
        os.environ.pop(ai.ARTIFACT_SHA_ENV, None)
        return ok and good, {}


def t_contract_records_genuine_timing():
    os.environ[ENV] = '1'
    model = {'model_name': 'm', 'model_version': 'v', 'artifact_sha256': 'a' * 64}
    def runner(cfg, payload):
        return {'label': 'survivor', 'confidence': 0.87, 'detail': 'model output'}
    out = ai.infer(mode=ai.CV, payload=b'genuine-image-bytes', uav_id=1,
                   event_id='ev-1', session_id='SS_TEST', runner=runner,
                   model=model, test_only=True)
    ok = (out['status'] == 'INFERENCE_COMPLETED'
          and out['classification'] == 'TEST_ONLY_ADAPTER_CONTRACT'
          and out['input_sha256'] == hashlib.sha256(b'genuine-image-bytes').hexdigest()
          and isinstance(out['inference_latency_s'], float)
          and out['output_sha256'] and out['uav_id'] == 1 and out['session_id'] == 'SS_TEST')
    return ok, {'status': out['status']}


def t_timeout_and_error_fail_closed():
    os.environ[ENV] = '1'
    model = {'model_name': 'm', 'model_version': 'v'}
    def timeout_runner(cfg, p):
        raise TimeoutError()
    def error_runner(cfg, p):
        raise RuntimeError('SECRET_ENDPOINT_VALUE')
    to = ai.infer(mode=ai.RELAY, payload=b'msg', uav_id=2, event_id='e2',
                  session_id='SS_TEST', runner=timeout_runner, model=model,
                  test_only=True)
    er = ai.infer(mode=ai.RELAY, payload=b'msg', uav_id=2, event_id='e2',
                  session_id='SS_TEST', runner=error_runner, model=model,
                  test_only=True)
    ok = (to['status'] == 'TIMEOUT' and er['status'] == 'ERROR'
          and 'SECRET_ENDPOINT_VALUE' not in json.dumps(er))
    return ok, {'timeout': to['status'], 'error': er['status']}


def t_target_id_fallback_rejected():
    os.environ[ENV] = '1'
    model = {'model_name': 'm', 'model_version': 'v'}
    bad = {'Classification': 'Survivor', 'Analyzed_By': 'Gemini-Local-Engine',
           'confidence': 9.5}
    def runner(cfg, p):
        return bad
    out = ai.infer(mode=ai.CV, payload=b'img', uav_id=1, event_id='e',
                   session_id='SS_TEST', runner=runner, model=model, test_only=True)
    ok = out['status'] == 'REJECTED' and 'fabricated' in out['error']
    return ok, {'error': out['error']}


def t_classification_needs_confidence():
    os.environ[ENV] = '1'
    model = {'model_name': 'm', 'model_version': 'v'}
    out = ai.infer(mode=ai.CV, payload=b'img', uav_id=1, event_id='e',
                   session_id='SS_TEST', runner=lambda c, p: {'Classification': 'x'},
                   model=model, test_only=True)
    return out['status'] == 'REJECTED', {'error': out['error']}


TESTS = [
    ('default_disabled', t_default_disabled),
    ('artifact_hash_verification', t_artifact_hash_verification),
    ('contract_records_timing', t_contract_records_genuine_timing),
    ('timeout_and_error_fail_closed', t_timeout_and_error_fail_closed),
    ('target_id_fallback_rejected', t_target_id_fallback_rejected),
    ('classification_needs_confidence', t_classification_needs_confidence),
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
