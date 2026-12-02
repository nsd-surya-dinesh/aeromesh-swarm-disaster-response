#!/usr/bin/env python3
"""Offline centralized panel state/control tests. No UI runtime claim."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from control_panel import ControlPanel, PHYSICAL_SAFETY
from mesh_transport import MeshTransport

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_panel_offline_20261126_r2_blocker_closure')
OUT.mkdir(parents=True, exist_ok=True)
journal = OUT / 'panel_journal.jsonl'
journal.unlink(missing_ok=True)
panel = ControlPanel({'uav1': (0, 0), 'uav2': (90, 0), 'GCS': (180, 0)}, str(journal))

for method in (panel.fail_uav, panel.recover_uav, panel.set_relay):
    try:
        method('GCS')
    except ValueError:
        pass
    else:
        raise AssertionError('GCS accepted as UAV')

panel.update_telemetry(1, gps={'fix_type': 6}, battery=0.9, state='SURVEY',
                       position=(0, 0), timestamp=time.time())
panel.update_telemetry(2, gps={'fix_type': 6}, battery=0.8, state='SURVEY',
                       position=(90, 0), timestamp=time.time() - 60)
panel.record_detection({'event_id': 'obs-1', 'roi_id': 'roi_8', 'aruco_id': 8})
panel.record_assignment({'task_id': 'roi_8', 'uav_id': 1, 'accepted': True})
panel.record_reassignment({'task_id': 'roi_8', 'from_uav': 1, 'to_uav': 2,
                           'observation_event_ids': ['obs-1']})
panel.update_mission('RUNNING', {'total': 1, 'completed': 0})
panel.record_hop({'packet_id': 'pkt-1', 'sender': 'uav1', 'receiver': 'uav2',
                  'hop_distance_m': 90.0, 'status': 'FORWARDED',
                  'measurement_class': 'SIMULATOR_MODEL'})
panel.record_delivery({'packet_id': 'pkt-1', 'direct_ack_correlated': True,
                       'localhost_gcs_verified': True,
                       'external_delivery_verified': False})
panel.record_delivery({'packet_id': 'pkt-2', 'direct_ack_correlated': False,
                       'localhost_gcs_verified': False,
                       'external_delivery_verified': False})
panel.record_gcs_receipt({'packet_id': 'pkt-1', 'transfer_id': 'pkt-1', 'observation_id': 'obs-1',
                          'payload_sha256_computed': 'a' * 64,
                          'image_sha256_computed': 'b' * 64,
                          'payload_valid': True, 'image_valid': True})
panel.record_gcs_ack({'ack_id': 'pkt-1', 'packet_id': 'pkt-1', 'transfer_id': 'pkt-1',
                      'observation_id': 'obs-1', 'state': 'RECEIVED_BY_GCS',
                      'payload_sha256': 'a' * 64, 'image_sha256': 'b' * 64,
                      'image_valid': True})
panel.record_gcs_receipt({'packet_id': 'pkt-2', 'transfer_id': 'pkt-2', 'observation_id': 'obs-2',
                          'payload_sha256_computed': 'c' * 64,
                          'image_sha256_computed': 'd' * 64,
                          'payload_valid': True, 'image_valid': True})
panel.record_gcs_ack({'ack_id': 'pkt-2', 'packet_id': 'pkt-2', 'transfer_id': 'pkt-2',
                      'observation_id': 'wrong-observation', 'state': 'RECEIVED_BY_GCS',
                      'payload_sha256': 'c' * 64, 'image_sha256': 'd' * 64,
                      'image_valid': True})
panel.set_latency({'packet_id': 'pkt-1', 'within_10s': True})
panel.set_ber(0.2)
panel.set_link_disturbance('uav1', 'uav2', 0.1, 'OFFLINE_FIXTURE', timestamp=time.time())
panel.record_transfer_progress({'packet_id': 'pkt-1', 'received': 29, 'expected': 29,
                                'status': 'COMPLETE', 'source': 'GCS_RECEIVER',
                                'measurement_class': 'LOCALHOST_GCS'})
panel.record_delivery_metrics({'numerator': 1, 'denominator': 1, 'pdr': 1.0})
panel.set_latency_summary({'sample_count': 1, 'sufficient_samples': False,
                           'p50_s': None, 'p95_s': None, 'max_s': None})
panel.update_mission_engine('RUNNING', {'total': 1, 'completed': 0})
panel.record_battery_assessment(1, {'status': 'ASSESSED', 'reserve_assumed': False,
                                    'official_reserve_claimed': False})
panel.fail_uav('uav2')
mesh = MeshTransport({'uav1': (0, 0), 'uav2': (90, 0), 'GCS': (180, 0)})
panel.apply_to(mesh)
assert 'uav2' not in mesh.nodes and mesh.ber == 0.2
assert mesh.link_drop_probabilities[('uav1', 'uav2')] == 0.1
panel.recover_uav('uav2')
panel.apply_to(mesh)
assert 'uav2' in mesh.nodes and panel.roles['uav2'] == 'SURVEYOR'

snapshot = panel.snapshot()
assert snapshot['physical_safety'] == PHYSICAL_SAFETY
assert snapshot['max_hop_m'] == 100.0 and snapshot['max_endurance_s'] == 1200.0
assert snapshot['telemetry']['1']['battery'] == 0.9
assert snapshot['derived']['telemetry_status']['1'] == 'FRESH'
assert snapshot['derived']['telemetry_status']['2'] == 'STALE'
assert snapshot['detections'][0]['event_id'] == 'obs-1'
assert snapshot['assignments'][0]['task_id'] == 'roi_8'
assert snapshot['reassignments'][0]['to_uav'] == 2
assert snapshot['relay_topology'][0]['hop_distance_m'] == 90.0
assert snapshot['gcs_receipts']['pkt-1']['image_valid'] is True
assert snapshot['gcs_acks']['pkt-1']['ack_id'] == 'pkt-1'
assert snapshot['derived']['receipt_ack_correlation']['pkt-1'] == 'CORRELATED'
assert snapshot['derived']['receipt_ack_correlation']['pkt-2'] == 'NOT_CORRELATED'
assert snapshot['derived']['external_state'] == 'LOCALHOST_GCS'
assert snapshot['derived']['mesh_classification'] == 'SIMULATOR_MODEL'
assert snapshot['derived']['runtime_multi_hop_verified'] is False
assert snapshot['latency_by_packet']['pkt-1']['within_10s'] is True
assert snapshot['transfer_progress']['pkt-1']['status'] == 'COMPLETE'
assert snapshot['delivery_metrics']['pdr'] == 1.0
assert snapshot['latency_summary']['sufficient_samples'] is False
assert snapshot['mission_engine']['task_execution_verified'] is False
assert snapshot['battery_assessments']['1']['official_reserve_claimed'] is False
assert snapshot['provenance']['delivery']['measurement_class'] == 'UNKNOWN'
assert snapshot['freshness']['delivery'] == 'FRESH'
assert snapshot['policy_provenance']['max_endurance_s']['value'] == 1200.0
panel.update_telemetry(3, timestamp=time.time() + 10)
assert panel.snapshot()['derived']['telemetry_status']['3'] != 'FRESH'
panel.provenance['delivery']['ingested_at'] = time.time() - 60
assert panel.snapshot()['derived']['external_state'] == 'NOT_VERIFIED'
snapshot = panel.snapshot()
html = panel.to_html()
assert 'SS MEITY Mission State' in html and 'physical_safety' in html
(OUT / 'snapshot.json').write_text(json.dumps(snapshot, indent=2, sort_keys=True))
(OUT / 'panel.html').write_text(html)
print(json.dumps({'status': 'PASS', 'snapshot_fields': sorted(snapshot),
                  'runtime_ui_verified': False}, indent=2))
print('TOTAL 1 PASS 1 FAIL 0')
