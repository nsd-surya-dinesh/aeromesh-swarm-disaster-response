#!/usr/bin/env python3
"""Pure delivery latency/PDR calculations with explicit clock domains."""
from __future__ import annotations

import math
import time

from clock_sync import ClockSyncEvidence


def _clock_domain(clock_source, clock_domain):
    if clock_domain is not None:
        if not isinstance(clock_domain, str) or not clock_domain:
            raise ValueError("clock_domain must be a non-empty string")
        return clock_domain
    if isinstance(clock_source, str):
        if clock_source.startswith("WALL_TIME"):
            return "WALL_TIME"
        if clock_source.startswith("MONOTONIC") or clock_source.startswith("FIXTURE_MONOTONIC"):
            return "MONOTONIC"
        if clock_source.startswith("SIMULATION_TIME"):
            return "SIMULATION_TIME"
    return None


def latency_measurement(detection_timestamp: float, packet_created_timestamp: float,
                        gcs_receipt_timestamp: float, ack_timestamp: float,
                        hop_timestamps: list[float] | None = None,
                        clock_source: str = "UNSPECIFIED",
                        reassembly_timestamp: float | None = None,
                        validation_timestamp: float | None = None,
                        receipt_valid: bool = True, expired: bool = False,
                        queue_timestamp: float | None = None,
                        first_send_timestamp: float | None = None,
                        hop_events: list[dict] | None = None,
                        sender_correlated_timestamp: float | None = None,
                        clock_domain: str | None = None,
                        endpoint_class: str | None = None,
                        measurement_class: str = "OFFLINE_TEST",
                        clock_synchronized: bool | None = None,
                        packet_id: str | None = None,
                        clock_evidence: ClockSyncEvidence | dict | None = None,
                        measurement_time: float | None = None) -> dict:
    """Measure one delivery without inventing missing stage timestamps.

    SLA end is the independent GCS verified receipt, never ACK or sender
    correlation. External wall-clock measurements require explicit
    synchronization evidence; loopback timestamps share the host clock.
    """
    domain = _clock_domain(clock_source, clock_domain)
    hops = list(hop_timestamps or [])
    events = list(hop_events or [])
    ordered = [("detection", detection_timestamp),
               ("queue", queue_timestamp),
               ("packet_created", packet_created_timestamp),
               ("first_send", first_send_timestamp)]
    per_hop = []
    forwarding = []
    for index, event in enumerate(events):
        stamps = [event.get("sent_at"), event.get("received_at"), event.get("forwarded_at")]
        if not all(isinstance(s, (int, float)) and math.isfinite(float(s)) for s in stamps):
            raise ValueError("hop events require finite sent/received/forwarded timestamps")
        if not stamps[0] <= stamps[1] <= stamps[2]:
            raise ValueError("hop timestamps are not ordered")
        ordered.extend([("hop_%d_sent" % index, stamps[0]),
                        ("hop_%d_received" % index, stamps[1]),
                        ("hop_%d_forwarded" % index, stamps[2])])
        per_hop.append(stamps[1] - stamps[0])
        forwarding.append(stamps[2] - stamps[1])
    for stamp in hops:
        ordered.append(("legacy_hop", stamp))
    ordered.extend([("reassembly", reassembly_timestamp),
                    ("validation", validation_timestamp),
                    ("gcs_receipt", gcs_receipt_timestamp),
                    ("ack", ack_timestamp),
                    ("sender_correlated", sender_correlated_timestamp)])
    present = [(name, float(value)) for name, value in ordered if value is not None]
    if not all(math.isfinite(value) for _, value in present):
        raise ValueError("all timestamps must be finite numbers")
    if any(present[i][1] > present[i + 1][1] for i in range(len(present) - 1)):
        raise ValueError("timestamps are not monotonic in the supplied sequence")
    clock_errors = []
    receipt_errors = []
    evidence_obj = None
    if isinstance(clock_evidence, dict):
        try:
            evidence_obj = ClockSyncEvidence.from_dict(clock_evidence)
        except ValueError as exc:
            clock_errors.append("CLOCK_EVIDENCE_INVALID:%s" % exc)
    elif isinstance(clock_evidence, ClockSyncEvidence):
        evidence_obj = clock_evidence
    elif clock_evidence is not None:
        clock_errors.append("CLOCK_EVIDENCE_INVALID_TYPE")
    if endpoint_class == "EXTERNAL_GCS":
        if measurement_class != "EXTERNAL_RECEIPT_VERIFIED":
            receipt_errors.append("INDEPENDENT_RECEIVER_JOURNAL_REQUIRED")
        if evidence_obj is None:
            synchronized_ok = False
            clock_errors.append("CLOCK_EVIDENCE_MISSING")
        else:
            if evidence_obj.uav_resolution_s <= 0 or evidence_obj.gcs_resolution_s <= 0:
                clock_errors.append("CLOCK_TIMESTAMP_RESOLUTION_REQUIRED")
            clock_errors.extend(evidence_obj.validate(
                now=measurement_time if measurement_time is not None else time.time()))
            synchronized_ok = not clock_errors
    else:
        synchronized_ok = True
    evaluable = bool(domain and receipt_valid and not expired and synchronized_ok
                     and not receipt_errors)
    raw_latency = gcs_receipt_timestamp - detection_timestamp
    corrected_latency = (raw_latency - evidence_obj.offset_s
                         if evaluable and evidence_obj is not None else None)
    uncertainty = evidence_obj.latency_uncertainty_s() if evidence_obj is not None else None
    upper_bound = (corrected_latency + uncertainty
                   if corrected_latency is not None and uncertainty is not None else None)
    complete = all(value is not None for value in (
        detection_timestamp, queue_timestamp, first_send_timestamp,
        gcs_receipt_timestamp, ack_timestamp))
    return {
        "packet_id": packet_id,
        "clock_source": clock_source,
        "clock_domain": domain,
        "clock_synchronized": synchronized_ok,
        "clock_evidence_id": evidence_obj.evidence_id if evidence_obj else None,
        "clock_validation_errors": clock_errors,
        "receipt_validation_errors": receipt_errors,
        "endpoint_class": endpoint_class,
        "measurement_class": measurement_class,
        "sla_evaluable": evaluable,
        "measurement_complete": complete,
        "receipt_valid": bool(receipt_valid),
        "expired": bool(expired),
        "detection_timestamp": detection_timestamp,
        "queue_timestamp": queue_timestamp,
        "packet_created_timestamp": packet_created_timestamp,
        "first_send_timestamp": first_send_timestamp,
        "hop_timestamps": hops,
        "hop_events": events,
        "per_hop_latency_s": per_hop or [hops[i] - hops[i - 1]
                                          for i in range(1, len(hops))],
        "forwarding_delay_s": forwarding,
        "reassembly_timestamp": reassembly_timestamp,
        "validation_timestamp": validation_timestamp,
        "gcs_receipt_timestamp": gcs_receipt_timestamp,
        "ack_timestamp": ack_timestamp,
        "sender_correlated_timestamp": sender_correlated_timestamp,
        "detection_to_queue_s": (queue_timestamp - detection_timestamp
                                 if queue_timestamp is not None else None),
        "queue_delay_s": (first_send_timestamp - queue_timestamp
                          if queue_timestamp is not None and first_send_timestamp is not None
                          else None),
        "detection_to_first_send_s": (first_send_timestamp - detection_timestamp
                                      if first_send_timestamp is not None else None),
        "first_send_to_first_hop_s": (
            events[0]["sent_at"] - first_send_timestamp
            if events and first_send_timestamp is not None else None),
        "detection_to_reassembly_s": (reassembly_timestamp - detection_timestamp
                                      if reassembly_timestamp is not None else None),
        "reassembly_duration_s": None,
        "reassembly_duration_status": "START_TIMESTAMP_NOT_AVAILABLE",
        "integrity_validation_duration_s": (validation_timestamp - reassembly_timestamp
                                             if reassembly_timestamp is not None
                                             and validation_timestamp is not None else None),
        "validation_duration_s": (validation_timestamp - reassembly_timestamp
                                  if reassembly_timestamp is not None
                                  and validation_timestamp is not None else None),
        "post_validation_to_receipt_s": (gcs_receipt_timestamp - validation_timestamp
                                         if validation_timestamp is not None else None),
        "detection_to_validation_s": (validation_timestamp - detection_timestamp
                                      if validation_timestamp is not None else None),
        "raw_detection_to_gcs_receipt_s": raw_latency,
        "detection_to_gcs_receipt_s": corrected_latency if corrected_latency is not None else raw_latency,
        "clock_offset_s": evidence_obj.offset_s if evidence_obj else None,
        "latency_uncertainty_s": uncertainty,
        "latency_upper_bound_s": upper_bound,
        "receipt_to_ack_s": ack_timestamp - gcs_receipt_timestamp,
        "detection_to_ack_s": ack_timestamp - detection_timestamp,
        "detection_to_sender_correlation_s": (
            sender_correlated_timestamp - detection_timestamp
            if sender_correlated_timestamp is not None else None),
        "deadline_s": 10.0,
        "point_within_10s": raw_latency <= 10.0 if evaluable else None,
        "within_10s": (upper_bound if upper_bound is not None else raw_latency) <= 10.0
                      if evaluable else None,
    }


def packet_delivery_ratio(packets_sent: int, gcs_receipts: int,
                          duplicate_receipts: int = 0) -> dict:
    """PDR = unique valid GCS receipts / packets sent."""
    if (not all(isinstance(v, int) for v in (packets_sent, gcs_receipts, duplicate_receipts))
            or packets_sent < 0 or gcs_receipts < 0 or duplicate_receipts < 0):
        raise ValueError("counts must be non-negative integers")
    if duplicate_receipts > gcs_receipts:
        raise ValueError("duplicate receipts cannot exceed total receipts")
    unique_receipts = gcs_receipts - duplicate_receipts
    if unique_receipts > packets_sent:
        raise ValueError("unique receipts cannot exceed packets sent")
    return {
        "formula": "unique_valid_gcs_receipts / packets_sent",
        "numerator": unique_receipts, "denominator": packets_sent,
        "packets_sent": packets_sent,
        "gcs_receipts": gcs_receipts,
        "duplicate_receipts": duplicate_receipts,
        "unique_valid_receipts": unique_receipts,
        "pdr": unique_receipts / packets_sent if packets_sent else None,
    }


def packet_delivery_ratio_from_events(packet_ids_sent: list[str],
                                      receipts: list[dict],
                                      now: float | None = None,
                                      clock_source: str = "WALL_TIME",
                                      cohort_closed: bool = True) -> dict:
    """Identity-based PDR over a declared logical-packet cohort."""
    if not all(isinstance(pid, str) and pid for pid in packet_ids_sent):
        raise ValueError("packet IDs must be non-empty strings")
    if now is not None and not math.isfinite(float(now)):
        raise ValueError("now must be finite")
    sent = set(packet_ids_sent)
    valid = set()
    duplicates = 0
    invalid = 0
    expired = 0
    for receipt in receipts:
        if not isinstance(receipt, dict):
            invalid += 1
            continue
        pid = receipt.get("packet_id")
        if pid not in sent:
            invalid += 1
            continue
        if receipt.get("payload_valid") is not True or receipt.get("image_valid") is not True:
            invalid += 1
            continue
        receipt_domain = receipt.get("clock_source")
        if receipt_domain is not None and receipt_domain != clock_source:
            invalid += 1
            continue
        expires = receipt.get("expires_time")
        if expires is None:
            invalid += 1
            continue
        try:
            expires = float(expires)
        except (TypeError, ValueError):
            invalid += 1
            continue
        if not math.isfinite(expires):
            invalid += 1
            continue
        if now is not None and float(now) >= expires:
            expired += 1
            continue
        if pid in valid:
            duplicates += 1
        else:
            valid.add(pid)
    numerator, denominator = len(valid), len(sent)
    missing = denominator - numerator
    return {
        "formula": "unique_valid_unexpired_receipts_for_sent_packet_ids / unique_sent_packet_ids",
        "clock_source": clock_source,
        "cohort_closed": bool(cohort_closed),
        "numerator": numerator, "denominator": denominator,
        "packets_sent": denominator,
        "receipt_records": len(receipts),
        "unique_valid_receipts": numerator,
        "duplicate_receipts": duplicates,
        "invalid_receipts": invalid,
        "expired_receipts": expired,
        "lost": missing if cohort_closed else None,
        "pending": missing if not cohort_closed else 0,
        "pdr": numerator / denominator if denominator else None,
    }


def aggregate_delivery_metrics(packet_ids_sent: list[str], receipts: list[dict],
                               transport_events: list[dict] | None = None,
                               now: float | None = None,
                               clock_source: str = "WALL_TIME",
                               cohort_closed: bool = True) -> dict:
    """Combine identity PDR with retry/loss/duplicate/expiry counters."""
    pdr = packet_delivery_ratio_from_events(packet_ids_sent, receipts, now=now,
                                            clock_source=clock_source,
                                            cohort_closed=cohort_closed)
    attempts = {}
    link_attempts = 0
    link_drops = 0
    terminal = set()
    integrity_failures = 0
    for event in transport_events or []:
        if not isinstance(event, dict):
            continue
        pid = event.get("packet_id")
        if pid:
            try:
                attempt = int(event.get("attempt", 1))
            except (TypeError, ValueError):
                attempt = 1
            attempts[pid] = max(attempts.get(pid, 0), attempt)
        status = event.get("status")
        if status in ("LINK_DROP", "LINK_ATTEMPT"):
            link_attempts += 1
        if status == "LINK_DROP":
            link_drops += 1
        if status in ("RETRY_EXHAUSTED", "PACKET_EXPIRED", "NO_ROUTE",
                      "INTEGRITY_FAILED", "CORRUPT_IMAGE", "CORRUPT_PAYLOAD"):
            terminal.add(pid)
        if status in ("INTEGRITY_FAILED", "CORRUPT_IMAGE", "CORRUPT_PAYLOAD",
                      "CORRUPT_CHUNK", "CONFLICT"):
            integrity_failures += 1
    retries = sum(max(0, value - 1) for value in attempts.values())
    return {**pdr, "retry_attempts": retries,
            "link_attempts": link_attempts, "link_drops": link_drops,
            "terminal_failures": len(terminal - {None}),
            "integrity_failures": integrity_failures,
            "offered_packets": pdr["denominator"],
            "delivered_packets": pdr["numerator"]}


def latency_summary(measurements: list[dict], min_samples: int = 20,
                    clock_domain: str = "WALL_TIME") -> dict:
    """Nearest-rank latency summary over unique valid logical packets."""
    if not isinstance(min_samples, int) or min_samples <= 0:
        raise ValueError("min_samples must be a positive integer")
    by_packet = {}
    excluded = 0
    for item in measurements:
        if not isinstance(item, dict):
            excluded += 1
            continue
        value = item.get("detection_to_gcs_receipt_s")
        pid = item.get("packet_id")
        if (item.get("sla_evaluable") is not True
                or item.get("clock_domain") != clock_domain
                or not isinstance(value, (int, float)) or not math.isfinite(value)
                or value < 0 or not isinstance(pid, str) or not pid or pid in by_packet):
            excluded += 1
            continue
        by_packet[pid] = float(value)
    values = sorted(by_packet.values())
    count = len(values)
    sufficient = count >= min_samples
    if sufficient:
        def percentile(p):
            return values[max(0, math.ceil(p / 100.0 * count) - 1)]
        p50, p95, maximum = percentile(50), percentile(95), values[-1]
    else:
        p50 = p95 = maximum = None
    return {"clock_domain": clock_domain, "sample_count": count,
            "min_samples": min_samples, "sufficient_samples": sufficient,
            "excluded_count": excluded, "percentile_method": "NEAREST_RANK",
            "p50_s": p50, "p95_s": p95, "max_s": maximum}


def validate_hops(hop_events: list[dict], max_hop_m: float = 100.0) -> dict:
    if not isinstance(max_hop_m, (int, float)) or not math.isfinite(max_hop_m) or max_hop_m < 0:
        raise ValueError("max_hop_m must be finite and non-negative")
    if max_hop_m > 100.0:
        raise ValueError("max_hop_m cannot exceed 100 m")
    distances = [float(e["hop_distance_m"]) for e in hop_events]
    if any(not math.isfinite(d) or d < 0 for d in distances):
        raise ValueError("hop distances must be finite and non-negative")
    continuity_ok = all(hop_events[i].get("receiver") == hop_events[i + 1].get("sender")
                        for i in range(len(hop_events) - 1))
    timestamps_ok = True
    cross_hop_ok = True
    previous_forwarded = None
    clock_sources = set()
    for event in hop_events:
        stamps = [event.get("sent_at"), event.get("received_at"), event.get("forwarded_at")]
        clock_sources.add(str(event.get("clock_source", "UNKNOWN")))
        if all(s is None for s in stamps):
            continue
        if not all(isinstance(s, (int, float)) and math.isfinite(float(s)) for s in stamps):
            timestamps_ok = False
            break
        if not stamps[0] <= stamps[1] <= stamps[2]:
            timestamps_ok = False
            break
        if previous_forwarded is not None and stamps[0] < previous_forwarded:
            cross_hop_ok = False
        previous_forwarded = stamps[2]
    return {
        "hop_count": len(distances),
        "distances_m": distances,
        "max_hop_m": max_hop_m,
        "all_hops_within_limit": all(d <= max_hop_m for d in distances),
        "sender_receiver_continuity": continuity_ok,
        "timestamps_ordered": timestamps_ok,
        "cross_hop_timestamps_ordered": cross_hop_ok,
        "common_clock_source": len(clock_sources) <= 1,
        "clock_sources": sorted(clock_sources),
        "measurement_classes": sorted({str(e.get("measurement_class", "UNKNOWN"))
                                       for e in hop_events}),
    }
