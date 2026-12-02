#!/usr/bin/env python3
"""Offline tamper-evident delivery evidence, anchor and promotion tests."""
import copy
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from delivery_evidence import (CONTAINER_TESTED, EXTERNAL_ENDPOINT_CONNECTED,
                               EXTERNAL_ENDPOINT_PENDING, EXTERNAL_RECEIPT_VERIFIED,
                               INDEPENDENTLY_VERIFIED, LOCALHOST_TESTED,
                               EvidenceStateError, EvidenceTamperError,
                               TamperEvidentJournal, build_delivery_evidence,
                               create_anchor_attestation, promote_independently_verified,
                               transition_evidence_state, verify_anchor_attestation,
                               verify_external_receipt, verify_journal_records)
from transfer_protocol import payload_digest, sha256_bytes

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r2_evidence')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_delivery_evidence_offline_20261126_production_pipeline_source_closure.json')
results = []
TEST_ONLY_ANCHOR_KEY = b'TEST ONLY - NOT A PRODUCTION TRUST ROOT - 32+ bytes'
TRUST_ROOT = 'TEST_ONLY_TRUST_ROOT'


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def t_state_transitions():
    assert transition_evidence_state(EXTERNAL_ENDPOINT_CONNECTED,
                                     EXTERNAL_RECEIPT_VERIFIED) == EXTERNAL_RECEIPT_VERIFIED
    for current, target in ((LOCALHOST_TESTED, EXTERNAL_RECEIPT_VERIFIED),
                            (CONTAINER_TESTED, INDEPENDENTLY_VERIFIED),
                            (EXTERNAL_ENDPOINT_CONNECTED, INDEPENDENTLY_VERIFIED)):
        try:
            transition_evidence_state(current, target)
        except EvidenceStateError:
            continue
        raise AssertionError('illegal transition accepted')
    return {'illegal_transitions_rejected': 3}


def t_journal_chain_and_copy():
    path = ROOT / 'chain.jsonl'
    path.unlink(missing_ok=True)
    journal = TamperEvidentJournal(str(path))
    journal.append({'type': 'A', 'value': 1})
    journal.append({'type': 'B', 'value': 2})
    copied = ROOT / 'copied_chain.jsonl'
    shutil.copyfile(path, copied)
    verified = TamperEvidentJournal(str(copied)).verify(require_chain=True)
    assert verified['integrity'] == 'VERIFIED' and verified['record_count'] == 2
    assert verified['anchor_hash']
    return verified


def t_journal_numeric_object_keys_reload():
    path = ROOT / 'numeric_keys.jsonl'
    path.unlink(missing_ok=True)
    journal = TamperEvidentJournal(str(path))
    journal.append({'type': 'GCS_RECEIPT', 'chunk_count': 29,
                    'chunk_hashes': {i: hashlib.sha256(str(i).encode()).hexdigest()
                                     for i in range(29)}})
    journal.append({'type': 'ACK_SENT', 'attempt_nonce': 'nonce'})
    reloaded = TamperEvidentJournal(str(path))
    verified = reloaded.verify(require_chain=True)
    assert verified['integrity'] == 'VERIFIED' and verified['record_count'] == 2
    assert set(reloaded.records[0]['chunk_hashes']) == {str(i) for i in range(29)}
    return {'numeric_keys_normalized': True, 'reload_verified': True,
            'chunk_count': 29}


def t_journal_tampering_detected():
    path = ROOT / 'tampered.jsonl'
    path.unlink(missing_ok=True)
    journal = TamperEvidentJournal(str(path))
    journal.append({'type': 'A', 'value': 1})
    lines = path.read_text().splitlines()
    record = json.loads(lines[0])
    record['value'] = 2
    path.write_text(json.dumps(record) + '\n')
    try:
        TamperEvidentJournal(str(path))
    except EvidenceTamperError:
        return {'tamper_detected': True}
    raise AssertionError('tampered journal accepted')


def t_legacy_requires_chain():
    path = ROOT / 'legacy.jsonl'
    path.write_text(json.dumps({'type': 'LEGACY'}) + '\n')
    journal = TamperEvidentJournal(str(path))
    assert journal.integrity == 'LEGACY_UNCHAINED'
    try:
        journal.verify(require_chain=True)
    except EvidenceTamperError:
        return {'legacy_rejected_for_external': True}
    raise AssertionError('legacy journal accepted as verified chain')


def fixture():
    image = b'abcdefgh'
    packet_id = 'pkt-external'
    observation_id = 'obs-external'
    nonce = 'nonce-external'
    metadata = {
        'observation_id': observation_id, 'event_id': observation_id,
        'uav_id': 1, 'roi_id': 'roi_8', 'aruco_id': 8,
        'gps': {'lat': 1.0, 'lon': 2.0, 'alt': 3.0},
        'wall_time': 100.0, 'detection_completed_wall_time': 100.0,
        'detection_monotonic': 10.0, 'clock_domain': 'WALL_TIME',
        'packet_id': packet_id, 'transfer_id': packet_id,
        'source_node': 'uav1', 'image_bytes': len(image),
        'image_format': 'application/octet-stream', 'image_width': 1,
        'image_height': len(image), 'image_sha256': sha256_bytes(image),
        'raw_observation_sha256': sha256_bytes(image),
        'clock_evidence_id': 'c' * 64,
    }
    trust = {'mode': 'VPN', 'policy_id': 'TEST_POLICY', 'approved_by': 'TEST',
             'evidence_ref': 'fixture://trust', 'verified_at': 90.0,
             'expires_at': 200.0, 'max_age_s': 300.0,
             'ca_sha256': None, 'server_cert_sha256': None}
    receipt_core = {
        'type': 'GCS_RECEIPT', 'label': EXTERNAL_ENDPOINT_PENDING,
        'packet_id': packet_id, 'transfer_id': packet_id,
        'event_id': observation_id, 'observation_id': observation_id,
        'receiver_id': 'GCS_A', 'destination_id': 'ORG_GCS',
        'receiver_evidence_class': EXTERNAL_ENDPOINT_PENDING,
        'evidence_state': EXTERNAL_ENDPOINT_CONNECTED,
        'attempt_nonce': nonce,
        'observation_provenance_sha256': 'a' * 64,
        'transfer_fingerprint': 'b' * 64,
        'chunk_manifest_sha256': 'd' * 64,
        'chunk_hashes': {str(index): sha256_bytes(image[offset:offset + 2])
                         for index, offset in enumerate(range(0, 8, 2))},
        'metadata': metadata, 'created_time': 99.0, 'expires_time': 200.0,
        'clock_source': 'WALL_TIME', 'uav_id': 1, 'roi_id': 'roi_8', 'aruco_id': 8,
        'gps': metadata['gps'], 'sim_time_s': 10.0,
        'detection_wall_time': 100.0, 'reassembled_wall_time': 105.0,
        'validated_wall_time': 106.0, 'persisted_wall_time': 108.0,
        'receiver_wall_time': 108.0,
        'payload_sha256_claimed': payload_digest(metadata),
        'payload_sha256_computed': payload_digest(metadata), 'payload_valid': True,
        'image_sha256_claimed': sha256_bytes(image),
        'image_sha256_computed': sha256_bytes(image), 'image_valid': True,
        'image_path': str(ROOT / 'external.raw'), 'image_bytes': len(image),
        'chunk_count': 4, 'source_addr': ['192.0.2.10', 50000],
        'state': 'RECEIVED_BY_GCS', 'trust_policy': trust,
        'clock_evidence_id': 'c' * 64, 'clock_evidence_ref': 'fixture://clock',
        'clock_domain': 'WALL_TIME',
    }
    (ROOT / 'external.raw').write_bytes(image)
    journal_path = ROOT / 'external_receiver.jsonl'
    journal_path.unlink(missing_ok=True)
    journal = TamperEvidentJournal(str(journal_path))
    receipt = journal.append(receipt_core)
    ack = {
        'ack_id': packet_id, 'transfer_id': packet_id, 'attempt_nonce': nonce,
        'receiver_id': 'GCS_A', 'destination_id': 'ORG_GCS',
        'receiver_evidence_class': EXTERNAL_ENDPOINT_PENDING,
        'event_id': observation_id, 'observation_id': observation_id,
        'payload_sha256': payload_digest(metadata), 'image_sha256': sha256_bytes(image),
        'image_valid': True, 'state': 'RECEIVED_BY_GCS',
        'reassembled_wall_time': 105.0, 'validated_wall_time': 106.0,
        'gcs_received_wall_time': 108.0, 'persisted_wall_time': 108.0,
        'ack_sent_wall_time': 109.0, 'receipt_evidence_hash': receipt['evidence_record_hash'],
        'receipt_nonce': nonce, 'observation_provenance_sha256': 'a' * 64,
        'transfer_fingerprint': 'b' * 64, 'chunk_manifest_sha256': 'd' * 64,
        'chunk_count': 4, 'clock_evidence_id': 'c' * 64,
    }
    journal.append({'type': 'ACK_SENT', 'packet_id': packet_id, 'ack': ack,
                    'receipt_evidence_hash': receipt['evidence_record_hash']})
    sender = {
        'status': 'ACK_CORRELATED', 'endpoint_class': 'EXTERNAL_GCS',
        'evidence_state': EXTERNAL_ENDPOINT_CONNECTED,
        'external_delivery_verified': False, 'independently_verified': False,
        'receipt_verification': 'ACK_EMBEDDED_NOT_INDEPENDENT',
        'observation_id': observation_id, 'event_id': observation_id,
        'observation_provenance_sha256': 'a' * 64,
        'packet_id': packet_id, 'transfer_id': packet_id,
        'receiver_id': 'GCS_A', 'destination_id': 'ORG_GCS',
        'payload_sha256': payload_digest(metadata), 'image_sha256': sha256_bytes(image),
        'chunks': 4, 'attempt_nonce': nonce, 'ack': ack,
        'sender_correlated_wall_time': 110.0, 'ack_sent_wall_time': 109.0,
        'trust_policy': trust,
        'clock_evidence': {'method': 'NTP', 'clock_domain': 'WALL_TIME',
                           'source': 'TEST', 'measured_at': 100.0, 'offset_s': 0.0,
                           'uncertainty_s': 0.01, 'evidence_ref': 'fixture://clock',
                           'verifier': 'TEST', 'evidence_id': 'c' * 64},
    }
    anchors = {'receiver': journal.verify(require_chain=True)['anchor_hash']}
    attestation = create_anchor_attestation(anchors, TRUST_ROOT, 'TEST_ATTESTOR',
                                            110.0, key=TEST_ONLY_ANCHOR_KEY)
    return sender, receipt, journal.records, image, attestation


def verify_fixture(sender=None, receipt=None, records=None, image=None, attestation=None):
    sender, receipt, records, image, attestation = fixture()
    return verify_external_receipt(
        sender, receipt, receiver_journal_records=records, persisted_image=image,
        chunk_bytes=2, anchor_attestation=attestation, anchor_key=TEST_ONLY_ANCHOR_KEY,
        expected_trust_root_id=TRUST_ROOT, evaluation_time=110.0)


def t_external_connected_not_independent():
    sender, _, _, _, _ = fixture()
    evidence = build_delivery_evidence(sender)
    assert evidence['evidence_state'] == EXTERNAL_ENDPOINT_CONNECTED
    assert evidence['receipt_verification'] == 'ACK_EMBEDDED_NOT_INDEPENDENT'
    return {'state': evidence['evidence_state']}


def t_receiver_journal_promotes_receipt():
    sender, receipt, records, image, attestation = fixture()
    evidence = build_delivery_evidence(
        sender, receiver_record=receipt, receiver_journal_records=records,
        persisted_image=image, chunk_bytes=2, anchor_attestation=attestation,
        anchor_key=TEST_ONLY_ANCHOR_KEY, expected_trust_root_id=TRUST_ROOT,
        evaluation_time=110.0)
    assert evidence['evidence_state'] == EXTERNAL_RECEIPT_VERIFIED
    assert evidence['anchor_verification']['anchor_trust'] == 'VERIFIED'
    return {'state': evidence['evidence_state']}


def t_wrong_destination_or_integrity_rejected():
    sender, receipt, records, image, attestation = fixture()
    for mutate in (
        lambda s: dict(s, destination_id='OTHER'),
        lambda s: dict(s, observation_id='other'),
        lambda s: dict(s, attempt_nonce='stale'),
    ):
        try:
            verify_external_receipt(
                mutate(sender), receipt, receiver_journal_records=records,
                persisted_image=image, chunk_bytes=2, anchor_attestation=attestation,
                anchor_key=TEST_ONLY_ANCHOR_KEY, expected_trust_root_id=TRUST_ROOT,
                evaluation_time=110.0)
        except EvidenceStateError:
            continue
        raise AssertionError('mismatched external receipt accepted')
    return {'cases': 3}


def t_independent_verifier_promotion():
    sender, receipt, records, image, attestation = fixture()
    evidence = build_delivery_evidence(
        sender, receiver_record=receipt, receiver_journal_records=records,
        persisted_image=image, chunk_bytes=2, anchor_attestation=attestation,
        anchor_key=TEST_ONLY_ANCHOR_KEY, expected_trust_root_id=TRUST_ROOT,
        evaluation_time=110.0)
    unsigned = {'verifier_id': 'TEST', 'verified_at': 111.0, 'decision': 'VERIFIED',
                'evidence_sha256': evidence['evidence_payload_sha256']}
    try:
        promote_independently_verified(evidence, unsigned)
    except EvidenceStateError:
        pass
    else:
        raise AssertionError('unsigned independent promotion accepted')
    signed = dict(unsigned, trust_root_id=TRUST_ROOT,
                  authorization_ref='fixture://authorization',
                  anchor_attestation_sha256=hashlib.sha256(
                      json.dumps(attestation, sort_keys=True).encode()).hexdigest(),
                  signature='TEST_ONLY_SIGNATURE')
    promoted = promote_independently_verified(
        evidence, signed, authorization_verifier=lambda payload, signature, record:
        signature == 'TEST_ONLY_SIGNATURE')
    assert promoted['evidence_state'] == INDEPENDENTLY_VERIFIED
    return {'unsigned_rejected': True, 'test_only_authorized_promotion': True}


def t_localhost_cannot_promote_external():
    sender, _, _, _, _ = fixture()
    sender = dict(sender, endpoint_class='LOCALHOST_GCS',
                  evidence_state=LOCALHOST_TESTED)
    evidence = build_delivery_evidence(sender)
    assert evidence['evidence_state'] == LOCALHOST_TESTED
    try:
        promote_independently_verified(evidence, {'verifier_id': 'X'})
    except EvidenceStateError:
        return {'localhost_not_promoted': True}
    raise AssertionError('localhost evidence promoted to independent external')


def t_full_ack_nonce_required():
    sender, receipt, records, image, attestation = fixture()
    sender = copy.deepcopy(sender)
    sender['ack']['attempt_nonce'] = 'wrong'
    try:
        verify_external_receipt(
            sender, receipt, receiver_journal_records=records,
            persisted_image=image, chunk_bytes=2, anchor_attestation=attestation,
            anchor_key=TEST_ONLY_ANCHOR_KEY, expected_trust_root_id=TRUST_ROOT,
            evaluation_time=110.0)
    except EvidenceStateError:
        return {'missing_or_wrong_ack_rejected': True}
    raise AssertionError('ACK nonce mismatch accepted')


def t_missing_observation_id_rejected():
    sender, _, _, _, _ = fixture()
    del sender['observation_id']
    try:
        build_delivery_evidence(sender)
    except EvidenceStateError:
        return {'missing_observation_rejected': True}
    raise AssertionError('missing observation ID accepted')


def t_invalid_anchor_rejected():
    sender, receipt, records, image, attestation = fixture()
    for mutate in (
        lambda a: dict(a, signature='0' * 64),
        lambda a: dict(a, trust_root_id='OTHER'),
        lambda a: dict(a, anchors={'receiver': '0' * 64}),
    ):
        try:
            verify_external_receipt(
                sender, receipt, receiver_journal_records=records,
                persisted_image=image, chunk_bytes=2, anchor_attestation=mutate(attestation),
                anchor_key=TEST_ONLY_ANCHOR_KEY, expected_trust_root_id=TRUST_ROOT,
                evaluation_time=110.0)
        except EvidenceStateError:
            continue
        raise AssertionError('invalid anchor accepted')
    return {'invalid_anchors_rejected': 3}


def t_unanchored_chain_is_only_consistent():
    records = [{'type': 'A'}, {'type': 'B'}]
    journal_path = ROOT / 'anchor_consistency.jsonl'
    journal_path.unlink(missing_ok=True)
    journal = TamperEvidentJournal(str(journal_path))
    records = [journal.append(record) for record in records]
    result = verify_journal_records(records)
    assert result['integrity'] == 'CHAIN_CONSISTENT'
    assert result['anchor_trust'] == 'UNVERIFIED'
    return result


def t_anchor_attestation_freshness_rejected():
    sender, receipt, records, image, attestation = fixture()
    anchors = attestation['anchors']
    rejected = 0
    for issued_at in (110.0 - 400.0, 110.0 + 5.0):
        stale_or_future = create_anchor_attestation(
            anchors, TRUST_ROOT, 'TEST_ATTESTOR', issued_at,
            key=TEST_ONLY_ANCHOR_KEY)
        try:
            verify_external_receipt(
                sender, receipt, receiver_journal_records=records,
                persisted_image=image, chunk_bytes=2,
                anchor_attestation=stale_or_future,
                anchor_key=TEST_ONLY_ANCHOR_KEY,
                expected_trust_root_id=TRUST_ROOT, evaluation_time=110.0)
        except EvidenceStateError:
            rejected += 1
    assert rejected == 2, 'stale or future anchor attestation accepted'
    return {'stale_and_future_anchors_rejected': rejected}


for name, fn in [
    ('state_transitions', t_state_transitions),
    ('journal_chain_and_copy', t_journal_chain_and_copy),
    ('journal_numeric_object_keys_reload', t_journal_numeric_object_keys_reload),
    ('journal_tampering_detected', t_journal_tampering_detected),
    ('legacy_requires_chain', t_legacy_requires_chain),
    ('external_connected_not_independent', t_external_connected_not_independent),
    ('receiver_journal_promotes_receipt', t_receiver_journal_promotes_receipt),
    ('wrong_destination_or_integrity_rejected', t_wrong_destination_or_integrity_rejected),
    ('independent_verifier_promotion', t_independent_verifier_promotion),
    ('localhost_cannot_promote_external', t_localhost_cannot_promote_external),
    ('full_ack_nonce_required', t_full_ack_nonce_required),
    ('missing_observation_id_rejected', t_missing_observation_id_rejected),
    ('invalid_anchor_rejected', t_invalid_anchor_rejected),
    ('anchor_attestation_freshness_rejected', t_anchor_attestation_freshness_rejected),
    ('unanchored_chain_is_only_consistent', t_unanchored_chain_is_only_consistent),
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
