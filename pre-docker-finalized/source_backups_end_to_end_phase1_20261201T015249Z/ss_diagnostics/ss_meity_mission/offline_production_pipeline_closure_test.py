#!/usr/bin/env python3
"""TEST ONLY production-pipeline closure and adversarial evidence tests.

All sockets are in-memory fixtures. No external network, Docker, simulation,
MAVLink, UAV or physical runtime is used. Evidence is never promoted to
INDEPENDENTLY_VERIFIED.
"""
import copy
import hashlib
import json
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cv2
import numpy as np
import pipeline
import gcs_transport as gt
import relay_node as relay
import external_gcs_receiver as rx
from clock_sync import ClockSyncEvidence
from delivery_evidence import create_anchor_attestation
from delivery_metrics import latency_measurement
from gcs_config import GcsConfig, TrustPolicy
from transfer_protocol import (StrictTransferTracker, TransferReassembler,
                               encode_transfer, payload_digest, sha256_bytes)

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_production_pipeline_closure')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_production_pipeline_closure_offline_20261126.json')
VERIFIER = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission/deployment/verify_external_evidence_bundle.py')
TEST_ONLY_KEY = b'TEST ONLY - NOT A PRODUCTION ANCHOR KEY - at least 32 bytes'
TRUST_ROOT = 'TEST_ONLY_ROOT'
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def framed(obj):
    body = json.dumps(obj, sort_keys=True).encode()
    return struct.pack('>I', len(body)) + body


class FakeSock:
    def __init__(self, data=b''):
        self.data = bytearray(data)
        self.sent = []
        self.timeout = None
    def recv(self, n):
        if not self.data:
            return b''
        out = bytes(self.data[:n])
        del self.data[:n]
        return out
    def sendall(self, data):
        self.sent.append(bytes(data))
    def gettimeout(self):
        return self.timeout
    def settimeout(self, value):
        self.timeout = value
    def close(self):
        pass


class ReceiverSock:
    def __init__(self):
        self.sent = []
    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))


class FakeConnection:
    def __init__(self, receiver):
        self.receiver = receiver
        self.buffer = bytearray()
        self.ack = b''
        self.closed = False
        self.frames = []
        self.end = None
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.closed = True
        return False
    def settimeout(self, value):
        pass
    def sendall(self, data):
        self.buffer.extend(data)
        while len(self.buffer) >= 4:
            size = struct.unpack('>I', self.buffer[:4])[0]
            if len(self.buffer) < 4 + size:
                return
            body = bytes(self.buffer[4:4 + size])
            del self.buffer[:4 + size]
            packet = json.loads(body.decode())
            self.frames.append(packet)
            if packet.get('schema') == 'SS_IMAGE_TRANSFER_END_V2':
                self.end = packet
                self.receiver._handle_udp_end(packet, ('192.0.2.10', 50000))
                body = self.receiver.sock.sent[-1][0]
                self.ack = struct.pack('>I', len(body)) + body
            else:
                self.receiver._handle_tcp_chunk(packet, ('192.0.2.10', 50000))
    def recv(self, n):
        if not self.ack:
            return b''
        out = self.ack[:n]
        self.ack = self.ack[n:]
        return out
    def close(self):
        self.closed = True


def make_observation(root):
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    marker = cv2.aruco.generateImageMarker(dictionary, 8, 220)
    image = np.full((480, 640, 3), 30, dtype=np.uint8)
    image[130:350, 210:430] = cv2.cvtColor(marker, cv2.COLOR_GRAY2BGR)
    raw = image.tobytes()
    gt_data = {'activation': {'8': 0.0}, 'aruco_to_roi': {'8': 'roi_8'}}
    gps = {'lat': 1.0, 'lon': 2.0, 'alt': 3.0}
    events = pipeline.process_camera_frame(raw, 'bgr8', '/test/camera', 0, 1,
                                           10.0, 'TEST_ONLY_SESSION', gt_data,
                                           root / 'frames', gps=gps,
                                           width=640, height=480, step=1920,
                                           allow_ground_truth=True)
    assert len(events) == 1, events
    event = events[0]
    assert event['classification'] if 'classification' in event else True
    return event, raw


def build_bundle(root):
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    now = time.time()
    event, image = make_observation(root)
    trust = TrustPolicy(mode='VPN', policy_id='TEST_ONLY_POLICY',
                        approved_by='TEST_ONLY', evidence_ref='fixture://trust',
                        verified_at=now, expires_at=now + 300, max_age_s=300)
    clock = ClockSyncEvidence(method='NTP', clock_domain='WALL_TIME',
                              source='TEST_ONLY_NTP', measured_at=now,
                              offset_s=0.05, uncertainty_s=0.01,
                              evidence_ref='fixture://clock', verifier='TEST_ONLY',
                              uav_resolution_s=0.001, gcs_resolution_s=0.001)
    sender_journal = root / 'sender_journal.jsonl'
    receiver_dir = root / 'receiver'
    receiver_dir.mkdir()
    receiver = rx.GcsReceiver('192.0.2.10', 49281,
                              str(receiver_dir / 'journal.jsonl'),
                              image_dir=str(receiver_dir / 'images'),
                              label='EXTERNAL_ENDPOINT_PENDING',
                              receiver_id='GCS_A', destination_id='ORG_GCS',
                              trust_policy=trust, require_evidence_chain=True)
    receiver.sock = ReceiverSock()
    config = GcsConfig('192.0.2.10', 49281, destination_id='ORG_GCS',
                       receiver_id='GCS_A', trust_policy=trust,
                       clock_evidence=clock, evidence_journal=str(sender_journal),
                       evidence_class='EXTERNAL_ENDPOINT_PENDING',
                       timeout_s=30.0, retries=1,
                       receiver_evidence_journal=str(receiver_dir / 'journal.jsonl'),
                       receiver_image_dir=str(receiver_dir / 'images'),
                       anchor_trust_root_id=TRUST_ROOT,
                       anchor_attestation_path=str(root / 'trusted_anchor_attestation.json'))
    original_open = gt._open_udp_socket
    original_connect = gt.socket.create_connection
    connection = FakeConnection(receiver)
    gt._open_udp_socket = lambda *args, **kwargs: FakeSock()
    gt.socket.create_connection = lambda *args, **kwargs: connection
    sender = gt.ExternalGcsSender.from_config(config)
    try:
        result = sender.send(event, image)
    finally:
        sender.close()
        gt._open_udp_socket = original_open
        gt.socket.create_connection = original_connect
    assert result['status'] == 'ACK_CORRELATED', result
    assert result['observation_id'] == event['observation_id']
    assert result['external_delivery_verified'] is False
    receiver._write({'type': 'RECEIVER_STOPPED', 'had_errors': False,
                     'reason': 'TEST_ONLY_FIXTURE'})

    packets = [packet for packet in connection.frames
               if packet.get('schema') == 'SS_IMAGE_TRANSFER_CHUNK_V2']
    end = connection.end
    assert end is not None and len(packets) == result['chunks']
    ack = result['ack']
    for name, node_id, next_node, positions in (
        ('relay2', 'relay2', 'relay1', {'uav1': (0, 0), 'relay2': (90, 0),
                                       'relay1': (180, 0), 'GCS': (270, 0)}),
        ('relay1', 'relay1', 'GCS', {'uav1': (0, 0), 'relay2': (90, 0),
                                    'relay1': (180, 0), 'GCS': (270, 0)}),
    ):
        journal = root / name / 'journal.jsonl'
        journal.parent.mkdir()
        node = relay.RelayNode(node_id, '127.0.0.1', 0, '127.0.0.1', 1,
                               next_node, positions, str(journal),
                               label='EXTERNAL_ENDPOINT_VERIFICATION',
                               ack_max_age_s=300.0,
                               expected_receiver_id='GCS_A',
                               expected_destination_id='ORG_GCS')
        downstream_packets = packets + [end]
        if name == 'relay1':
            downstream_packets = copy.deepcopy(downstream_packets)
            for packet in downstream_packets:
                packet['source_node'] = 'relay2'
        downstream = FakeSock(b''.join(framed(packet) for packet in downstream_packets))
        upstream = FakeSock(framed(ack))
        node._forward_connection(downstream, upstream, ('192.0.2.10', 50000))
        node._write({'type': 'RELAY_STOPPED', 'had_errors': False,
                     'reason': 'TEST_ONLY_FIXTURE'})

    observation = {
        'classification': 'TEST_ONLY', 'observation_id': event['observation_id'],
        'event_id': event['event_id'], 'source_node': 'uav1',
        'expected_receiver_id': 'GCS_A', 'expected_destination_id': 'ORG_GCS',
        'detector_provenance_ref': 'fixture://detector',
        'clock_domain': 'WALL_TIME',
        'detection_completed_wall_time': event['detector_completed_wall_time'],
        'detection_monotonic': event['detector_completed_monotonic'],
        'raw_image_sha256': event['raw_observation_sha256'],
    }
    (root / 'authoritative_observation.json').write_text(json.dumps(observation, indent=2))
    (root / 'sender_result.json').write_text(json.dumps(result, indent=2))
    clock_data = clock.to_dict()
    clock_data['clock_step_events'] = []
    (root / 'clock_evidence.json').write_text(json.dumps(clock_data, indent=2))
    (root / 'clock_raw_evidence.jsonl').write_text(json.dumps({'sample': 'TEST_ONLY'}) + '\n')
    (root / 'trust_policy.json').write_text(json.dumps(trust.to_dict(), indent=2))
    config_snapshot = {
        'host': config.host, 'port': config.port, 'transport': 'tcp',
        'timeout_s': config.timeout_s, 'retries': config.retries,
        'backoff_s': config.backoff_s, 'chunk_bytes': config.chunk_bytes,
        'chunk_pacing_s': config.chunk_pacing_s, 'ack_max_age_s': config.ack_max_age_s,
        'packet_ttl_s': config.packet_ttl_s, 'destination_id': config.destination_id,
        'receiver_id': config.receiver_id, 'evidence_class': config.evidence_class,
        'allow_unsynchronized_external': False,
        'evidence_journal': str(sender_journal), 'source_sha256': 'TEST_ONLY',
    }
    (root / 'config_snapshot.json').write_text(json.dumps(config_snapshot, indent=2))
    (root / 'network_attestation.json').write_text(json.dumps({
        'endpoint_class': 'EXTERNAL_GCS', 'independent_receiver': True,
        'receiver_host': 'TEST_ONLY_INDEPENDENT_HOST',
        'trust_boundary_ref': 'fixture://trust-boundary',
        'firewall_log_ref': 'fixture://firewall', 'attestor_id': 'TEST_ONLY',
    }, indent=2))
    anchors = {}
    for role, path in (('sender', sender_journal),
                       ('receiver', receiver_dir / 'journal.jsonl'),
                       ('relay1', root / 'relay1/journal.jsonl'),
                       ('relay2', root / 'relay2/journal.jsonl')):
        records = [json.loads(line) for line in path.read_text().splitlines()]
        anchors[role] = records[-1]['evidence_record_hash']
    attestation = create_anchor_attestation(anchors, TRUST_ROOT, 'TEST_ONLY_ATTESTOR',
                                            time.time(), key=TEST_ONLY_KEY)
    (root / 'trusted_anchor_attestation.json').write_text(json.dumps(attestation, indent=2))
    (root / 'anchor_key.bin').write_bytes(TEST_ONLY_KEY)
    return root


BASE = build_bundle(ROOT / 'base_bundle')


def clone(name):
    path = ROOT / name
    if path.exists():
        shutil.rmtree(path)
    shutil.copytree(BASE, path)
    return path


def run_verifier(path):
    proc = subprocess.run([
        sys.executable, str(VERIFIER), '--bundle', str(path),
        '--evaluation-time', str(time.time()),
        '--anchor-key-file', str(path / 'anchor_key.bin'),
        '--trust-root-id', TRUST_ROOT, '--output', str(path / 'verification_output.json')
    ], capture_output=True, text=True, timeout=30)
    output = json.loads(proc.stdout)
    return proc.returncode, output


def expect_fail(name, mutate):
    path = clone(name)
    mutate(path)
    code, output = run_verifier(path)
    assert code == 1 and output['status'] == 'FAIL', (code, output)
    return {'rejected': True, 'error': output.get('error')}


def t_valid_bundle_end_to_end():
    code, output = run_verifier(BASE)
    assert code == 0 and output['status'] == 'PASS', output
    assert output['evidence_state'] == 'EXTERNAL_RECEIPT_VERIFIED'
    assert output['independently_verified'] is False
    assert output['chunk_hashes_verified'] > 0
    assert output['relay1']['per_hop_payload_hash_independently_verified'] is True
    assert output['sla']['within_10s'] is True
    return {'status': 'PASS', 'classification': 'TEST_ONLY',
            'independently_verified': False}


def t_detector_timestamp_provenance():
    event, _ = make_observation(ROOT / 'timestamp_fixture')
    assert event['observation_id'] == event['event_id']
    assert event['callback_wall_time'] <= event['detector_started_wall_time']
    assert event['detector_started_wall_time'] <= event['detector_completed_wall_time']
    assert event['capture_wall_time'] == event['detector_completed_wall_time']
    assert event['capture_monotonic'] == event['detector_completed_monotonic']
    assert event['detector_completed_sim_time'] is None
    return {'authoritative_completion_recorded': True}


def t_missing_observation_id():
    return expect_fail('missing_observation', lambda p: (
        lambda d: (d.pop('observation_id'), p.joinpath('authoritative_observation.json').write_text(json.dumps(d))))(
            json.loads(p.joinpath('authoritative_observation.json').read_text())))


def t_wrong_observation_id():
    def mutate(path):
        file = path / 'authoritative_observation.json'
        data = json.loads(file.read_text())
        data['observation_id'] = 'WRONG'
        file.write_text(json.dumps(data))
    return expect_fail('wrong_observation', mutate)


def t_forged_ack():
    def mutate(path):
        file = path / 'sender_result.json'
        data = json.loads(file.read_text())
        data['ack']['attempt_nonce'] = 'FORGED'
        file.write_text(json.dumps(data))
    return expect_fail('forged_ack', mutate)


def t_stale_ack():
    def mutate(path):
        file = path / 'sender_result.json'
        data = json.loads(file.read_text())
        data['ack']['ack_sent_wall_time'] -= 1000
        file.write_text(json.dumps(data))
    return expect_fail('stale_ack', mutate)


def t_journal_tampering():
    def mutate(path):
        file = path / 'receiver/journal.jsonl'
        lines = file.read_text().splitlines()
        record = json.loads(lines[0])
        record['receiver_id'] = 'TAMPERED'
        lines[0] = json.dumps(record)
        file.write_text('\n'.join(lines) + '\n')
    return expect_fail('journal_tamper', mutate)


def t_invalid_anchor():
    def mutate(path):
        file = path / 'trusted_anchor_attestation.json'
        data = json.loads(file.read_text())
        data['signature'] = '0' * 64
        file.write_text(json.dumps(data))
    return expect_fail('invalid_anchor', mutate)


def t_chunk_substitution():
    def mutate(path):
        file = path / 'relay1/journal.jsonl'
        lines = file.read_text().splitlines()
        for index, line in enumerate(lines):
            record = json.loads(line)
            if record.get('type') == 'RELAY_FORWARDED_CHUNK':
                record['chunk_sha256'] = '0' * 64
                lines[index] = json.dumps(record)
                break
        file.write_text('\n'.join(lines) + '\n')
    return expect_fail('chunk_substitution', mutate)


def t_nonce_mismatch():
    def mutate(path):
        file = path / 'relay2/journal.jsonl'
        lines = file.read_text().splitlines()
        for index, line in enumerate(lines):
            record = json.loads(line)
            if record.get('type') == 'RELAY_FORWARDED_CHUNK':
                record['attempt_nonce'] = 'WRONG_NONCE'
                lines[index] = json.dumps(record)
                break
        file.write_text('\n'.join(lines) + '\n')
    return expect_fail('nonce_mismatch', mutate)


def t_incorrect_detection_timestamp():
    def mutate(path):
        file = path / 'authoritative_observation.json'
        data = json.loads(file.read_text())
        data['detection_completed_wall_time'] = time.time() + 1000
        file.write_text(json.dumps(data))
    return expect_fail('bad_detection_time', mutate)


def t_altered_image():
    def mutate(path):
        images = list((path / 'receiver/images').glob('*'))
        assert len(images) == 1
        target = images[0]
        data = bytearray(target.read_bytes())
        data[0] = data[0] ^ 0xFF
        target.write_bytes(bytes(data))
    return expect_fail('altered_image', mutate)


def t_wrong_receiver_identity():
    def mutate(path):
        file = path / 'authoritative_observation.json'
        data = json.loads(file.read_text())
        data['expected_receiver_id'] = 'WRONG_RECEIVER'
        file.write_text(json.dumps(data))
    return expect_fail('wrong_receiver_identity', mutate)


def t_missing_anchor_attestation():
    def mutate(path):
        (path / 'trusted_anchor_attestation.json').unlink()
    return expect_fail('missing_anchor', mutate)


def t_clock_offset_violation():
    def mutate(path):
        file = path / 'clock_evidence.json'
        data = json.loads(file.read_text())
        data['offset_s'] = 1000.0
        file.write_text(json.dumps(data))
    return expect_fail('bad_clock_offset', mutate)


def t_clock_uncertainty_violation():
    def mutate(path):
        file = path / 'clock_evidence.json'
        data = json.loads(file.read_text())
        data['uncertainty_s'] = 1.0
        file.write_text(json.dumps(data))
    return expect_fail('bad_clock_uncertainty', mutate)


def t_false_external_receipt_claim():
    def mutate(path):
        file = path / 'sender_result.json'
        data = json.loads(file.read_text())
        data['external_delivery_verified'] = True
        file.write_text(json.dumps(data))
    return expect_fail('false_external_claim', mutate)


def strict_frames():
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'source_node': 'uav1',
                'detection_completed_wall_time': 100.0, 'detection_monotonic': 10.0,
                'clock_domain': 'WALL_TIME'}
    frames = encode_transfer('pkt-strict', b'abcdef', metadata, chunk_bytes=2,
                             created_time=100.0, expires_time=200.0, strict=True)
    for frame in frames:
        frame['attempt_nonce'] = 'nonce-a'
    return frames


def t_duplicate_and_replayed_transfers():
    frames = strict_frames()
    reassembler = TransferReassembler(strict=True)
    for frame in frames:
        result = reassembler.add(frame, now=101.0)
    assert result['status'] == 'COMPLETE'
    assert reassembler.add(frames[0], now=101.0)['replay'] is True
    fresh = dict(frames[0], attempt_nonce='nonce-b')
    assert reassembler.add(fresh, now=101.0)['fresh_attempt'] is True
    assert reassembler.add(frames[0], now=101.0)['status'] == 'STALE_ATTEMPT'
    return {'duplicate_idempotent': True, 'fresh_retry_allowed': True,
            'retired_nonce_rejected': True}


def t_relay_reordered_chunk():
    frames = strict_frames()
    tracker = StrictTransferTracker()
    tracker.add(frames[0], now=101.0)
    result = tracker.add(frames[2], now=101.0)
    assert result['status'] == 'REORDERED'
    return {'reordered_rejected': True}


def t_relay_mixed_metadata():
    frames = strict_frames()
    tracker = StrictTransferTracker()
    tracker.add(frames[0], now=101.0)
    changed = copy.deepcopy(frames[1])
    changed['metadata']['uav_id'] = 2
    changed['payload_sha256'] = payload_digest(changed['metadata'])
    result = tracker.add(changed, now=101.0)
    assert result['status'] == 'CONFLICT'
    return {'mixed_metadata_rejected': True}


def t_independent_sla_requires_receiver_journal():
    value = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                clock_domain='WALL_TIME', endpoint_class='EXTERNAL_GCS',
                                clock_synchronized=True, receipt_valid=True)
    assert value['sla_evaluable'] is False
    assert 'INDEPENDENT_RECEIVER_JOURNAL_REQUIRED' in value['receipt_validation_errors']
    return {'ack_only_sla_rejected': True}


for name, fn in [
    ('valid_bundle_end_to_end', t_valid_bundle_end_to_end),
    ('detector_timestamp_provenance', t_detector_timestamp_provenance),
    ('missing_observation_id', t_missing_observation_id),
    ('wrong_observation_id', t_wrong_observation_id),
    ('altered_image', t_altered_image),
    ('wrong_receiver_identity', t_wrong_receiver_identity),
    ('missing_anchor_attestation', t_missing_anchor_attestation),
    ('forged_ack', t_forged_ack),
    ('stale_ack', t_stale_ack),
    ('journal_tampering', t_journal_tampering),
    ('invalid_anchor', t_invalid_anchor),
    ('chunk_substitution', t_chunk_substitution),
    ('nonce_mismatch', t_nonce_mismatch),
    ('incorrect_detection_timestamp', t_incorrect_detection_timestamp),
    ('clock_offset_violation', t_clock_offset_violation),
    ('clock_uncertainty_violation', t_clock_uncertainty_violation),
    ('false_external_receipt_claim', t_false_external_receipt_claim),
    ('duplicate_and_replayed_transfers', t_duplicate_and_replayed_transfers),
    ('relay_reordered_chunk', t_relay_reordered_chunk),
    ('relay_mixed_metadata', t_relay_mixed_metadata),
    ('independent_sla_requires_receiver_journal', t_independent_sla_requires_receiver_journal),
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
