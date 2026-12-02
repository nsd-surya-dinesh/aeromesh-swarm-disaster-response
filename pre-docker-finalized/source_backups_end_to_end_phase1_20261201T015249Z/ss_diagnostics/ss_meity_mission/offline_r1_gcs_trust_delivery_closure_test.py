#!/usr/bin/env python3
"""FOCUSED TEST ONLY — SS GCS trust/delivery closure validators.

No endpoint, verifier, key, certificate, ACK or timestamp is created. All
fixtures are TEST_ONLY message shapes and are not mission evidence.
"""
from __future__ import annotations

import hashlib, json, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_gcs_trust_delivery_closure as closure
import r1_gcs_preflight as preflight
import delivery_evidence as evidence
import delivery_metrics as metrics

TMP = Path(tempfile.mkdtemp(prefix='ss_gcs_closure_test_'))
NOW = time.time()


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:170]
    return False, 'no exception raised'


def clock_data(raw=True, resolution=True):
    d = {'method': 'FOUR_TIMESTAMP', 'clock_domain': 'WALL_TIME',
         'source': 'TEST_ONLY_TIMING_SOURCE', 'measured_at': NOW,
         'offset_s': 0.001, 'uncertainty_s': 0.002,
         'evidence_ref': 'TEST_ONLY_CLOCK_REF', 'verifier': 'TEST_ONLY_VERIFIER',
         'sample_count': 100, 'min_rtt_s': 0.004, 'min_one_way_s': 0.002,
         'uav_resolution_s': 0.001 if resolution else 0.0,
         'gcs_resolution_s': 0.001 if resolution else 0.0,
         'raw_samples_sha256': 'c' * 64 if raw else None}
    return d


def correlation(sid, wall, endpoint='10.0.0.5:9000'):
    return {'sysid': sid, 'source_port': 14650 + 10 * (sid - 1),
            'event_id': 'evt-%d' % sid, 'capture_wall_time': wall,
            'receipt_sha256': 'a' * 64, 'gcs_endpoint': endpoint}


def sla_measurement(index, external=True):
    return metrics.latency_measurement(
        detection_timestamp=0.0, packet_created_timestamp=0.2,
        gcs_receipt_timestamp=2.0, ack_timestamp=2.05,
        clock_source='WALL_TIME', receipt_valid=True, expired=False,
        clock_domain='WALL_TIME',
        endpoint_class='EXTERNAL_GCS' if external else 'LOCALHOST_TESTED',
        measurement_class='EXTERNAL_RECEIPT_VERIFIED' if external else 'OFFLINE_TEST',
        clock_synchronized=external, clock_evidence=clock_data(),
        measurement_time=NOW, packet_id='pkt-%d' % index)


def archive():
    root = TMP / 'archive'
    (root / 'bag').mkdir(parents=True, exist_ok=True)
    (root / 'bag/metadata.yaml').write_text('TEST_ONLY\n', encoding='utf-8')
    info = {'run_id': 'SS_TEST_RUN', 'ended_utc': '2026-11-30T00:00:00Z',
            'fleet': [{'sysid': s} for s in (1, 2, 3, 4)], 'truth': 'SKIPPED'}
    (root / 'run_info.json').write_text(json.dumps(info), encoding='utf-8')
    digest = hashlib.sha256((root / 'run_info.json').read_bytes()).hexdigest()
    (root / 'SHA256SUMS').write_text('%s  run_info.json\n' % digest, encoding='utf-8')
    return root


def verifier_env():
    return {'SS_GCS_ANCHOR_KEY_FILE': '/secure/operator/managed/anchor.key',
            'SS_GCS_ANCHOR_TRUST_ROOT_ID': 'TEST_ONLY_TRUST_ROOT'}


def t_missing_config_audit():
    out = closure.audit_missing_config(env={})
    ok = (out['status'] == 'BLOCKED' and len(out['missing_fields']) >= 10
          and out['secret_values_exposed'] is False
          and all(item['owner'] for item in out['operator_input_checklist']))
    return ok, {'missing': len(out['missing_fields'])}


def t_placeholder_config_rejected():
    env = {k: 'TEST_ONLY' for k in preflight.REQUIRED_FIELDS}
    env['SS_GCS_TRUST_POLICY_JSON'] = 'TEST_ONLY'
    env['SS_GCS_CLOCK_EVIDENCE_JSON'] = 'TEST_ONLY'
    out = closure.audit_missing_config(env=env)
    errors = ' '.join(out['errors']).lower()
    return ('placeholder' in errors or 'invalid' in errors), {'errors': out['errors'][:4]}


def t_four_uav_correlation_valid():
    records = [correlation(sid, NOW) for sid in (1, 2, 3, 4)]
    out = closure.validate_four_uav_correlation(
        records, run_id='SS_TEST_RUN', now_wall=NOW)
    return (out['status'] == 'CONTRACT_VALID' and out['sysids'] == [1, 2, 3, 4]
            and out['external_delivery_proven'] is False), {'status': out['status']}


def t_loopback_not_external():
    records = [correlation(sid, NOW, endpoint='127.0.0.1:15000') for sid in (1, 2, 3, 4)]
    out = closure.validate_four_uav_correlation(
        records, run_id='SS_TEST_RUN', now_wall=NOW)
    return out['endpoint_class'] == 'LOCALHOST_TESTED', {'class': out['endpoint_class']}


def t_missing_sysid():
    records = [correlation(sid, NOW) for sid in (1, 2, 3)]
    ok, msg = expect_error(
        lambda: closure.validate_four_uav_correlation(
            records, run_id='SS_TEST_RUN', now_wall=NOW), 'four uav')
    return ok, {'detail': msg}


def t_clock_valid():
    out = closure.validate_clock_evidence(clock_data(), now=NOW)
    return out['status'] == 'VALID' and out['sample_count'] == 100, {'status': out['status']}


def t_clock_raw_hash_missing():
    out = closure.validate_clock_evidence(clock_data(raw=False), now=NOW)
    return ('CLOCK_RAW_SAMPLES_HASH_MISSING' in out['errors']
            and out['status'] == 'INVALID'), {'errors': out['errors']}


def t_loopback_receiver_blocked():
    out = closure.validate_receiver_contract(
        sender_result={'endpoint_class': 'LOCALHOST_TESTED'},
        receiver_record={}, require_external=True)
    return (out['status'] == 'BLOCKED'
            and out['reason'] == 'EXTERNAL_ENDPOINT_REQUIRED'), {'status': out['status']}


def t_journal_chain():
    path = TMP / 'journal.jsonl'
    journal = evidence.TamperEvidentJournal(str(path))
    journal.append({'event_id': 'e1', 'status': 'TEST_ONLY'})
    journal.append({'event_id': 'e2', 'status': 'TEST_ONLY'})
    verified = journal.verify(require_chain=True)['integrity']
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    lines[1]['event_id'] = 'tampered'
    path.write_text('\n'.join(json.dumps(x, sort_keys=True) for x in lines) + '\n')
    ok, msg = expect_error(
        lambda: evidence.TamperEvidentJournal(str(path)), 'journal record hash mismatch')
    return verified == 'VERIFIED' and ok, {'verified': verified, 'detail': msg}


def t_sla_external_valid():
    out = closure.validate_sla_measurements(
        [sla_measurement(i) for i in range(20)], require_mission_acceptance=True)
    return out['status'] == 'VALID' and out['summary']['sample_count'] == 20, {
        'status': out['status'], 'errors': out['errors']}


def t_sla_offline_rejected():
    out = closure.validate_sla_measurements(
        [sla_measurement(i, external=False) for i in range(20)],
        require_mission_acceptance=True)
    return ('measurement_class_not_external_receipt_verified' in out['errors']
            and out['status'] == 'INVALID'), {'errors': out['errors']}


def t_archive_verifier_args():
    root = archive()
    out = closure.validate_archive_and_verifier(root, env=verifier_env())
    command = out['verifier_command'] or []
    ok = (out['status'] == 'VALID'
          and '--anchor-key-file' in command and '--trust-root-id' in command
          and out['verifier_executed'] is False)
    (root / 'SHA256SUMS').unlink()
    bad = closure.validate_archive_and_verifier(root, env=verifier_env())
    return ok and bad['status'] == 'INVALID', {
        'archive': out['status'], 'tampered': bad['status']}


def t_operator_checklist_secret_free():
    checklist = closure.operator_input_checklist()
    text = json.dumps(checklist)
    return (len(checklist) >= 10
            and all(x['status'] == 'MISSING' for x in checklist)
            and 'BEGIN PRIVATE KEY' not in text and 'AIza' not in text), {
                'fields': len(checklist)}


TESTS = [
    ('missing_config_audit', t_missing_config_audit),
    ('placeholder_config_rejected', t_placeholder_config_rejected),
    ('four_uav_correlation_valid', t_four_uav_correlation_valid),
    ('loopback_not_external', t_loopback_not_external),
    ('missing_sysid', t_missing_sysid),
    ('clock_valid', t_clock_valid),
    ('clock_raw_hash_missing', t_clock_raw_hash_missing),
    ('loopback_receiver_blocked', t_loopback_receiver_blocked),
    ('journal_chain', t_journal_chain),
    ('sla_external_valid', t_sla_external_valid),
    ('sla_offline_rejected', t_sla_offline_rejected),
    ('archive_verifier_args', t_archive_verifier_args),
    ('operator_checklist_secret_free', t_operator_checklist_secret_free),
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
