#!/usr/bin/env python3
"""FOCUSED TEST ONLY — Gemini integration contract.

All API responses below are injected fakes. These tests validate validation,
retry, timeout/fallback, secret containment and schema guards only. They are
NOT evidence of real Gemini connectivity or real inference.
"""
from __future__ import annotations
import hashlib, json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_gemini_inference as gem
import r1_ai_inference_adapter as adapter

KEY = gem.KEY_ENV
EN = gem.ENABLE_ENV


class FakeSchema:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeConfig(FakeSchema):
    pass


class FakePart(FakeSchema):
    pass


class FakeBlob(FakeSchema):
    pass


class FakeHttpOptions(FakeSchema):
    pass


class FakeTypes:
    Schema = FakeSchema
    GenerateContentConfig = FakeConfig
    Part = FakePart
    Blob = FakeBlob
    HttpOptions = FakeHttpOptions


class RateLimitError(Exception):
    pass


class FakeModels:
    def __init__(self, responses=None, list_names=None, list_error=None):
        self.responses = list(responses or [])
        self.list_names = list_names or ['models/gemini-3.8-flash']
        self.calls = 0          # generation calls; preflight must never increment
        self.list_calls = 0
        self.list_error = list_error

    def generate_content(self, **kwargs):
        self.calls += 1
        item = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return type('R', (), {'text': json.dumps(item)})()

    def list(self):
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return [type('M', (), {'name': n})() for n in self.list_names]


class FakeClient:
    def __init__(self, models):
        self.models = models


def setup(responses=None, model='gemini-3.8-flash'):
    os.environ[KEY] = 'TEST_ONLY_KEY_NEVER_PRINTED'
    os.environ[EN] = '1'
    os.environ[gem.MODEL_ENV] = model
    models = FakeModels(responses)
    return models, lambda: (FakeClient(models), FakeTypes, model)


def cleanup():
    for k in [KEY, EN, gem.MODEL_ENV, gem.TIMEOUT_ENV, gem.RETRIES_ENV,
              adapter.OPTIN_ENV]:
        os.environ.pop(k, None)


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:130]
    return False, 'no exception'


def t_default_model_is_current():
    cleanup()
    assert gem.model_name() == 'gemini-3.8-flash'
    out = gem.preflight()
    return (out['model'] == 'gemini-3.8-flash'
            and out['connectivity'] == 'CONNECTIVITY_NOT_VERIFIED'), {'model': out['model']}


def t_model_override_preserved():
    cleanup()
    os.environ[gem.MODEL_ENV] = 'gemini-override-check'
    value = gem.model_name()
    os.environ.pop(gem.MODEL_ENV, None)
    return value == 'gemini-override-check', {'override': value}


def t_no_key_fails_closed():
    cleanup()
    # Opt-in enabled but no credential: must refuse before any API call.
    os.environ[EN] = '1'
    refused, _ = expect_error(
        lambda: gem.run_inference(mode=gem.RELAY, payload=b'msg',
                                  original_sha256='a' * 64, uav_id=1,
                                  event_id='e', session_id='S'),
        'credential unavailable')
    return bool(refused), {}


def t_preflight_no_key_reports_not_verified():
    cleanup()
    out = gem.preflight()
    return (out['key_present'] is False
            and out['connectivity'] == 'CONNECTIVITY_NOT_VERIFIED'
            and out['model_available'] is False), {'error': out['error']}


def t_valid_structured_output():
    models, client = setup([{'summary': 'relay OK', 'priority': 3,
                             'hazard': 'none', 'recommendation': 'continue',
                             'confidence': 0.8}])
    gem._client = client
    out = gem.run_inference(mode=gem.RELAY, payload=b'genuine relay text',
                            original_sha256='a' * 64, uav_id=2, event_id='ev',
                            session_id='S')
    ok = (out['status'] == 'INFERENCE_COMPLETED'
          and out['output']['confidence'] == 0.8
          and isinstance(out['latency_s'], float)
          and out['model'] == 'gemini-3.8-flash'
          and out['response_utc'] and out['request_utc']
          and 'TEST_ONLY_KEY_NEVER_PRINTED' not in json.dumps(out))
    return ok, {'status': out['status'], 'attempts': out['attempts']}


def t_command_field_rejected():
    models, client = setup([{'summary': 'x', 'priority': 1, 'hazard': 'y',
                             'recommendation': 'z', 'confidence': 0.5,
                             'command': 'ARM'}])
    gem._client = client
    out = gem.run_inference(mode=gem.RELAY, payload=b'msg',
                            original_sha256='a' * 64, uav_id=1,
                            event_id='e', session_id='S')
    return (out['status'] == 'UNAVAILABLE' and out['output'] is None
            and out['classification'] == 'NO_GENUINE_INFERENCE'), {}


def t_target_id_fallback_rejected():
    models, client = setup([{'summary': 'x', 'priority': 9, 'hazard': 'y',
                             'recommendation': 'z', 'confidence': 0.9,
                             'Analyzed_By': 'Gemini-Local-Engine'}])
    gem._client = client
    out = gem.run_inference(mode=gem.RELAY, payload=b'msg',
                            original_sha256='a' * 64, uav_id=1,
                            event_id='e', session_id='S')
    return out['status'] == 'UNAVAILABLE', {}


def t_rate_limit_retry_bounded():
    models, client = setup([RateLimitError('429'),
                            {'summary': 'ok', 'priority': 2, 'hazard': 'none',
                             'recommendation': 'continue', 'confidence': 0.7}])
    gem._client = client
    out = gem.run_inference(mode=gem.RELAY, payload=b'msg',
                            original_sha256='a' * 64, uav_id=1,
                            event_id='e', session_id='S', sleeper=lambda s: None)
    ok = (out['status'] == 'INFERENCE_COMPLETED' and out['attempts'] == 2
          and out['rate_limit_events'] == 1)
    return ok, {'attempts': out['attempts']}


def t_failure_fallback_no_fabrication():
    models, client = setup([RuntimeError('boom')])
    gem._client = client
    out = gem.run_inference(mode=gem.RELAY, payload=b'msg',
                            original_sha256='a' * 64, uav_id=1,
                            event_id='e', session_id='S', sleeper=lambda s: None)
    ok = (out['status'] == 'UNAVAILABLE' and out['output'] is None
          and out['output_sha256'] is None
          and out['classification'] == 'NO_GENUINE_INFERENCE'
          and 'boom' not in json.dumps(out))
    return ok, {'error': out['error']}


def _preflight_diagnostic(code, status, message='synthetic diagnostic'):
    cleanup()
    setup()
    from google.genai import errors
    payload = {'error': {}}
    if status is not None:
        payload['error']['status'] = status
    payload['error']['message'] = message
    err = errors.ClientError(code, payload)
    gem._client = lambda: (FakeClient(FakeModels(list_error=err)),
                           FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    return out


def t_preflight_http_400():
    out = _preflight_diagnostic(400, 'INVALID_ARGUMENT')
    ok = (out['error'] == 'ClientError' and out['error_code'] == 400
          and out['error_status'] == 'INVALID_ARGUMENT'
          and out['connectivity'] == 'CONNECTIVITY_NOT_VERIFIED')
    return ok, {'code': out['error_code'], 'status': out['error_status']}


def t_preflight_http_403():
    out = _preflight_diagnostic(403, 'PERMISSION_DENIED')
    ok = (out['error_code'] == 403 and out['error_status'] == 'PERMISSION_DENIED')
    return ok, {'code': out['error_code'], 'status': out['error_status']}


def t_preflight_http_429():
    out = _preflight_diagnostic(429, 'RESOURCE_EXHAUSTED')
    ok = (out['error_code'] == 429 and out['error_status'] == 'RESOURCE_EXHAUSTED')
    return ok, {'code': out['error_code'], 'status': out['error_status']}


def t_preflight_missing_status():
    out = _preflight_diagnostic(500, None, 'upstream failure')
    ok = (out['error_code'] == 500 and out['error_status'] is None
          and isinstance(out['error_message'], str))
    return ok, {'code': out['error_code'], 'status': out['error_status']}


def t_preflight_secret_redaction():
    secrets = ['AIza_REDACTION_TEST_VALUE', 'Bearer TEST_TOKEN_PLACEHOLDER',
               'https://example.com/v1?key=TEST_KEY_PLACEHOLDER',
               'AQ_TEST_JWT_PLACEHOLDER_123456789']
    message = ('GEMINI_API_KEY=' + secrets[0] + ' ' + secrets[1] + ' '
               + secrets[2] + ' ' + secrets[3])
    out = _preflight_diagnostic(400, 'INVALID_ARGUMENT', message)
    blob = json.dumps(out, sort_keys=True)
    leaked = [s for s in secrets if s in blob]
    ok = (out['error_code'] == 400 and not leaked
          and 'REDACTED' in out['error_message'])
    return ok, {'leaked_count': len(leaked)}


def t_preflight_deadline_bounded_and_consistent():
    cleanup()
    setup()
    models = FakeModels()
    gem._client = lambda: (FakeClient(models), FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    bounded = (gem.PREFLIGHT_TIMEOUT_S >= 10.0 and gem.PREFLIGHT_TIMEOUT_S <= 30.0)
    ok = (bounded and out['connectivity'] == 'CONNECTIVITY_OK'
          and models.calls == 0 and models.list_calls == 1)
    return ok, {'deadline_s': gem.PREFLIGHT_TIMEOUT_S,
                'generation_calls': models.calls}


def t_preflight_list_success_is_connectivity_ok():
    cleanup()
    setup()
    models = FakeModels()
    gem._client = lambda: (FakeClient(models), FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    ok = (out['connectivity'] == 'CONNECTIVITY_OK'
          and out['model_available'] is True
          and out['error'] is None and models.calls == 0)
    return ok, {'connectivity': out['connectivity'],
                'generation_calls': models.calls}


def t_preflight_list_failure_not_verified():
    cleanup()
    setup()
    from google.genai import errors
    err = errors.ClientError(503, {'error': {'status': 'UNAVAILABLE',
                                             'message': 'synthetic list failure'}})
    models = FakeModels(list_error=err)
    gem._client = lambda: (FakeClient(models), FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    ok = (out['connectivity'] == 'CONNECTIVITY_NOT_VERIFIED'
          and out['model_available'] is False
          and out['error'] == 'ClientError'
          and out['error_code'] == 503 and models.calls == 0)
    return ok, {'error': out['error'], 'code': out['error_code']}


def t_preflight_model_unavailable_not_verified():
    cleanup()
    setup()
    models = FakeModels(list_names=['models/gemini-other'])
    gem._client = lambda: (FakeClient(models), FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    ok = (out['connectivity'] == 'CONNECTIVITY_NOT_VERIFIED'
          and out['model_available'] is False and models.calls == 0)
    return ok, {'model_available': out['model_available']}


def t_preflight_quota_never_inferred():
    cleanup()
    setup()
    gem._client = lambda: (FakeClient(FakeModels()), FakeTypes, 'gemini-3.8-flash')
    out = gem.preflight()
    cleanup()
    return out['quota_billing'] == 'NOT_VERIFIED', {'quota': out['quota_billing']}


def t_preflight_no_generation_request():
    cleanup()
    setup()
    models = FakeModels()
    gem._client = lambda: (FakeClient(models), FakeTypes, 'gemini-3.8-flash')
    gem.preflight()
    cleanup()
    return models.calls == 0 and models.list_calls >= 1, {
        'generation_calls': models.calls, 'list_calls': models.list_calls}


def t_http_timeout_enforced():
    models, client = setup([{'summary': 'ok', 'priority': 1, 'hazard': 'none',
                             'recommendation': 'continue', 'confidence': 0.6}])
    gem._client = client
    os.environ[gem.TIMEOUT_ENV] = '3.0'
    seen = {}
    def call(c, t, m, contents, config, timeout):
        seen['timeout_ms'] = getattr(config.http_options, 'timeout', None)
        seen['timeout_s'] = timeout
        return json.dumps({'summary': 'ok', 'priority': 1, 'hazard': 'none',
                           'recommendation': 'continue', 'confidence': 0.6})
    out = gem.run_inference(mode=gem.RELAY, payload=b'msg',
                            original_sha256='a' * 64, uav_id=1,
                            event_id='e', session_id='S', call_api=call)
    return (out['status'] == 'INFERENCE_COMPLETED'
            and seen.get('timeout_ms') == 3000 and seen.get('timeout_s') == 3.0), seen


def t_adapter_wiring_contract():
    os.environ[adapter.OPTIN_ENV] = '1'
    fake_output = {'summary': 'ok', 'priority': 2, 'hazard': 'none',
                   'recommendation': 'continue', 'confidence': 0.7}
    out = adapter.infer(mode=adapter.RELAY, payload=b'msg', uav_id=1,
                        event_id='e', session_id='S',
                        runner=lambda cfg, p: fake_output,
                        model={'model_name': 'gemini-3.8-flash',
                               'model_version': 'google-genai'},
                        test_only=True)
    ok = (out['status'] == 'INFERENCE_COMPLETED'
          and out['classification'] == 'TEST_ONLY_ADAPTER_CONTRACT'
          and out['output_sha256'] is not None)
    return ok, {}


TESTS = [
    ('default_model_is_current', t_default_model_is_current),
    ('model_override_preserved', t_model_override_preserved),
    ('no_key_fails_closed', t_no_key_fails_closed),
    ('preflight_no_key_not_verified', t_preflight_no_key_reports_not_verified),
    ('valid_structured_output', t_valid_structured_output),
    ('command_field_rejected', t_command_field_rejected),
    ('target_id_fallback_rejected', t_target_id_fallback_rejected),
    ('rate_limit_retry_bounded', t_rate_limit_retry_bounded),
    ('failure_no_fabrication', t_failure_fallback_no_fabrication),
    ('preflight_http_400', t_preflight_http_400),
    ('preflight_http_403', t_preflight_http_403),
    ('preflight_http_429', t_preflight_http_429),
    ('preflight_missing_status', t_preflight_missing_status),
    ('preflight_secret_redaction', t_preflight_secret_redaction),
    ('preflight_deadline_bounded', t_preflight_deadline_bounded_and_consistent),
    ('preflight_list_success', t_preflight_list_success_is_connectivity_ok),
    ('preflight_list_failure', t_preflight_list_failure_not_verified),
    ('preflight_model_unavailable', t_preflight_model_unavailable_not_verified),
    ('preflight_quota_not_verified', t_preflight_quota_never_inferred),
    ('preflight_no_generation', t_preflight_no_generation_request),
    ('http_timeout_enforced', t_http_timeout_enforced),
    ('adapter_wiring_contract', t_adapter_wiring_contract),
]

if __name__ == '__main__':
    cleanup()
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:220])
    cleanup()
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
