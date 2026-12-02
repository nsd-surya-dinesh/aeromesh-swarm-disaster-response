#!/usr/bin/env python3
"""Adversarial offline GCS protocol tests. No external network claims."""
import copy
import hashlib
import json
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cv2
import numpy as np
import gcs_transport as gt
import external_gcs_receiver as rx
import pipeline
from transfer_protocol import payload_digest, sha256_bytes

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_gcs_security_offline_20261126_production_pipeline_source_closure')
OUT.mkdir(parents=True, exist_ok=True)
results = []


def check(name, fn):
    try:
        results.append((name, "PASS", fn()))
    except Exception as exc:
        import traceback
        results.append((name, "FAIL", traceback.format_exc()))


def t_ack_validation():
    sender = gt.ExternalGcsSender('127.0.0.1', 9)
    now = time.time()
    ack = {'ack_id': 'pkt', 'transfer_id': 'pkt', 'attempt_nonce': 'nonce',
           'event_id': 'obs', 'observation_id': 'obs', 'state': 'RECEIVED_BY_GCS',
           'payload_sha256': 'a' * 64, 'image_sha256': 'b' * 64,
           'image_valid': True, 'reassembled_wall_time': now - 0.2,
           'gcs_received_wall_time': now - 0.1,
           'validated_wall_time': now - 0.1,
           'ack_sent_wall_time': now}
    assert sender._valid_ack(ack, 'pkt', 'obs', 'a' * 64, 'b' * 64, 'nonce')[0]
    mutations = [
        ('ack_id', 'wrong'), ('transfer_id', 'wrong'), ('attempt_nonce', 'old'),
        ('event_id', 'wrong'), ('observation_id', 'wrong'), ('state', 'QUEUED'),
        ('payload_sha256', 'c' * 64), ('image_sha256', 'd' * 64),
        ('image_valid', False), ('gcs_received_wall_time', float('nan')),
        ('ack_sent_wall_time', now - 10), ('ack_sent_wall_time', now + 10),
    ]
    rejected = []
    for key, value in mutations:
        bad = copy.deepcopy(ack)
        bad[key] = value
        valid, reason = sender._valid_ack(bad, 'pkt', 'obs', 'a' * 64, 'b' * 64, 'nonce')
        assert not valid, (key, value)
        rejected.append(reason)
    sender.close()
    return {'rejected': len(rejected), 'reasons': sorted(set(rejected))}


def t_partial_tcp_reads_and_deadline():
    class OneByte:
        def __init__(self, data):
            self.data = data
            self.pos = 0
        def recv(self, n):
            if self.pos >= len(self.data):
                return b''
            out = self.data[self.pos:self.pos + 1]
            self.pos += 1
            return out
    payload = b'abcdef'
    assert gt.ExternalGcsSender._recv_exact(OneByte(payload), len(payload)) == payload
    assert gt.ExternalGcsSender._recv_exact(OneByte(b'ab'), 4) is None
    original = gt.time.monotonic
    values = iter([0.0, 2.0])
    gt.time.monotonic = lambda: next(values)
    try:
        try:
            gt.ExternalGcsSender._recv_exact(OneByte(b'a'), 2, deadline=1.0)
        except TimeoutError:
            pass
        else:
            raise AssertionError('absolute deadline not enforced')
    finally:
        gt.time.monotonic = original
    return {'partial_read': True, 'eof': True, 'deadline': True}


def t_sendall_framing():
    class RecordSock:
        def __init__(self):
            self.calls = []
        def sendall(self, data):
            self.calls.append(data)
    sock = RecordSock()
    gt.ExternalGcsSender._send_framed(sock, {'x': 1})
    assert len(sock.calls) == 1
    size = struct.unpack('>I', sock.calls[0][:4])[0]
    assert json.loads(sock.calls[0][4:]) == {'x': 1} and size == len(sock.calls[0]) - 4
    return {'sendall_calls': len(sock.calls), 'frame_bytes': len(sock.calls[0])}


def t_receiver_restart_persistence():
    journal = OUT / 'restart_journal.jsonl'
    images = OUT / 'restart_images'
    journal.unlink(missing_ok=True)
    image = b'persistent-image'
    pid = 'pkt-persist'
    image_path = images / (pid + '.raw')
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(image)
    payload = {'observation_id': 'obs', 'event_id': 'obs', 'uav_id': 1,
               'roi_id': 'roi_8', 'aruco_id': 8,
               'gps': {'lat': 1, 'lon': 2, 'alt': 3}, 'wall_time': time.time(),
               'packet_id': pid, 'transfer_id': pid, 'source_node': 'uav1',
               'image_bytes': len(image), 'image_format': 'application/octet-stream',
               'image_width': 1, 'image_height': len(image),
               'image_sha256': sha256_bytes(image)}
    receipt = {'type': 'GCS_RECEIPT', 'packet_id': pid, 'observation_id': 'obs',
               'metadata': payload,
               'payload_valid': True, 'image_valid': True,
               'payload_sha256_computed': payload_digest(payload),
               'image_sha256_computed': sha256_bytes(image),
               'image_bytes': len(image),
               'image_path': str(image_path), 'receiver_wall_time': time.time()}
    journal.write_text(json.dumps(receipt) + '\n')
    loaded = rx.GcsReceiver('127.0.0.1', 0, str(journal), transport='tcp',
                            image_dir=str(images))
    assert pid in loaded.completed
    image_path.write_bytes(b'corrupt')
    rejected = rx.GcsReceiver('127.0.0.1', 0, str(journal), transport='tcp',
                              image_dir=str(images))
    assert pid not in rejected.completed
    return {'valid_reload': True, 'corrupt_reload_rejected': True}


def t_multi_marker_observation_identity():
    image = np.full((480, 640, 3), 255, dtype=np.uint8)
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    m8 = cv2.cvtColor(cv2.aruco.generateImageMarker(dictionary, 8, 120), cv2.COLOR_GRAY2BGR)
    m9 = cv2.cvtColor(cv2.aruco.generateImageMarker(dictionary, 9, 120), cv2.COLOR_GRAY2BGR)
    image[180:300, 120:240] = m8
    image[180:300, 400:520] = m9
    gt_data = {'activation': {8: 0.0, 9: 0.0},
               'aruco_to_roi': {8: 'roi_8', 9: 'roi_9'}}
    gps = {'lat': 1, 'lon': 2, 'alt': 3, 'fix_type': 6,
           'telemetry_sim_time_s': 10.0}
    bgr = image
    events = pipeline.process_camera_frame(bgr.tobytes(), 'bgr8', '/fixture/camera', 0, 1,
                                           10.0, 'fixture-multi', gt_data,
                                           OUT / 'multi_frames', gps=gps,
                                           width=640, height=480, step=1920,
                                           allow_ground_truth=True)
    assert {e['aruco_id'] for e in events} == {8, 9}, events
    assert len({e['event_id'] for e in events}) == 2
    assert len({e['original_image']['path'] for e in events}) == 1
    return {'marker_ids': sorted(e['aruco_id'] for e in events),
            'event_ids': [e['event_id'] for e in events]}


def t_image_hash_binding():
    sender = gt.ExternalGcsSender('127.0.0.1', 9)
    try:
        try:
            sender.send({'event_id': 'obs', 'raw_observation_sha256': '0' * 64}, b'actual')
        except ValueError:
            return {'rejected': True}
        raise AssertionError('mismatched image accepted')
    finally:
        sender.close()


def t_required_image_metadata():
    image = b'abc'
    digest = sha256_bytes(image)
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'uav_id': 1,
                'roi_id': 'roi_8', 'aruco_id': 8,
                'gps': {'lat': 1.0, 'lon': 2.0, 'alt': 3.0},
                'wall_time': 100.0, 'detection_completed_wall_time': 100.0,
                 'detection_monotonic': 10.0, 'clock_domain': 'WALL_TIME',
                 'packet_id': 'pkt', 'transfer_id': 'pkt',
                'source_node': 'uav1', 'image_bytes': 3, 'image_format': 'rgb8',
                'image_width': 1, 'image_height': 1,
                'image_sha256': digest, 'raw_observation_sha256': digest}
    assert rx.validate_image_metadata(metadata, image, 'pkt') == []
    mutations = [('image_bytes', 4), ('image_width', 2), ('transfer_id', 'other'),
                 ('observation_id', None), ('gps', {'lat': 1, 'lon': 2}),
                 ('wall_time', float('nan')), ('source_node', None),
                 ('image_format', None), ('raw_observation_sha256', '0' * 64)]
    rejected = []
    for key, value in mutations:
        bad = copy.deepcopy(metadata)
        bad[key] = value
        errors = rx.validate_image_metadata(bad, image, 'pkt')
        assert errors, key
        rejected.append(errors)
    return {'rejected_variants': len(rejected)}


def t_receiver_fail_closed_before_ack():
    receiver = rx.GcsReceiver('127.0.0.1', 0, str(OUT / 'fail_closed_journal.jsonl'),
                              image_dir=str(OUT / 'fail_closed_images'), transport='tcp')
    acked = []
    receiver._ack_completed = lambda *a, **k: acked.append(a)
    image = b'abc'
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'uav_id': 1,
                'roi_id': 'roi_8', 'aruco_id': 8,
                'gps': {'lat': 1, 'lon': 2, 'alt': 3}, 'wall_time': 100.0,
                 'detection_completed_wall_time': 100.0,
                 'detection_monotonic': 10.0, 'clock_domain': 'WALL_TIME'}
    result = {'status': 'COMPLETE', 'packet_id': 'pkt-invalid-meta',
              'observation_id': 'obs', 'image': image,
              'image_sha256': sha256_bytes(image),
              'payload_sha256': payload_digest(metadata), 'metadata': metadata,
              'chunk_count': 1}
    assert receiver._accept_completed(result, ('127.0.0.1', 1), {}) is None
    assert 'pkt-invalid-meta' not in receiver.completed and not acked
    valid = dict(metadata, packet_id='pkt-write-fail', transfer_id='pkt-write-fail',
                 source_node='uav1', image_bytes=3, image_format='rgb8',
                 image_width=1, image_height=1, image_sha256=sha256_bytes(image))
    result = {'status': 'COMPLETE', 'packet_id': 'pkt-write-fail',
              'observation_id': 'obs', 'image': image,
              'image_sha256': sha256_bytes(image),
              'payload_sha256': payload_digest(valid), 'metadata': valid,
              'chunk_count': 1}
    original_write = receiver._write
    receiver._write = lambda record: (_ for _ in ()).throw(OSError('fixture disk failure'))
    try:
        try:
            receiver._accept_completed(result, ('127.0.0.1', 1), {})
        except OSError:
            pass
        else:
            raise AssertionError('persistence failure did not propagate')
    finally:
        receiver._write = original_write
    assert 'pkt-write-fail' not in receiver.completed and not acked
    return {'invalid_metadata_no_ack': True, 'persistence_failure_no_ack': True}


def t_env_config_and_diagnostics(monkeypatch=None):
    now = time.time()
    trust = {'mode': 'VPN', 'policy_id': 'TEST_TRUST', 'approved_by': 'TEST',
             'evidence_ref': 'fixture://trust', 'verified_at': now,
             'expires_at': now + 300, 'max_age_s': 300}
    clock = {'method': 'NTP', 'clock_domain': 'WALL_TIME', 'source': 'TEST_NTP',
             'measured_at': now, 'offset_s': 0.0, 'uncertainty_s': 0.01,
             'evidence_ref': 'fixture://clock', 'verifier': 'TEST'}
    env = {'SS_GCS_HOST': '192.0.2.1', 'SS_GCS_PORT': '49281',
           'SS_GCS_TRANSPORT': 'tcp', 'SS_GCS_TIMEOUT_S': '0.5',
           'SS_GCS_RETRIES': '2', 'SS_GCS_CHUNK_BYTES': '1024',
           'SS_GCS_DESTINATION_ID': 'TEST_GCS',
           'SS_GCS_RECEIVER_ID': 'TEST_RECEIVER',
           'SS_GCS_EVIDENCE_JOURNAL': str(OUT / 'sender_evidence.jsonl'),
           'SS_GCS_TRUST_POLICY_JSON': json.dumps(trust),
           'SS_GCS_CLOCK_EVIDENCE_JSON': json.dumps(clock)}
    sender = gt.ExternalGcsSender.from_env(env)
    assert sender.endpoint_class == 'EXTERNAL_GCS' and sender.retries == 2
    original_resolve = gt.socket.getaddrinfo
    original_connect = gt.socket.create_connection
    sender.transport = 'udp'
    gt.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, '', ('192.0.2.1', 49281))]
    try:
        dns = sender.diagnose_connection()
        assert dns['dns_valid'] is True and dns['reachable'] is None
    finally:
        gt.socket.getaddrinfo = original_resolve
    sender.transport = 'tcp'
    class Connected:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
    gt.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, '', ('192.0.2.1', 49281))]
    gt.socket.create_connection = lambda *a, **k: Connected()
    try:
        connected = sender.diagnose_connection()
        assert connected['reachable'] is True
        assert connected['external_delivery_verified'] is False
    finally:
        gt.socket.getaddrinfo = original_resolve
        gt.socket.create_connection = original_connect
        sender.close()
    return {'environment_config': True, 'dns_only': True,
            'tcp_diagnostic_no_payload': True}


for name, fn in [
    ('ack_identity_state_freshness', t_ack_validation),
    ('partial_tcp_reads_deadline', t_partial_tcp_reads_and_deadline),
    ('sendall_framing', t_sendall_framing),
    ('receiver_restart_persistence', t_receiver_restart_persistence),
    ('multi_marker_observation_identity', t_multi_marker_observation_identity),
    ('required_image_metadata', t_required_image_metadata),
    ('receiver_fail_closed_before_ack', t_receiver_fail_closed_before_ack),
    ('environment_config_and_diagnostics', t_env_config_and_diagnostics),
    ('image_hash_binding', t_image_hash_binding),
]:
    check(name, fn)

(OUT / 'result.json').write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
    for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
