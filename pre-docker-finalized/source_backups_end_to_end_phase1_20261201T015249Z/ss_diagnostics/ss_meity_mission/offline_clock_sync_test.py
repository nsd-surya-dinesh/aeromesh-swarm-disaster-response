#!/usr/bin/env python3
"""Offline clock evidence, four-timestamp probe and uncertainty tests."""
import copy
import hashlib
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clock_sync import (ClockSyncEvidence, calculate_four_timestamp_sample,
                        encode_clock_samples, make_clock_probe_request,
                        make_clock_probe_response, persist_clock_evidence_bundle,
                        summarize_clock_samples)
from delivery_metrics import latency_measurement

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_clock_sync_offline_20261126_production_pipeline_source_closure.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def sample(offset=0.2, rtt=0.04):
    # Server clock is ahead by offset; symmetric network delay.
    t1 = 1000.0
    t1m = 10.0
    t2 = t1 + offset + (rtt - 0.001) / 2.0
    t3 = t2 + 0.001
    t4 = t1 + rtt
    t4m = t1m + rtt
    req = make_clock_probe_request('nonce-%d' % len(str(offset)), t1, t1m)
    resp = make_clock_probe_response(req, t2, t3, 0.001)
    return calculate_four_timestamp_sample(req, resp, t4, t4m)


def t_probe_roundtrip_and_offset():
    value = sample()
    assert value['valid'] is True
    assert abs(value['offset_s'] - 0.2) < 1e-9
    assert abs(value['rtt_s'] - 0.04) < 1e-9
    return value


def t_nonce_mismatch_rejected():
    req = make_clock_probe_request('nonce-a', 1.0, 1.0)
    resp = make_clock_probe_response(req, 1.01, 1.02, 0.01)
    resp['nonce'] = 'nonce-b'
    try:
        calculate_four_timestamp_sample(req, resp, 1.03, 1.03)
    except ValueError:
        return {'rejected': True}
    raise AssertionError('nonce mismatch accepted')


def t_negative_delay_invalid():
    req = make_clock_probe_request('nonce-c', 1.0, 1.0)
    resp = make_clock_probe_response(req, 1.0, 1.0, 0.0)
    value = calculate_four_timestamp_sample(req, resp, 1.0, 0.5)
    assert value['valid'] is False and value['rtt_s'] < 0
    return value


def t_summary_and_evidence():
    samples = [sample(offset=0.2 + (i % 5) * 0.0001) for i in range(100)]
    evidence = summarize_clock_samples(samples, 'FIXTURE_PATH', 'fixture://raw',
                                       'TEST_VERIFIER', now=1001.0,
                                       uav_resolution_s=0.001,
                                       gcs_resolution_s=0.001)
    assert evidence.sample_count == 100 and evidence.is_valid(now=1001.0)
    assert abs(evidence.offset_s - 0.20002) < 0.001
    assert evidence.uncertainty_s <= 0.1
    assert evidence.evidence_id and evidence.evidence_id == evidence.to_dict()['evidence_id']
    return evidence.to_dict()


def t_raw_samples_persisted_and_hash_bound():
    samples = [sample(offset=0.2 + (i % 5) * 0.0001) for i in range(100)]
    evidence = summarize_clock_samples(samples, 'FIXTURE_PATH', 'fixture://raw',
                                       'TEST_VERIFIER', now=1001.0,
                                       uav_resolution_s=0.001,
                                       gcs_resolution_s=0.001)
    root = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_clock_raw_closure')
    root.mkdir(parents=True, exist_ok=True)
    raw = root / 'raw.jsonl'
    saved = root / 'evidence.json'
    result = persist_clock_evidence_bundle(samples, evidence, raw, saved)
    assert result['raw_samples_sha256'] == evidence.raw_samples_sha256
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == evidence.raw_samples_sha256
    assert json.loads(saved.read_text())['evidence_id'] == evidence.evidence_id
    return result


def t_clock_step_policy_enforced():
    base = dict(method='NTP', clock_domain='WALL_TIME', source='NTP',
                measured_at=100.0, offset_s=0.0, uncertainty_s=0.01,
                evidence_ref='fixture://clock', verifier='TEST',
                max_clock_step_s=0.05)
    try:
        ClockSyncEvidence(**dict(base, clock_step_events=[{
            'step_s': 0.06, 'at_wall_time': 100.0,
            'evidence_ref': 'fixture://step'}]))
    except ValueError:
        return {'excessive_step_rejected': True}
    raise AssertionError('excessive clock step accepted')


def t_insufficient_samples():
    try:
        summarize_clock_samples([sample() for _ in range(99)], 'FIXTURE', 'fixture://raw',
                                'TEST', now=1001.0)
    except ValueError:
        return {'rejected': True}
    raise AssertionError('insufficient clock samples accepted')


def t_stale_future_excessive_uncertainty():
    base = dict(method='NTP', clock_domain='WALL_TIME', source='NTP',
                measured_at=100.0, offset_s=0.0, uncertainty_s=0.01,
                evidence_ref='fixture://clock', verifier='TEST')
    stale = ClockSyncEvidence(**base)
    assert 'CLOCK_EVIDENCE_STALE' in stale.validate(now=500.0)
    future = ClockSyncEvidence(**dict(base, measured_at=102.0))
    assert 'CLOCK_EVIDENCE_FUTURE' in future.validate(now=100.0)
    try:
        ClockSyncEvidence(**dict(base, uncertainty_s=0.2))
    except ValueError:
        return {'stale': True, 'future': True, 'excessive': True}
    raise AssertionError('excessive uncertainty accepted')


def t_conservative_latency_upper_bound():
    evidence = ClockSyncEvidence(method='NTP', clock_domain='WALL_TIME',
                                 source='NTP', measured_at=100.0, offset_s=0.5,
                                 uncertainty_s=0.6, max_uncertainty_s=0.7,
                                 uav_resolution_s=0.001, gcs_resolution_s=0.001,
                                 evidence_ref='fixture://clock', verifier='TEST')
    value = latency_measurement(100.0, 100.1, 110.0, 110.1,
                                clock_domain='WALL_TIME',
                                endpoint_class='EXTERNAL_GCS',
                                measurement_class='EXTERNAL_RECEIPT_VERIFIED',
                                clock_evidence=evidence, measurement_time=100.0)
    assert abs(value['raw_detection_to_gcs_receipt_s'] - 10.0) < 1e-9
    assert abs(value['detection_to_gcs_receipt_s'] - 9.5) < 1e-9
    assert value['within_10s'] is False
    assert value['latency_upper_bound_s'] > 10.0
    return {'point_s': 9.5, 'upper_bound_s': value['latency_upper_bound_s']}


def t_missing_clock_evidence_unevaluable():
    value = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                clock_domain='WALL_TIME',
                                endpoint_class='EXTERNAL_GCS',
                                clock_synchronized=True, measurement_time=100.0)
    assert value['sla_evaluable'] is False and value['within_10s'] is None
    assert 'CLOCK_EVIDENCE_MISSING' in value['clock_validation_errors']
    return {'boolean_declaration_rejected': True}


def t_clock_domain_mismatch():
    try:
        ClockSyncEvidence(method='NTP', clock_domain='MONOTONIC', source='NTP',
                          measured_at=100.0, offset_s=0.0, uncertainty_s=0.01,
                          evidence_ref='fixture://clock', verifier='TEST')
    except ValueError:
        return {'rejected': True}
    raise AssertionError('non-wall cross-host evidence accepted')


for name, fn in [
    ('probe_roundtrip_and_offset', t_probe_roundtrip_and_offset),
    ('nonce_mismatch_rejected', t_nonce_mismatch_rejected),
    ('negative_delay_invalid', t_negative_delay_invalid),
    ('summary_and_evidence', t_summary_and_evidence),
    ('raw_samples_persisted_and_hash_bound', t_raw_samples_persisted_and_hash_bound),
    ('clock_step_policy_enforced', t_clock_step_policy_enforced),
    ('insufficient_samples', t_insufficient_samples),
    ('stale_future_excessive_uncertainty', t_stale_future_excessive_uncertainty),
    ('conservative_latency_upper_bound', t_conservative_latency_upper_bound),
    ('missing_clock_evidence_unevaluable', t_missing_clock_evidence_unevaluable),
    ('clock_domain_mismatch', t_clock_domain_mismatch),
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
