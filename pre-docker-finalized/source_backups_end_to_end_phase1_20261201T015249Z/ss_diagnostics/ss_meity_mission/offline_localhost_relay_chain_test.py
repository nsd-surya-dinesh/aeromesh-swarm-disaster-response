#!/usr/bin/env python3
"""Real localhost TCP relay-chain integration using the genuine ROI_8 image.

This proves process-to-process receipt/forwarding and ACK traversal only. It is
not UAV runtime, radio, external GCS or <=10 s mission evidence.
"""
import collections
import hashlib
import json
import statistics
import multiprocessing as mp
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from external_gcs_receiver import GcsReceiver
from gcs_transport import ExternalGcsSender, ACK_CORRELATED
from delivery_metrics import aggregate_delivery_metrics, latency_summary
from relay_node import RelayNode

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z/genuine_detection')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_localhost_relay_chain_20261126_production_pipeline_source_closure')
OUT.mkdir(parents=True, exist_ok=True)
raw = (BASE / 'original_frame.raw').read_bytes()
obs = json.loads((BASE / 'genuine_observation_roi_8.json').read_text())
# Legacy fixture metadata is completed from its preserved 640x480 rgb8 report.
obs.setdefault('original_image', {}).update({'encoding': 'rgb8', 'width': 640, 'height': 480})
positions = {'uav1': (0, 0), 'relay1': (90, 0), 'relay2': (180, 0), 'GCS': (270, 0)}


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def rows(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


gcs_port = free_port()
relay2_port = free_port()
relay1_port = free_port()
gcs_journal = OUT / 'gcs_journal.jsonl'
relay2_journal = OUT / 'relay2_journal.jsonl'
relay1_journal = OUT / 'relay1_journal.jsonl'
for p in (gcs_journal, relay2_journal, relay1_journal):
    p.unlink(missing_ok=True)

gcs_ready = mp.Event()
relay2_ready = mp.Event()
relay1_ready = mp.Event()
gcs = mp.Process(target=GcsReceiver('127.0.0.1', gcs_port, str(gcs_journal), 30,
                                    'LOCALHOST_GCS', image_dir=str(OUT / 'gcs_images'),
                                    transport='tcp', ready_event=gcs_ready).serve)
relay2 = mp.Process(target=RelayNode('relay2', '127.0.0.1', relay2_port,
                                     '127.0.0.1', gcs_port, 'GCS', positions,
                                     str(relay2_journal), 30,
                                     ready_event=relay2_ready).serve)
relay1 = mp.Process(target=RelayNode('relay1', '127.0.0.1', relay1_port,
                                     '127.0.0.1', relay2_port, 'relay2', positions,
                                     str(relay1_journal), 30,
                                     ready_event=relay1_ready).serve)
processes = [gcs, relay2, relay1]
try:
    for proc, ready, name in [(gcs, gcs_ready, 'gcs'), (relay2, relay2_ready, 'relay2'),
                              (relay1, relay1_ready, 'relay1')]:
        proc.start()
        if not ready.wait(6) or not proc.is_alive():
            raise RuntimeError('%s failed to start' % name)
    sender = ExternalGcsSender('127.0.0.1', relay1_port, timeout_s=5.0,
                               retries=2, backoff_s=0.05, chunk_bytes=32768)
    try:
        result = sender.send(obs, raw)
    finally:
        sender.close()
    assert result['status'] == ACK_CORRELATED, result
    assert result['endpoint_class'] == 'LOCALHOST_GCS'
    gcs_rows = rows(gcs_journal)
    r1_rows = rows(relay1_journal)
    r2_rows = rows(relay2_journal)
    receipts = [r for r in gcs_rows if r['type'] == 'GCS_RECEIPT']
    assert len(receipts) == 1, receipts
    receipt = receipts[0]
    assert receipt['chunk_count'] == 29 and receipt['image_valid'] is True
    assert hashlib.sha256(Path(receipt['image_path']).read_bytes()).hexdigest() == hashlib.sha256(raw).hexdigest()
    for journal in (r1_rows, r2_rows):
        received = [r for r in journal if r['type'] == 'RELAY_RECEIVED_CHUNK']
        forwarded = [r for r in journal if r['type'] == 'RELAY_FORWARDED_CHUNK']
        assert len(received) == 29 and len(forwarded) == 29, (len(received), len(forwarded))
        assert all(r['hop_distance_m'] <= 100.0 for r in received + forwarded)
        assert all(r['observation_id'] == obs['event_id'] for r in received + forwarded)
    hop_types = {'RELAY_RECEIVED_CHUNK', 'RELAY_FORWARDED_CHUNK',
                 'RELAY_RECEIVED_END', 'RELAY_FORWARDED_END'}
    assert all(r['hop_distance_m'] == 90.0 for r in r1_rows if r['type'] in hop_types)
    assert all(r['hop_distance_m'] == 90.0 for r in r2_rows if r['type'] in hop_types)
    assert any(r['type'] == 'ACK_FORWARDED' for r in r1_rows)
    assert any(r['type'] == 'ACK_FORWARDED' for r in r2_rows)
    r1_in = {r['chunk_id']: r for r in r1_rows if r['type'] == 'RELAY_RECEIVED_CHUNK'}
    r1_out = {r['chunk_id']: r for r in r1_rows if r['type'] == 'RELAY_FORWARDED_CHUNK'}
    r2_in = {r['chunk_id']: r for r in r2_rows if r['type'] == 'RELAY_RECEIVED_CHUNK'}
    r2_out = {r['chunk_id']: r for r in r2_rows if r['type'] == 'RELAY_FORWARDED_CHUNK'}
    gcs_progress = {r['chunk_id']: r for r in gcs_rows
                    if r['type'] == 'TRANSFER_PROGRESS' and r.get('chunk_id')}
    ordered_r1_in = sorted(r1_in.values(), key=lambda r: int(r['chunk_id'].rsplit(':', 1)[1]))
    hop1 = [record['received_at'] - sent_at
            for record, sent_at in zip(ordered_r1_in, result['chunk_sent_wall_times'])]
    hop2 = [r2_in[k]['received_at'] - r1_out[k]['forwarded_at'] for k in r2_in]
    hop3 = [gcs_progress[k]['wall_time'] - r2_out[k]['forwarded_at']
            for k in gcs_progress]
    def stats(values):
        return {'count': len(values), 'min_s': min(values), 'max_s': max(values),
                'mean_s': statistics.mean(values)}
    transport_events = [{'packet_id': result['packet_id'],
                         'attempt': result['attempts'], 'status': 'ACK_CORRELATED'}]
    transport_events.extend({'status': 'LINK_ATTEMPT'} for _ in range(3))
    aggregate = aggregate_delivery_metrics([result['packet_id']], [receipt],
                                           transport_events, now=time.time(),
                                           clock_source='WALL_TIME', cohort_closed=True)
    metrics = {
        'classification': 'LOCALHOST_INTEGRATION', 'clock_domain': 'WALL_TIME',
        'logical_packets_sent': 1, 'valid_unique_gcs_receipts': 1,
        'duplicate_packet_records': sum(r['type'] == 'DUPLICATE_PACKET' for r in gcs_rows),
        'pdr_formula': aggregate['formula'], 'pdr_numerator': aggregate['numerator'],
        'pdr_denominator': aggregate['denominator'], 'pdr': aggregate['pdr'],
        'retry_attempts': aggregate['retry_attempts'],
        'link_attempts': aggregate['link_attempts'], 'link_drops': aggregate['link_drops'],
        'relay_chunk_transmissions': sum(r['type'] == 'RELAY_FORWARDED_CHUNK'
                                          for r in r1_rows + r2_rows),
        'packet_creation_to_gcs_receipt_s': receipt['receiver_wall_time'] - receipt['created_time'],
        'integrity_validation_duration_s': receipt['validated_wall_time'] - receipt['reassembled_wall_time'],
        'post_validation_persistence_s': receipt['receiver_wall_time'] - receipt['validated_wall_time'],
        'ack_roundtrip_monotonic_s': result['ack_roundtrip_monotonic_s'],
        'historical_detection_to_gcs_receipt_s': receipt['latency_s'],
        'hop_1_uav1_to_relay1_chunk_latency_s': stats(hop1),
        'hop_2_relay1_to_relay2_chunk_latency_s': stats(hop2),
        'hop_3_relay2_to_gcs_chunk_latency_s': stats(hop3),
        'hop_distances_m': [90.0, 90.0, 90.0],
        'latency_summary': latency_summary([{
            'packet_id': result['packet_id'],
            'detection_to_gcs_receipt_s': receipt['latency_s'],
            'sla_evaluable': False, 'clock_domain': 'WALL_TIME'}], min_samples=20),
        'live_10s_sla_evaluable': False, 'live_10s_sla_status': 'NOT_VERIFIED',
        'runtime_uav_forwarding_verified': False, 'external_gcs_verified': False,
    }
    (OUT / 'metrics.json').write_text(json.dumps(metrics, indent=2, sort_keys=True))
    summary = {
        'classification': 'LOCALHOST_INTEGRATION',
        'status': 'PASS',
        'packet_id': result['packet_id'],
        'observation_id': obs['event_id'],
        'chunks': 29,
        'route': ['uav1', 'relay1', 'relay2', 'GCS'],
        'hop_distances_m': [90.0, 90.0, 90.0],
        'relay1_received_chunks': sum(r['type'] == 'RELAY_RECEIVED_CHUNK' for r in r1_rows),
        'relay2_received_chunks': sum(r['type'] == 'RELAY_RECEIVED_CHUNK' for r in r2_rows),
        'gcs_receipts': len(receipts),
        'image_sha256': receipt['image_sha256_computed'],
        'ack_correlated': True,
        'runtime_uav_forwarding_verified': False,
        'external_gcs_verified': False,
        'metrics_evidence': 'metrics.json',
    }
    (OUT / 'result.json').write_text(json.dumps(summary, indent=2, sort_keys=True))
    print(json.dumps(summary, indent=2, sort_keys=True))
    print('TOTAL 1 PASS 1 FAIL 0')
finally:
    for proc in processes:
        if proc.is_alive():
            proc.terminate()
    for proc in processes:
        proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=2)
