#!/usr/bin/env python3
"""Offline pipeline delivery-boundary test using the genuine image/observation."""
import copy
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline
from control_panel import ControlPanel
from mesh_transport import MeshTransport

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z/genuine_detection')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_pipeline_delivery_offline_20261126_production_pipeline_source_closure')
OUT.mkdir(parents=True, exist_ok=True)
raw = (BASE / 'original_frame.raw').read_bytes()
ev = copy.deepcopy(json.loads((BASE / 'genuine_observation_roi_8.json').read_text()))
ev['capture_wall_time'] = time.time()
ev['observation_id'] = ev['event_id']
ev['detection_completed_wall_time'] = ev['capture_wall_time']
ev['detector_completed_wall_time'] = ev['capture_wall_time']
ev['detection_completed_monotonic'] = time.monotonic()
ev['detector_completed_monotonic'] = ev['detection_completed_monotonic']
ev['detection_monotonic'] = ev['detection_completed_monotonic']
ev['queue_timestamp'] = ev['capture_wall_time'] + 0.01


class FakeExternalSender:
    def __init__(self):
        self.calls = []

    def send(self, observation, image, packet_id=None):
        self.calls.append({'observation_id': observation['event_id'],
                           'packet_id': packet_id, 'image_bytes': len(image)})
        return {'status': 'ACK_CORRELATED', 'packet_id': packet_id,
                'transfer_id': packet_id, 'ack_id': packet_id,
                'event_id': observation['event_id'],
                'observation_id': observation['observation_id'],
                'observation_provenance_sha256': 'a' * 64,
                'endpoint_class': 'LOCALHOST_GCS',
                'evidence_class': 'LOCALHOST_TESTED',
                'chunks': 1, 'payload_sha256': 'b' * 64,
                'image_sha256': 'c' * 64,
                'packet_created_wall_time': ev['capture_wall_time'] + 0.02,
                'packet_expires_wall_time': ev['capture_wall_time'] + 30.0,
                'reassembled_wall_time': ev['capture_wall_time'] + 1.9,
                'gcs_received_wall_time': ev['capture_wall_time'] + 2.0,
                'validated_wall_time': ev['capture_wall_time'] + 2.0,
                'ack_sent_wall_time': ev['capture_wall_time'] + 2.05,
                'first_send_wall_time': ev['capture_wall_time'] + 0.1,
                'clock_synchronized': True,
                'sender_correlated_wall_time': ev['capture_wall_time'] + 2.1}


panel = ControlPanel({'uav1': (0, 0), 'relay1': (90, 0), 'GCS': (180, 0)},
                     str(OUT / 'panel_journal.jsonl'))
mesh = MeshTransport(panel.simulation_inputs()['nodes'], {'relay1': 'RELAY'})
sender = FakeExternalSender()
record = pipeline.deliver_observation(ev, raw, mesh, sender, panel)
assert record['mesh_model']['status'] == 'MODEL_DELIVERED'
assert record['mesh_model']['classification'] == 'SIMULATOR_MODEL'
assert record['mesh_model']['runtime_forwarding_verified'] is False
assert record['external_direct']['status'] == 'ACK_CORRELATED'
assert record['direct_ack_correlated'] is True
assert record['localhost_gcs_verified'] is True
assert record['external_delivery_verified'] is False
assert record['latency']['within_10s'] is True
assert sender.calls[0]['packet_id'] == record['packet_id']
assert sender.calls[0]['image_bytes'] == len(raw)
snapshot = panel.snapshot()
assert snapshot['relay_topology'] and snapshot['gcs_acks'][record['packet_id']]['ack_id'] == record['packet_id']
assert snapshot['latency_by_packet'][record['packet_id']]['within_10s'] is True
(OUT / 'result.json').write_text(json.dumps({'delivery': record,
    'panel': snapshot, 'runtime_multi_hop_verified': False,
    'external_endpoint_verified': False}, indent=2, sort_keys=True))
print(json.dumps({'status': 'PASS', 'delivery': record,
                  'runtime_multi_hop_verified': False}, indent=2))
print('TOTAL 1 PASS 1 FAIL 0')
