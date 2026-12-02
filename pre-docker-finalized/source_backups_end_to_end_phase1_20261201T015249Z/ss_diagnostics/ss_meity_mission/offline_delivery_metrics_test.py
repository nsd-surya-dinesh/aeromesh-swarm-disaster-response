#!/usr/bin/env python3
"""Offline tests for latency/PDR/hop calculations. Timestamps are fixtures."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clock_sync import ClockSyncEvidence
from delivery_metrics import (latency_measurement, packet_delivery_ratio,
                              packet_delivery_ratio_from_events,
                              aggregate_delivery_metrics, latency_summary,
                              validate_hops)

results = []


def check(name, fn):
    try:
        results.append((name, "PASS", fn()))
    except Exception as exc:
        results.append((name, "FAIL", repr(exc)))


def t_latency_pass():
    value = latency_measurement(100.0, 100.08, 108.0, 108.2,
                                hop_timestamps=[100.2, 100.3],
                                reassembly_timestamp=107.5,
                                validation_timestamp=107.8,
                                queue_timestamp=100.05,
                                first_send_timestamp=100.1,
                                sender_correlated_timestamp=108.25,
                                clock_source="FIXTURE_MONOTONIC")
    assert value["within_10s"] and value["detection_to_gcs_receipt_s"] == 8.0
    assert len(value["per_hop_latency_s"]) == 1
    assert abs(value["per_hop_latency_s"][0] - 0.1) < 1e-9
    assert abs(value["detection_to_first_send_s"] - 0.1) < 1e-9
    assert abs(value["queue_delay_s"] - 0.05) < 1e-9
    assert value["detection_to_ack_s"] > value["detection_to_sender_correlation_s"] - 0.1
    assert value["measurement_complete"] is True
    return value


def t_latency_fail():
    value = latency_measurement(100.0, 100.1, 111.0, 111.2,
                                hop_timestamps=[], clock_source="FIXTURE_MONOTONIC")
    assert not value["within_10s"]
    return value


def t_unknown_domain_unevaluable():
    value = latency_measurement(100.0, 100.1, 101.0, 101.1)
    assert value["sla_evaluable"] is False and value["within_10s"] is None
    return value


def t_invalid_or_expired_receipt_unevaluable():
    invalid = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                  clock_source="FIXTURE_MONOTONIC", receipt_valid=False)
    expired = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                  clock_source="FIXTURE_MONOTONIC", expired=True)
    assert invalid["within_10s"] is None and expired["within_10s"] is None
    return {"invalid": invalid["sla_evaluable"], "expired": expired["sla_evaluable"]}


def t_nonmonotonic_rejected():
    try:
        latency_measurement(100.0, 99.0, 101.0, 101.1, hop_timestamps=[])
    except ValueError:
        return {"rejected": True}
    raise AssertionError("non-monotonic timestamps accepted")


def t_pdr_counts():
    value = packet_delivery_ratio(10, 12, duplicate_receipts=2)
    assert value["unique_valid_receipts"] == 10 and value["pdr"] == 1.0
    try:
        packet_delivery_ratio(10, 2, duplicate_receipts=3)
    except ValueError:
        return value
    raise AssertionError("impossible duplicate count accepted")


def t_identity_pdr():
    receipts = [
        {"packet_id": "p1", "payload_valid": True, "image_valid": True, "expires_time": 200},
        {"packet_id": "p1", "payload_valid": True, "image_valid": True, "expires_time": 200},
        {"packet_id": "p2", "payload_valid": True, "image_valid": True, "expires_time": 150},
        {"packet_id": "p3", "payload_valid": False, "image_valid": True, "expires_time": 200},
    ]
    value = packet_delivery_ratio_from_events(["p1", "p2", "p3"], receipts, now=160)
    assert value["packets_sent"] == 3 and value["unique_valid_receipts"] == 1
    assert value["duplicate_receipts"] == 1 and value["expired_receipts"] == 1
    assert value["invalid_receipts"] == 1
    return value


def t_aggregate_counters_and_open_cohort():
    receipts = [{'packet_id': 'p1', 'payload_valid': True, 'image_valid': True,
                 'expires_time': 200, 'clock_source': 'WALL_TIME'}]
    events = [{'packet_id': 'p1', 'attempt': 3, 'status': 'LINK_DROP'},
              {'packet_id': 'p2', 'attempt': 1, 'status': 'RETRY_EXHAUSTED'}]
    value = aggregate_delivery_metrics(['p1', 'p2', 'p3'], receipts, events,
                                       now=160, cohort_closed=False)
    assert value['numerator'] == 1 and value['denominator'] == 3
    assert value['retry_attempts'] == 2 and value['link_drops'] == 1
    assert value['pending'] == 2 and value['lost'] is None
    closed = aggregate_delivery_metrics(['p1', 'p2', 'p3'], receipts, events,
                                        now=160, cohort_closed=True)
    assert closed['lost'] == 2
    return value


def t_external_clock_sync_required():
    value = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                clock_domain='WALL_TIME',
                                endpoint_class='EXTERNAL_GCS',
                                clock_synchronized=False)
    assert value['sla_evaluable'] is False and value['within_10s'] is None
    evidence = ClockSyncEvidence(method='NTP', clock_domain='WALL_TIME',
                                 source='FIXTURE_NTP', measured_at=100.0,
                                 offset_s=0.2, uncertainty_s=0.05,
                                 uav_resolution_s=0.001, gcs_resolution_s=0.001,
                                 evidence_ref='fixture://clock', verifier='TEST')
    ack_only = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                   clock_domain='WALL_TIME',
                                   endpoint_class='EXTERNAL_GCS',
                                   clock_evidence=evidence, measurement_time=100.0)
    assert ack_only['sla_evaluable'] is False
    assert 'INDEPENDENT_RECEIVER_JOURNAL_REQUIRED' in ack_only['receipt_validation_errors']
    synced = latency_measurement(100.0, 100.1, 101.0, 101.1,
                                 clock_domain='WALL_TIME',
                                 endpoint_class='EXTERNAL_GCS',
                                 measurement_class='EXTERNAL_RECEIPT_VERIFIED',
                                 clock_evidence=evidence, measurement_time=100.0)
    assert synced['sla_evaluable'] is True
    assert abs(synced['detection_to_gcs_receipt_s'] - 0.8) < 1e-9
    assert synced['within_10s'] is True
    return {'unsynchronized_unevaluable': True, 'corrected_latency_s': 0.8}


def t_latency_percentiles_guarded():
    samples = [{'packet_id': 'p%d' % i, 'detection_to_gcs_receipt_s': float(i),
                'sla_evaluable': True, 'clock_domain': 'WALL_TIME'}
               for i in range(1, 21)]
    small = latency_summary(samples[:19], min_samples=20)
    assert small['sufficient_samples'] is False and small['p50_s'] is None
    full = latency_summary(samples + [dict(samples[0])], min_samples=20)
    assert full['sample_count'] == 20 and full['excluded_count'] == 1
    assert full['p50_s'] == 10.0 and full['p95_s'] == 19.0 and full['max_s'] == 20.0
    return full


def t_hop_limit_and_continuity():
    events = [
        {"sender": "uav0", "receiver": "uav1", "hop_distance_m": 90.0,
         "sent_at": 1.0, "received_at": 1.1, "forwarded_at": 1.2,
         "measurement_class": "SIMULATOR_MODEL"},
        {"sender": "uav1", "receiver": "GCS", "hop_distance_m": 100.0,
         "sent_at": 1.3, "received_at": 1.4, "forwarded_at": 1.5,
         "measurement_class": "SIMULATOR_MODEL"},
    ]
    value = validate_hops(events)
    assert value["all_hops_within_limit"] and value["sender_receiver_continuity"]
    assert value["timestamps_ordered"]
    over = validate_hops([{"sender": "uav0", "receiver": "GCS", "hop_distance_m": 100.1}])
    assert not over["all_hops_within_limit"]
    return value


for name, fn in [
    ("latency_within_10s", t_latency_pass),
    ("latency_over_10s", t_latency_fail),
    ("unknown_clock_domain", t_unknown_domain_unevaluable),
    ("invalid_expired_receipt", t_invalid_or_expired_receipt_unevaluable),
    ("nonmonotonic_rejected", t_nonmonotonic_rejected),
    ("pdr_explicit_counts", t_pdr_counts),
    ("identity_pdr", t_identity_pdr),
    ("aggregate_counters_open_cohort", t_aggregate_counters_and_open_cohort),
    ("external_clock_sync_required", t_external_clock_sync_required),
    ("latency_percentiles_guarded", t_latency_percentiles_guarded),
    ("hop_100m_limit", t_hop_limit_and_continuity),
]:
    check(name, fn)

out = Path('/home/surya/pushpak_native/final_evidence/ss_delivery_metrics_offline_20261126_r2_blocker_closure.json')
out.write_text(json.dumps([{"name": n, "status": s, "detail": d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print("TOTAL", len(results), "PASS", sum(1 for _, s, _ in results if s == "PASS"),
      "FAIL", sum(1 for _, s, _ in results if s == "FAIL"))
if any(s != "PASS" for _, s, _ in results):
    raise SystemExit(1)
