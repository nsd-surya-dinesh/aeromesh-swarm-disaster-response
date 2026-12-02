#!/usr/bin/env python3
"""Offline validated GCS configuration and live-pipeline propagation tests."""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline
from clock_sync import ClockSyncEvidence
from gcs_config import GcsConfig, TrustPolicy, resolve_gcs_config
from gcs_transport import ExternalGcsSender

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_gcs_config_offline_20261126_production_pipeline_source_closure.json')
TMP = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r2_config')
TMP.mkdir(parents=True, exist_ok=True)
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def trust(now=None, **changes):
    now = time.time() if now is None else now
    data = {'mode': 'VPN', 'policy_id': 'TEST_POLICY', 'approved_by': 'TEST',
            'evidence_ref': 'fixture://trust', 'verified_at': now,
            'expires_at': now + 300, 'max_age_s': 300}
    data.update(changes)
    return TrustPolicy.from_dict(data)


def clock(now=None, **changes):
    now = time.time() if now is None else now
    data = {'method': 'NTP', 'clock_domain': 'WALL_TIME', 'source': 'TEST_NTP',
            'measured_at': now, 'offset_s': 0.0, 'uncertainty_s': 0.01,
            'evidence_ref': 'fixture://clock', 'verifier': 'TEST'}
    data.update(changes)
    return ClockSyncEvidence.from_dict(data)


def external_env(now=None):
    now = time.time() if now is None else now
    return {'SS_GCS_HOST': '192.0.2.10', 'SS_GCS_PORT': '49281',
            'SS_GCS_DESTINATION_ID': 'ORG_GCS', 'SS_GCS_RECEIVER_ID': 'GCS_A',
            'SS_GCS_EVIDENCE_JOURNAL': str(TMP / 'sender_journal.jsonl'),
            'SS_GCS_TRUST_POLICY_JSON': json.dumps(trust(now).to_dict()
                                                   if hasattr(trust(now), 'to_dict')
                                                   else {'mode': 'VPN', 'policy_id': 'TEST_POLICY',
                                                         'approved_by': 'TEST', 'evidence_ref': 'fixture://trust',
                                                         'verified_at': now, 'expires_at': now + 300,
                                                         'max_age_s': 300}),
            'SS_GCS_CLOCK_EVIDENCE_JSON': json.dumps(clock(now).to_dict())}


def t_missing_endpoint():
    for env in ({}, {'SS_GCS_HOST': '127.0.0.1'}, {'SS_GCS_PORT': '49281'}):
        try:
            GcsConfig.from_env(env)
        except ValueError:
            continue
        raise AssertionError('missing endpoint accepted')
    return {'cases': 3}


def t_malformed_endpoint():
    for host in ('https://gcs.example', 'user@gcs.example', 'gcs.example/path', ''):
        try:
            GcsConfig(host, 49281)
        except ValueError:
            continue
        raise AssertionError('malformed host accepted: %r' % host)
    return {'cases': 4}


def t_invalid_numeric_config():
    for field in ('timeout_s', 'ack_max_age_s', 'packet_ttl_s'):
        for value in (float('nan'), float('inf'), -1.0, 0.0):
            kwargs = {'host': '127.0.0.1', 'port': 49281, field: value}
            try:
                GcsConfig(**kwargs)
            except ValueError:
                continue
            raise AssertionError('invalid %s accepted' % field)
    for port in (0, 65536, True, '49281'):
        try:
            GcsConfig('127.0.0.1', port)
        except ValueError:
            continue
        raise AssertionError('invalid port accepted')
    return {'duration_cases': 12, 'port_cases': 4}


def t_external_requires_trust():
    try:
        GcsConfig('192.0.2.10', 49281, destination_id='ORG_GCS',
                  evidence_class='EXTERNAL_ENDPOINT_PENDING',
                  clock_evidence=clock(), evidence_journal=str(TMP / 'x.jsonl'))
    except ValueError as exc:
        assert 'trust' in str(exc)
        return {'rejected': True}
    raise AssertionError('untrusted external endpoint accepted')


def t_external_requires_clock_and_journal():
    base = {'host': '192.0.2.10', 'port': 49281, 'destination_id': 'ORG_GCS',
            'receiver_id': 'GCS_A',
            'evidence_class': 'EXTERNAL_ENDPOINT_PENDING', 'trust_policy': trust()}
    for missing in ('clock_evidence', 'evidence_journal'):
        data = dict(base)
        if missing != 'clock_evidence':
            data['clock_evidence'] = clock()
        if missing != 'evidence_journal':
            data['evidence_journal'] = str(TMP / 'x.jsonl')
        try:
            GcsConfig(**data)
        except ValueError as exc:
            assert missing in str(exc)
            continue
        raise AssertionError('missing %s accepted' % missing)
    return {'missing_clock_rejected': True, 'missing_journal_rejected': True}


def t_invalid_trust_policy():
    for changes in ({'mode': 'NONE'}, {'expires_at': 1.0},
                    {'approved_by': ''}, {'max_age_s': 0},
                    {'mode': 'MTLS_PROXY'},
                    {'mode': 'MTLS_PROXY', 'ca_sha256': 'bad',
                     'server_cert_sha256': 'a' * 64}):
        try:
            trust(**changes)
        except ValueError:
            continue
        raise AssertionError('invalid trust accepted: %r' % changes)
    return {'cases': 6}


def t_stale_configuration_rejected():
    old = time.time() - 1000
    env = external_env(now=old)
    try:
        GcsConfig.from_env(env)
    except ValueError as exc:
        assert 'STALE' in str(exc) or 'EXPIRED' in str(exc)
        return {'rejected': True}
    raise AssertionError('stale external configuration accepted')


def t_valid_external_config_and_sender():
    env = external_env()
    config = GcsConfig.from_env(env)
    sender = ExternalGcsSender.from_config(config)
    try:
        assert sender.endpoint_class == 'EXTERNAL_GCS'
        assert sender.destination_id == 'ORG_GCS' and sender.receiver_id == 'GCS_A'
        assert sender.clock_evidence.is_valid()
        assert sender.evidence_journal.integrity in ('EMPTY', 'VERIFIED')
    finally:
        sender.close()
    return {'configured': True, 'connected': False}


def t_pipeline_environment_propagation():
    saved = dict(os.environ)
    captured = {}
    original = pipeline._run_live
    env = {'SS_GCS_HOST': '127.0.0.1', 'SS_GCS_PORT': '49299',
           'SS_GCS_TIMEOUT_S': '0.75', 'SS_GCS_RETRIES': '2',
           'SS_GCS_CHUNK_BYTES': '1024'}
    os.environ.update(env)
    def fake_run(duration, evidence_dir, ground_truth=None, external_sender=None,
                 allow_ground_truth=False):
        captured['sender'] = external_sender
        captured['duration'] = duration
        return {'ok': True}
    pipeline._run_live = fake_run
    try:
        result = pipeline.run_live(5, TMP / 'live')
    finally:
        pipeline._run_live = original
        os.environ.clear()
        os.environ.update(saved)
    sender = captured['sender']
    assert result == {'ok': True} and sender is not None
    assert sender.host == '127.0.0.1' and sender.port == 49299
    assert sender.timeout_s == 0.75 and sender.retries == 2 and sender.chunk_bytes == 1024
    assert sender._closed is True
    return {'environment_reached_live_wrapper': True, 'cleanup_verified': True}


def t_pipeline_cli_partial_no_fallback():
    saved = dict(os.environ)
    os.environ['SS_GCS_HOST'] = '127.0.0.1'
    os.environ['SS_GCS_PORT'] = '49299'
    try:
        try:
            resolve_gcs_config(cli_host='127.0.0.1', cli_port=None, environ=os.environ)
        except ValueError:
            return {'partial_cli_rejected': True}
        raise AssertionError('partial CLI silently used environment port')
    finally:
        os.environ.clear()
        os.environ.update(saved)


def t_localhost_classification():
    for host in ('127.0.0.1', '127.0.0.2', 'localhost', '::1'):
        assert GcsConfig(host, 49281).endpoint_class == 'LOCALHOST_GCS'
    return {'loopback_variants': 4}


for name, fn in [
    ('missing_endpoint', t_missing_endpoint),
    ('malformed_endpoint', t_malformed_endpoint),
    ('invalid_numeric_config', t_invalid_numeric_config),
    ('external_requires_trust', t_external_requires_trust),
    ('external_requires_clock_and_journal', t_external_requires_clock_and_journal),
    ('invalid_trust_policy', t_invalid_trust_policy),
    ('stale_configuration_rejected', t_stale_configuration_rejected),
    ('valid_external_config_and_sender', t_valid_external_config_and_sender),
    ('pipeline_environment_propagation', t_pipeline_environment_propagation),
    ('pipeline_cli_partial_no_fallback', t_pipeline_cli_partial_no_fallback),
    ('localhost_classification', t_localhost_classification),
]:
    check(name, fn)

OUT.write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
