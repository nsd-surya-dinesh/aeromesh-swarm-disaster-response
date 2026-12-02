#!/usr/bin/env python3
"""Separate-process local GCS protocol tests using the genuine ArUco 8 image.

All endpoints are loopback fixtures.  Results are not external GCS evidence.
"""
import hashlib
import json
import multiprocessing as mp
import socket
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from external_gcs_receiver import GcsReceiver
from gcs_transport import ExternalGcsSender, ACK_CORRELATED
from transfer_protocol import payload_digest

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z/genuine_detection')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_gcs_transport_offline_20261126_production_pipeline_source_closure')
OUT.mkdir(parents=True, exist_ok=True)
raw = (BASE / 'original_frame.raw').read_bytes()
obs = json.loads((BASE / 'genuine_observation_roi_8.json').read_text())
# The preserved legacy fixture predates inline image dimensions. Its capture
# report attests 640x480 rgb8; enrich only the in-memory replay metadata.
obs.setdefault('original_image', {}).update({'encoding': 'rgb8', 'width': 640, 'height': 480})
raw_sha = hashlib.sha256(raw).hexdigest()


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_receiver(name):
    port = free_port()
    journal = OUT / (name + '_journal.jsonl')
    images = OUT / (name + '_images')
    if journal.exists():
        journal.unlink()
    ready = mp.Event()
    proc = mp.Process(target=GcsReceiver('127.0.0.1', port, str(journal), 30,
                                        'GENUINE_IMAGE_LOCAL_FIXTURE',
                                        image_dir=str(images), ready_event=ready,
                                        transport='tcp').serve)
    proc.start()
    if not ready.wait(6) or not proc.is_alive():
        raise RuntimeError("GCS receiver process did not become ready")
    return proc, port, journal, images


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_genuine_roundtrip_and_duplicate():
    proc, port, journal, images = start_receiver('roundtrip')
    sender = ExternalGcsSender('127.0.0.1', port, timeout_s=3.0, retries=2,
                               backoff_s=0.02)
    try:
        first = sender.send(obs, raw)
        assert first['status'] == ACK_CORRELATED, first
        assert first['event_id'] == obs['event_id']
        assert first['image_sha256'] == raw_sha
        second = sender.send(obs, raw, packet_id=first['packet_id'])
        assert second['status'] == ACK_CORRELATED and second['attempts'] == 1, second
        journal_rows = rows(journal)
        receipts = [r for r in journal_rows if r['type'] == 'GCS_RECEIPT']
        duplicates = [r for r in journal_rows if r['type'] == 'DUPLICATE_PACKET']
        assert len(receipts) == 1, receipts
        assert duplicates, journal_rows
        receipt = receipts[0]
        assert receipt['payload_valid'] and receipt['image_valid']
        assert receipt['chunk_count'] == 29
        assert hashlib.sha256(Path(receipt['image_path']).read_bytes()).hexdigest() == raw_sha
        return {'status': 'PASS', 'packet_id': first['packet_id'],
                'chunks': receipt['chunk_count'], 'duplicate_reacked': True,
                'image_sha256': raw_sha, 'classification': 'LOCAL_LOOPBACK_FIXTURE'}
    finally:
        sender.close()
        proc.join(timeout=4)
        if proc.is_alive():
            proc.terminate()


def test_lost_ack_retry():
    port = free_port()
    stop = threading.Event()
    ready = threading.Event()
    state = {'attempts': 0, 'packet_id': None, 'nonces': []}

    def recv_exact(sock, size):
        data = b""
        while len(data) < size:
            part = sock.recv(size - len(data))
            if not part:
                return None
            data += part
        return data

    def flaky_server():
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', port))
        listener.listen(2)
        listener.settimeout(0.1)
        ready.set()
        while not stop.is_set() and state['attempts'] < 2:
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(3)
                try:
                    first = None
                    nonce = None
                    while True:
                        header = recv_exact(conn, 4)
                        if header is None:
                            break
                        size = struct.unpack(">I", header)[0]
                        packet = json.loads(recv_exact(conn, size).decode())
                        if packet.get('schema') in ('SS_IMAGE_TRANSFER_END_V1', 'SS_IMAGE_TRANSFER_END_V2'):
                            nonce = packet.get('attempt_nonce')
                            break
                        if first is None:
                            first = packet
                    state['attempts'] += 1
                    state['packet_id'] = first['packet_id']
                    state['nonces'].append(nonce)
                    if state['attempts'] == 1:
                        continue  # lost ACK fixture
                    ack = {'ack_id': first['packet_id'],
                           'transfer_id': first['transfer_id'],
                           'attempt_nonce': nonce,
                           'event_id': first['observation_id'],
                           'observation_id': first['observation_id'],
                           'payload_sha256': first['payload_sha256'],
                           'image_sha256': first['image_sha256'],
                           'image_valid': True,
                           'uav_id': first.get('uav_id'),
                           'origin_source_node': (first.get('origin_source_node')
                                                  or first.get('source_node')),
                           'state': 'RECEIVED_BY_GCS',
                           'reassembled_wall_time': time.time(),
                           'validated_wall_time': time.time(),
                           'gcs_received_wall_time': time.time(),
                           'ack_sent_wall_time': time.time()}
                    body = json.dumps(ack, sort_keys=True).encode()
                    conn.sendall(struct.pack(">I", len(body)) + body)
                except Exception:
                    continue
        listener.close()

    thread = threading.Thread(target=flaky_server, daemon=True)
    thread.start()
    assert ready.wait(3)
    sender = ExternalGcsSender('127.0.0.1', port, timeout_s=1.0,
                               retries=2, backoff_s=0.02)
    try:
        result = sender.send(obs, raw)
        assert result['status'] == ACK_CORRELATED, (result, state)
        assert result['attempts'] == 2 and state['attempts'] == 2, (result, state)
        assert len(set(state['nonces'])) == 2 and result['attempt_nonce'] == state['nonces'][1]
        return {'status': 'PASS', 'attempts': result['attempts'],
                'acks_dropped': 1, 'classification': 'LOCAL_LOOPBACK_FIXTURE'}
    finally:
        sender.close()
        stop.set()
        thread.join(timeout=2)


def test_timeout_terminal_state():
    port = free_port()
    sender = ExternalGcsSender('127.0.0.1', port, timeout_s=0.15,
                               retries=1, backoff_s=0)
    try:
        result = sender.send(obs, raw)
        assert result['status'] == 'RETRY_EXHAUSTED', result
        return {'status': 'PASS', 'terminal_state': result['status'],
                'classification': 'LOCAL_LOOPBACK_FIXTURE'}
    finally:
        sender.close()


results = [test_genuine_roundtrip_and_duplicate(), test_lost_ack_retry(),
           test_timeout_terminal_state()]
(OUT / 'result.json').write_text(json.dumps({'tests': results,
    'external_delivery_verified': False}, indent=2, sort_keys=True))
print(json.dumps({'tests': results, 'external_delivery_verified': False}, indent=2))
print('TOTAL 3 PASS 3 FAIL 0')
