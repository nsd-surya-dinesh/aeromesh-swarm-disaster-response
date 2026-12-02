#!/usr/bin/env python3
"""Offline adversarial transport, restart, relay-ACK and socket-policy tests."""
import base64
import copy
import hashlib
import json
import socket
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import external_gcs_receiver as rx
import gcs_transport as gt
import relay_node as relay
import transfer_protocol as tp
from gcs_config import TrustPolicy
from transfer_protocol import encode_transfer, payload_digest, sha256_bytes

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r2_transport')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_transport_hardening_offline_20261126_production_pipeline_source_closure.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


class FakeSock:
    def __init__(self, data=b'', timeout=None):
        self.data = bytearray(data)
        self.sent = []
        self.timeout = timeout
        self.timeout_calls = []
    def recv(self, n):
        if not self.data:
            return b''
        out = bytes(self.data[:n])
        del self.data[:n]
        return out
    def sendall(self, data):
        self.sent.append(bytes(data))
    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))
    def gettimeout(self):
        return self.timeout
    def settimeout(self, value):
        self.timeout = value
        self.timeout_calls.append(value)
    def close(self):
        pass
    def shutdown(self, how):
        pass


def framed(obj):
    body = json.dumps(obj, sort_keys=True).encode()
    return struct.pack('>I', len(body)) + body


def valid_trust(now=None):
    now = time.time() if now is None else now
    return TrustPolicy(mode='VPN', policy_id='TEST', approved_by='TEST',
                       evidence_ref='fixture://trust', verified_at=now,
                       expires_at=now + 300, max_age_s=300)


def t_fake_nonloopback_receiver_rejected():
    path = ROOT / 'untrusted.jsonl'
    path.unlink(missing_ok=True)
    try:
        rx.GcsReceiver('192.0.2.10', 0, str(path), transport='tcp')
    except ValueError as exc:
        assert 'trust' in str(exc)
        return {'rejected': True}
    raise AssertionError('untrusted non-loopback receiver accepted')


def t_receiver_pending_label_and_deadline():
    path = ROOT / 'pending.jsonl'
    path.unlink(missing_ok=True)
    receiver = rx.GcsReceiver('192.0.2.10', 49281, str(path), transport='tcp',
                              receiver_id='GCS_A', destination_id='ORG_GCS',
                              trust_policy=valid_trust(), idle_timeout_s=7.0,
                              connection_max_lifetime_s=25.0)
    assert receiver.label == 'EXTERNAL_ENDPOINT_PENDING'
    assert receiver.require_evidence_chain is True
    assert receiver.idle_timeout_s == 7.0 and receiver.connection_max_lifetime_s == 25.0
    try:
        rx.GcsReceiver('192.0.2.10', 0, str(ROOT / 'badlabel.jsonl'),
                       label='EXTERNAL_GCS', receiver_id='GCS_A',
                       destination_id='ORG_GCS', trust_policy=valid_trust())
    except ValueError:
        return {'pending_label': True, 'deadline_config': True, 'false_label_rejected': True}
    raise AssertionError('EXTERNAL_GCS label accepted without verifier')


def t_container_integration_label_accepted():
    path = ROOT / 'container_label.jsonl'
    path.unlink(missing_ok=True)
    receiver = rx.GcsReceiver('0.0.0.0', 0, str(path), transport='tcp',
                              label='CONTAINER_INTEGRATION')
    assert receiver.external_pending is False
    assert receiver.evidence_class == 'CONTAINER_TESTED'
    assert receiver.require_evidence_chain is False
    return {'container_label_accepted': True, 'external_trust_not_required': True}


def t_receiver_partial_read_timeout_bounded():
    sock = FakeSock(b'abcdef', timeout=5.0)
    original = rx.time.monotonic
    values = iter([0.0, 0.0, 0.5])
    rx.time.monotonic = lambda: next(values)
    try:
        assert rx.GcsReceiver._recv_exact(sock, 6, deadline=1.0) == b'abcdef'
        assert sock.timeout_calls and max(sock.timeout_calls) <= 1.0
    finally:
        rx.time.monotonic = original
    return {'partial_read': True, 'timeout_bounded': True}


def complete_receiver_receipt(path, image=b'image', pid='pkt-restart'):
    path.unlink(missing_ok=True)
    receiver = rx.GcsReceiver('127.0.0.1', 0, str(path), transport='tcp')
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'uav_id': 1,
                'roi_id': 'roi_8', 'aruco_id': 8,
                'gps': {'lat': 1, 'lon': 2, 'alt': 3}, 'wall_time': time.time(),
                'packet_id': pid, 'transfer_id': pid, 'source_node': 'uav1',
                'image_bytes': len(image), 'image_format': 'application/octet-stream',
                'image_width': 1, 'image_height': len(image),
                'image_sha256': sha256_bytes(image)}
    frames = encode_transfer(pid, image, metadata, chunk_bytes=2)
    result = None
    for frame in frames:
        result = receiver.reassembler.add(frame)
    receipt = receiver._accept_completed(result, ('127.0.0.1', 1), frames[-1],
                                         send_ack=False, strict_metadata=False)
    return receiver, frames, receipt


def t_restart_duplicate_idempotent():
    path = ROOT / 'restart.jsonl'
    receiver, frames, receipt = complete_receiver_receipt(path)
    restarted = rx.GcsReceiver('127.0.0.1', 0, str(path), transport='tcp')
    assert receipt['packet_id'] in restarted.reassembler.completed
    assert restarted.reassembler.add(frames[0])['status'] == 'DUPLICATE'
    count = sum(r.get('type') == 'GCS_RECEIPT' for r in restarted.evidence_journal.records)
    assert count == 1
    return {'receipts': count, 'duplicate_validated': True}


def t_restart_conflicting_content_rejected():
    path = ROOT / 'restart_conflict.jsonl'
    receiver, frames, receipt = complete_receiver_receipt(path, image=b'image')
    restarted = rx.GcsReceiver('127.0.0.1', 0, str(path), transport='tcp')
    other = encode_transfer('pkt-restart', b'other', frames[0]['metadata'], chunk_bytes=2)
    assert restarted.reassembler.add(other[0])['status'] == 'CONFLICT'
    assert restarted.completed['pkt-restart']['image_sha256_computed'] == receipt['image_sha256_computed']
    return {'conflict_rejected': True}


def t_old_receipt_fingerprint_restore():
    path = ROOT / 'old_receipt.jsonl'
    path.unlink(missing_ok=True)
    image = b'old-image'
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'uav_id': 1,
                'roi_id': 'roi_8', 'aruco_id': 8,
                'gps': {'lat': 1, 'lon': 2, 'alt': 3}, 'wall_time': time.time(),
                'packet_id': 'pkt-old', 'transfer_id': 'pkt-old', 'source_node': 'uav1',
                'image_bytes': len(image), 'image_format': 'application/octet-stream',
                'image_width': 1, 'image_height': len(image),
                'image_sha256': sha256_bytes(image)}
    image_path = ROOT / 'old.raw'
    image_path.write_bytes(image)
    receipt = {'type': 'GCS_RECEIPT', 'packet_id': 'pkt-old', 'transfer_id': 'pkt-old',
               'observation_id': 'obs', 'event_id': 'obs', 'metadata': metadata,
               'payload_valid': True, 'image_valid': True,
               'payload_sha256_computed': payload_digest(metadata),
               'image_sha256_computed': sha256_bytes(image), 'image_bytes': len(image),
               'image_path': str(image_path), 'chunk_count': 3,
               'receiver_wall_time': time.time()}
    path.write_text(json.dumps(receipt) + '\n')
    receiver = rx.GcsReceiver('127.0.0.1', 0, str(path), transport='tcp')
    frames = encode_transfer('pkt-old', image, metadata, chunk_bytes=3)
    result = None
    for frame in frames:
        result = receiver.reassembler.add(frame)
    accepted = receiver._accept_completed(result, ('127.0.0.1', 1), frames[-1],
                                          send_ack=False, strict_metadata=False)
    assert accepted['chunk_hashes'] and len(accepted['chunk_hashes']) == 3
    assert sum(r.get('type') == 'GCS_RECEIPT' for r in receiver.evidence_journal.records) == 1
    return {'old_receipt_reused': True, 'fingerprints_restored': True}


def t_early_receive_bounds():
    old_image, old_chunk = tp.MAX_IMAGE_BYTES, tp.MAX_CHUNK_BYTES
    tp.MAX_IMAGE_BYTES, tp.MAX_CHUNK_BYTES = 10, 8
    try:
        reassembler = tp.TransferReassembler()
        for idx in range(3):
            chunk = b'abcd'
            frame = {'schema': tp.SCHEMA, 'packet_id': 'pkt-bound', 'transfer_id': 'pkt-bound',
                     'chunk_id': 'pkt-bound:chunk:%d' % idx, 'observation_id': 'obs',
                     'created_time': 100.0, 'expires_time': 200.0, 'clock_source': 'WALL_TIME',
                     'chunk_index': idx, 'chunk_count': 3, 'image_sha256': '0' * 64,
                     'payload_sha256': payload_digest({'observation_id': 'obs'}),
                     'chunk_sha256': sha256_bytes(chunk),
                     'metadata': {'observation_id': 'obs'},
                     'image_chunk_b64': base64.b64encode(chunk).decode()}
            result = reassembler.add(frame, now=101.0)
        assert result['status'] == 'OVERSIZE' and 'pkt-bound' not in reassembler.completed
        oversized = dict(frame, chunk_index=0, chunk_count=1,
                         image_chunk_b64=base64.b64encode(b'123456789').decode(),
                         chunk_sha256=sha256_bytes(b'123456789'))
        assert reassembler.add(oversized, now=101.0)['status'] == 'OVERSIZE'
        return {'cumulative_bound': True, 'chunk_bound': True}
    finally:
        tp.MAX_IMAGE_BYTES, tp.MAX_CHUNK_BYTES = old_image, old_chunk


def t_strict_chunk_integer_types():
    frame = encode_transfer('pkt-int', b'x', {})[0]
    frame['chunk_index'] = '0'
    assert tp.TransferReassembler().add(frame)['status'] == 'INVALID_FRAME'
    return {'string_index_rejected': True}


def t_legacy_udp_conflict_no_ack():
    path = ROOT / 'legacy_udp.jsonl'
    path.unlink(missing_ok=True)
    receiver = rx.GcsReceiver('127.0.0.1', 0, str(path), transport='udp')
    receiver.sock = FakeSock()
    image = b'legacy'
    payload = {'image_b64': base64.b64encode(image).decode(),
               'image_sha256': sha256_bytes(image), 'event_id': 'evt', 'uav_id': 1,
               'roi_id': 'roi_1', 'sim_time_s': 1.0, 'wall_time': time.time()}
    packet = {'packet_id': 'pkt-legacy', 'payload': payload,
              'payload_sha256': payload_digest(payload)}
    receiver._handle_legacy(packet, ('127.0.0.1', 1))
    assert len(receiver.sock.sent) == 1
    conflict = copy.deepcopy(packet)
    conflict['payload']['image_b64'] = base64.b64encode(b'other').decode()
    conflict['payload']['image_sha256'] = sha256_bytes(b'other')
    conflict['payload_sha256'] = payload_digest(conflict['payload'])
    receiver._handle_legacy(conflict, ('127.0.0.1', 1))
    assert len(receiver.sock.sent) == 1
    assert any(r.get('type') == 'PACKET_ID_CONFLICT' for r in receiver.evidence_journal.records)
    return {'conflict_not_acked': True}


def relay_fixture(journal_name):
    journal = ROOT / journal_name
    journal.unlink(missing_ok=True)
    node = relay.RelayNode('relay1', '127.0.0.1', 0, '127.0.0.1', 1, 'GCS',
                           {'uav1': (0, 0), 'relay1': (90, 0), 'GCS': (180, 0)},
                           str(journal), label='LOCALHOST_INTEGRATION',
                           expected_receiver_id='GCS_A', expected_destination_id='ORG_GCS')
    now = time.time()
    metadata = {'observation_id': 'obs', 'event_id': 'obs', 'source_node': 'uav1',
                'detection_completed_wall_time': now - 10.0, 'detection_monotonic': 10.0,
                'clock_domain': 'WALL_TIME'}
    frame = encode_transfer('pkt-relay', b'x', metadata, chunk_bytes=8,
                            created_time=now - 10.0, expires_time=now + 100.0, strict=True)[0]
    frame['attempt_nonce'] = 'nonce-relay'
    end = {'schema': relay.STRICT_END_SCHEMA, 'packet_id': 'pkt-relay',
           'transfer_id': 'pkt-relay', 'observation_id': 'obs', 'event_id': 'obs',
           'attempt_nonce': 'nonce-relay', 'chunk_count': 1, 'source_node': 'uav1',
           'origin_source_node': 'uav1',
           'observation_provenance_sha256': frame['observation_provenance_sha256'],
           'transfer_fingerprint': frame['transfer_fingerprint'],
           'chunk_manifest_sha256': frame['chunk_manifest_sha256'],
           'clock_offset_s': 0.0, 'clock_uncertainty_s': 0.01,
           'end_wall_time': now}
    ack = {'ack_id': 'pkt-relay', 'transfer_id': 'pkt-relay',
           'attempt_nonce': 'nonce-relay', 'event_id': 'obs', 'observation_id': 'obs',
           'state': 'RECEIVED_BY_GCS', 'image_valid': True,
           'payload_sha256': frame['payload_sha256'], 'image_sha256': frame['image_sha256'],
           'receiver_id': 'GCS_A', 'destination_id': 'ORG_GCS',
           'receiver_evidence_class': 'EXTERNAL_ENDPOINT_PENDING',
           'receipt_evidence_hash': 'a' * 64, 'receipt_nonce': 'nonce-relay',
           'observation_provenance_sha256': frame['observation_provenance_sha256'],
           'transfer_fingerprint': frame['transfer_fingerprint'],
           'chunk_manifest_sha256': frame['chunk_manifest_sha256'],
           'chunk_count': 1, 'clock_evidence_id': 'clock-id',
           'reassembled_wall_time': now, 'validated_wall_time': now + 0.01,
           'gcs_received_wall_time': now + 0.01, 'persisted_wall_time': now + 0.01,
           'ack_sent_wall_time': now + 0.02}
    downstream = FakeSock(framed(frame) + framed(end))
    upstream = FakeSock(framed(ack))
    return node, downstream, upstream, ack


def t_relay_valid_ack_persisted():
    node, downstream, upstream, ack = relay_fixture('relay_valid.jsonl')
    node._forward_connection(downstream, upstream, ('127.0.0.1', 2))
    assert downstream.sent and json.loads(downstream.sent[0][4:]) == ack
    records = node.evidence_journal.records
    forwarded = [r for r in records if r.get('type') == 'ACK_FORWARDED']
    assert len(forwarded) == 1 and forwarded[0]['ack'] == ack
    return {'full_ack_persisted': True}


def t_relay_bad_ack_not_forwarded():
    for name, mutate in (
        ('stale', lambda a: dict(a, attempt_nonce='old')),
        ('wrong_packet', lambda a: dict(a, ack_id='other', transfer_id='other')),
        ('wrong_state', lambda a: dict(a, state='QUEUED')),
        ('wrong_hash', lambda a: dict(a, image_sha256='0' * 64)),
    ):
        node, downstream, upstream, ack = relay_fixture('relay_%s.jsonl' % name)
        upstream.data = bytearray(framed(mutate(ack)))
        try:
            node._forward_connection(downstream, upstream, ('127.0.0.1', 2))
        except ValueError:
            pass
        else:
            raise AssertionError('invalid relay ACK accepted: %s' % name)
        assert downstream.sent == []
        assert not any(r.get('type') == 'ACK_FORWARDED' for r in node.evidence_journal.records)
    return {'invalid_acks_rejected': 4}


def t_sender_close_and_cache_bound():
    sender = gt.ExternalGcsSender('127.0.0.1', 9)
    try:
        metadata = {'observation_id': 'obs', 'event_id': 'obs', 'source_node': 'uav1',
                    'detection_completed_wall_time': 100.0,
                    'detection_monotonic': 10.0, 'clock_domain': 'WALL_TIME'}
        frames = sender._frames_for('pkt-cache', b'image', metadata,
                                    payload_digest(metadata), sha256_bytes(b'image'))
        assert frames and all(len(value) == 4 for value in sender._frame_cache.values())
        assert all(isinstance(value[2], float) for value in sender._frame_cache.values())
        sender.close()
        sender.close()
        try:
            sender.send({'event_id': 'obs'}, b'image')
        except RuntimeError:
            return {'close_idempotent': True, 'cache_has_no_frames_or_images': True}
        raise AssertionError('closed sender accepted send')
    finally:
        sender.close()


def t_udp_resolved_peer_and_port_validation():
    original_resolve = gt.socket.getaddrinfo
    gt.socket.getaddrinfo = lambda *a, **k: [(socket.AF_INET, socket.SOCK_DGRAM, 17, '', ('192.0.2.10', 49281))]
    class PeerSock(FakeSock):
        def __init__(self, wrong_port=False):
            super().__init__()
            self.wrong_port = wrong_port
            self.ack = None
            self.calls = 0
        def sendto(self, data, addr):
            self.sent.append((bytes(data), addr))
            if self.ack is None:
                frame = json.loads(bytes(data).decode())
                now = time.time()
                self.ack = {'ack_id': frame['packet_id'], 'transfer_id': frame['transfer_id'],
                            'attempt_nonce': frame['attempt_nonce'],
                            'event_id': frame['observation_id'],
                            'observation_id': frame['observation_id'],
                            'payload_sha256': frame['payload_sha256'],
                            'image_sha256': frame['image_sha256'], 'image_valid': True,
                            'uav_id': frame.get('uav_id'),
                            'origin_source_node': (frame.get('origin_source_node')
                                                   or frame.get('source_node')),
                            'state': 'RECEIVED_BY_GCS', 'reassembled_wall_time': now,
                            'validated_wall_time': now, 'gcs_received_wall_time': now, 'persisted_wall_time': now,
                            'ack_sent_wall_time': now}
        def recvfrom(self, n):
            self.calls += 1
            if self.calls > 1:
                raise socket.timeout()
            port = 49282 if self.wrong_port else 49281
            return json.dumps(self.ack).encode(), ('192.0.2.10', port)
    observation = {'event_id': 'obs-udp', 'uav_id': 1, 'roi_id': 'roi_1', 'aruco_id': 1,
                   'gps': {'lat': 1, 'lon': 2, 'alt': 3}, 'capture_wall_time': time.time(),
                   'raw_observation_sha256': sha256_bytes(b'udp-image'),
                   'original_image': {'encoding': 'application/octet-stream',
                                      'width': 1, 'height': 10}}
    try:
        good = gt.ExternalGcsSender('localhost', 49281, transport='udp',
                                    timeout_s=0.05, retries=1, chunk_bytes=8)
        good.sock = PeerSock()
        try:
            result = good.send(observation, b'udp-image')
            assert result['status'] == 'ACK_CORRELATED', result
        finally:
            good.close()
        bad = gt.ExternalGcsSender('localhost', 49281, transport='udp',
                                   timeout_s=0.05, retries=1, chunk_bytes=8)
        bad.sock = PeerSock(wrong_port=True)
        try:
            result = bad.send(observation, b'udp-image')
            assert result['status'] == 'RETRY_EXHAUSTED'
            assert any(e.get('ack_rejected') == 'ack_source_mismatch' for e in bad.events)
        finally:
            bad.close()
        return {'resolved_peer_accepted': True, 'wrong_port_rejected': True}
    finally:
        gt.socket.getaddrinfo = original_resolve


def t_external_ack_destination_and_trust():
    from clock_sync import ClockSyncEvidence
    from gcs_config import GcsConfig
    now = time.time()
    config = GcsConfig('192.0.2.10', 49281, destination_id='ORG_GCS',
                       receiver_id='GCS_A', evidence_class='EXTERNAL_ENDPOINT_PENDING',
                       trust_policy=valid_trust(now),
                       clock_evidence=ClockSyncEvidence(
                           method='NTP', clock_domain='WALL_TIME', source='TEST',
                           measured_at=now, offset_s=0.0, uncertainty_s=0.01,
                           evidence_ref='fixture://clock', verifier='TEST'),
                       evidence_journal=str(ROOT / 'external_sender.jsonl'))
    sender = gt.ExternalGcsSender.from_config(config)
    ack = {'ack_id': 'pkt', 'transfer_id': 'pkt', 'attempt_nonce': 'nonce',
           'event_id': 'obs', 'observation_id': 'obs', 'state': 'RECEIVED_BY_GCS',
           'payload_sha256': 'a' * 64, 'image_sha256': 'b' * 64, 'image_valid': True,
           'reassembled_wall_time': now - 0.2, 'validated_wall_time': now - 0.1,
           'gcs_received_wall_time': now - 0.1, 'persisted_wall_time': now - 0.1,
           'ack_sent_wall_time': now,
           'destination_id': 'ORG_GCS', 'receiver_id': 'GCS_A',
           'receiver_evidence_class': 'EXTERNAL_ENDPOINT_PENDING',
           'receipt_evidence_hash': 'a' * 64, 'receipt_nonce': 'nonce',
           'clock_evidence_id': sender.clock_evidence.evidence_id}
    try:
        assert sender._valid_ack(ack, 'pkt', 'obs', 'a' * 64, 'b' * 64, 'nonce')[0]
        for key, value in (('destination_id', 'OTHER'), ('receiver_id', 'OTHER'),
                           ('attempt_nonce', 'old'), ('state', 'QUEUED')):
            bad = dict(ack, **{key: value})
            valid, reason = sender._valid_ack(bad, 'pkt', 'obs', 'a' * 64, 'b' * 64, 'nonce')
            assert not valid, (key, reason)
        return {'wrong_destination_rejected': True, 'wrong_receiver_rejected': True,
                'stale_nonce_rejected': True, 'untrusted_state_rejected': True}
    finally:
        sender.close()


def t_ipv6_socket_selection():
    original_resolve, original_socket = gt.socket.getaddrinfo, gt.socket.socket
    class S:
        def __init__(self, family, kind, proto):
            self.family = family
            self.bound = None
        def bind(self, address):
            self.bound = address
        def settimeout(self, value):
            pass
        def close(self):
            pass
    made = []
    def make(family, kind, proto):
        sock = S(family, kind, proto)
        made.append(sock)
        return sock
    gt.socket.getaddrinfo = lambda *a, **k: [(socket.AF_INET6, socket.SOCK_DGRAM, 17, '', ('::1', 9, 0, 0))]
    gt.socket.socket = make
    try:
        sock = gt._open_udp_socket('::1', 9)
        assert made[0].family == socket.AF_INET6 and made[0].bound == ('::', 0)
        sock.close()
        return {'ipv6_udp_factory_selected': True}
    finally:
        gt.socket.getaddrinfo, gt.socket.socket = original_resolve, original_socket


for name, fn in [
    ('fake_nonloopback_receiver_rejected', t_fake_nonloopback_receiver_rejected),
    ('receiver_pending_label_and_deadline', t_receiver_pending_label_and_deadline),
    ('container_integration_label_accepted', t_container_integration_label_accepted),
    ('receiver_partial_read_timeout_bounded', t_receiver_partial_read_timeout_bounded),
    ('restart_duplicate_idempotent', t_restart_duplicate_idempotent),
    ('restart_conflicting_content_rejected', t_restart_conflicting_content_rejected),
    ('old_receipt_fingerprint_restore', t_old_receipt_fingerprint_restore),
    ('early_receive_bounds', t_early_receive_bounds),
    ('strict_chunk_integer_types', t_strict_chunk_integer_types),
    ('legacy_udp_conflict_no_ack', t_legacy_udp_conflict_no_ack),
    ('relay_valid_ack_persisted', t_relay_valid_ack_persisted),
    ('relay_bad_ack_not_forwarded', t_relay_bad_ack_not_forwarded),
    ('sender_close_and_cache_bound', t_sender_close_and_cache_bound),
    ('udp_resolved_peer_and_port_validation', t_udp_resolved_peer_and_port_validation),
    ('external_ack_destination_and_trust', t_external_ack_destination_and_trust),
    ('ipv6_socket_selection', t_ipv6_socket_selection),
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
