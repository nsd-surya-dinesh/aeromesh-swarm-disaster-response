#!/usr/bin/env python3
"""SS-owned offline GCS trust/delivery closure validator.

This module does NOT open a socket, contact an endpoint, execute the verifier,
generate a certificate/key/ACK/timestamp, or treat localhost as an external GCS.
It delegates every substantive check to the existing components and adds only
SS-owned configuration/correlation/acceptance gating so that missing operator
inputs stay fail-closed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import r1_gcs_preflight as preflight
import r1_gcs_four_uav_integration as four
import delivery_evidence as evidence
import delivery_metrics as metrics
from clock_sync import ClockSyncEvidence

OPTIN_ENV = 'SS_GCS_TRUST_DELIVERY_CLOSURE_ENABLED'
CLASSIFICATION = 'SS_GCS_TRUST_DELIVERY_OFFLINE_CLOSURE'
EXTERNAL_ENDPOINT_CLASS = 'EXTERNAL_GCS'
EXTERNAL_MEASUREMENT_CLASS = 'EXTERNAL_RECEIPT_VERIFIED'
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
REQUIRED_ARCHIVE_FILES = ('bag/metadata.yaml', 'SHA256SUMS', 'run_info.json')
VERIFIER_ARGS = ('--anchor-key-file', '--trust-root-id')

OWNER_MAP = {
    'SS_GCS_HOST': ('Network/GCS operator', 'plain'),
    'SS_GCS_PORT': ('Network/GCS operator', 'plain'),
    'SS_GCS_DESTINATION_ID': ('Organizer/GCS operator', 'plain'),
    'SS_GCS_RECEIVER_ID': ('Independent receiver operator', 'plain'),
    'SS_GCS_EVIDENCE_JOURNAL': ('GCS operator', 'plain path'),
    'SS_GCS_ANCHOR_TRUST_ROOT_ID': ('Independent verifier', 'plain identifier'),
    'SS_GCS_ANCHOR_ATTESTATION_PATH': ('Independent verifier', 'secure file path only'),
    'SS_GCS_ANCHOR_KEY_FILE': ('Independent verifier', 'secure file path only; never paste value'),
    'SS_GCS_VERIFIER_ID': ('Independent verifier', 'plain identity'),
    'SS_GCS_VERIFIER_PROCEDURE_REF': ('Independent verifier', 'document reference'),
    'SS_GCS_TRUST_POLICY_JSON_OR_PATH': ('Trust operator', 'file path or inline policy; no secret values'),
    'SS_GCS_CLOCK_EVIDENCE_JSON_OR_PATH': ('Timing operator', 'measured evidence + raw sample hashes'),
}


class ClosureError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ClosureError('non-finite ' + label) from exc
    if not math.isfinite(out):
        raise ClosureError('non-finite ' + label)
    return out


def _digest(value: Any, label: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in value)):
        raise ClosureError('invalid ' + label)
    return value.lower()


def _placeholder(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip() or value.strip().upper() in PLACEHOLDERS


def audit_missing_config(env: dict | None = None) -> dict:
    """Report exact missing fields; never print credential values."""
    source = dict(os.environ if env is None else env)
    result = preflight.validate_gcs_preflight(env=source, check_files=False)
    missing = list(result.get('missing', []))
    checklist = [
        {'field': field, 'owner': OWNER_MAP.get(field, ('GCS operator', 'plain'))[0],
         'secure_handling': OWNER_MAP.get(field, ('GCS operator', 'plain'))[1]}
        for field in missing
    ]
    return {
        'classification': CLASSIFICATION, 'status': result['status'],
        'endpoint_class': result['endpoint_class'], 'config_hash': result['config_hash'],
        'missing_fields': missing, 'errors': result['errors'],
        'operator_input_checklist': checklist, 'secret_values_exposed': False,
    }


def validate_four_uav_correlation(records: list[dict], *, run_id: str,
                                  now_wall: float, window_s: float = 1200.0) -> dict:
    """Validate per-UAV identity, event correlation and source-port mapping."""
    if not isinstance(records, list) or not records:
        raise ClosureError('correlation records missing')
    if _placeholder(run_id):
        raise ClosureError('run_id required')
    low, high = _finite(now_wall, 'now_wall') - window_s, _finite(now_wall, 'now_wall') + 60.0
    seen_events: set[str] = set()
    seen_sysids: set[int] = set()
    loopback = False
    for record in records:
        if not isinstance(record, dict):
            raise ClosureError('correlation record not an object')
        sid = int(record.get('sysid', -1))
        if sid not in four.EXPECTED_PORTS:
            raise ClosureError('unknown SYSID in correlation record')
        if sid in seen_sysids:
            raise ClosureError('duplicate SYSID in correlation record')
        seen_sysids.add(sid)
        port = int(record.get('source_port', -1))
        if port != four.EXPECTED_PORTS[sid]:
            raise ClosureError('SYSID/port mapping mismatch')
        event_id = record.get('event_id')
        if _placeholder(event_id) or event_id in seen_events:
            raise ClosureError('duplicate or missing event_id')
        seen_events.add(event_id)
        wall = _finite(record.get('capture_wall_time'), 'capture wall time')
        if not low <= wall <= high:
            raise ClosureError('capture wall time outside run window')
        _digest(record.get('receipt_sha256'), 'receipt sha256')
        endpoint = str(record.get('gcs_endpoint', ''))
        if endpoint.startswith('127.0.0.1:') or endpoint.startswith('localhost:'):
            loopback = True
    if seen_sysids != {1, 2, 3, 4}:
        raise ClosureError('four UAV identities required')
    return {
        'status': 'CONTRACT_VALID', 'sysids': sorted(seen_sysids),
        'event_count': len(seen_events), 'endpoint_class':
            'LOCALHOST_TESTED' if loopback else EXTERNAL_ENDPOINT_CLASS,
        'external_delivery_proven': False, 'ground_truth_read': False,
    }


def validate_clock_evidence(clock_data: dict, *, now: float | None = None,
                            require_four_timestamp: bool = True) -> dict:
    """Validate measured clock evidence; no timestamp is created here."""
    if not isinstance(clock_data, dict):
        raise ClosureError('clock evidence missing')
    clock = ClockSyncEvidence.from_dict(clock_data)
    errors = clock.validate(now=now)
    if _placeholder(clock.source) or _placeholder(clock.verifier):
        errors.append('CLOCK_PROVENANCE_PLACEHOLDER')
    if require_four_timestamp and clock.method != 'FOUR_TIMESTAMP':
        errors.append('FOUR_TIMESTAMP_METHOD_REQUIRED')
    if not clock.raw_samples_sha256:
        errors.append('CLOCK_RAW_SAMPLES_HASH_MISSING')
    return {
        'status': 'VALID' if not errors else 'INVALID',
        'evidence_id': clock.evidence_id, 'method': clock.method,
        'sample_count': clock.sample_count,
        'raw_samples_sha256': clock.raw_samples_sha256,
        'uncertainty_s': clock.uncertainty_s, 'errors': errors,
    }


def validate_receiver_contract(*, sender_result: dict, receiver_record: dict,
                               journal_path: Path | None = None,
                               require_external: bool = True) -> dict:
    """Delegate ACK/journal verification; block loopback as external proof."""
    endpoint = str((sender_result or {}).get('endpoint_class', ''))
    if require_external and endpoint != EXTERNAL_ENDPOINT_CLASS:
        return {'status': 'BLOCKED', 'reason': 'EXTERNAL_ENDPOINT_REQUIRED',
                'external_delivery_verified': False}
    chain = None
    if journal_path is not None:
        journal = evidence.TamperEvidentJournal(str(journal_path))
        result = journal.verify(require_chain=True)
        if result['integrity'] != 'VERIFIED':
            return {'status': 'INVALID', 'reason': 'JOURNAL_CHAIN_NOT_VERIFIED',
                    'external_delivery_verified': False}
        chain = result
    try:
        receipt = evidence.verify_external_receipt(sender_result, receiver_record)
    except Exception as exc:
        return {'status': 'BLOCKED', 'reason': type(exc).__name__,
                'external_delivery_verified': False}
    return {'status': 'VALID', 'receipt': receipt, 'journal': chain,
            'external_delivery_verified': False}


def validate_sla_measurements(measurements: list[dict], *,
                              require_mission_acceptance: bool = True) -> dict:
    """Validate SLA logic from existing measurements; never invent a sample."""
    if not isinstance(measurements, list) or not measurements:
        raise ClosureError('delivery measurements missing')
    errors = []
    for item in measurements:
        if not isinstance(item, dict):
            errors.append('measurement_not_object')
            continue
        if item.get('sla_evaluable') is not True:
            errors.append('measurement_not_evaluable')
        if item.get('within_10s') is not True:
            errors.append('SLA_10S_EXCEEDED')
        if item.get('clock_domain') != 'WALL_TIME':
            errors.append('clock_domain_not_wall_time')
        if require_mission_acceptance and item.get('endpoint_class') != EXTERNAL_ENDPOINT_CLASS:
            errors.append('external_endpoint_not_verified')
        if require_mission_acceptance and item.get('measurement_class') != EXTERNAL_MEASUREMENT_CLASS:
            errors.append('measurement_class_not_external_receipt_verified')
        if item.get('clock_synchronized') is not True:
            errors.append('clock_not_synchronized')
        if item.get('receipt_valid') is False or item.get('expired') is True:
            errors.append('receipt_invalid_or_expired')
    summary = metrics.latency_summary(measurements, min_samples=20)
    if not summary['sufficient_samples']:
        errors.append('INSUFFICIENT_SLA_SAMPLES')
    if summary.get('max_s') is not None and summary['max_s'] > 10.0:
        errors.append('SLA_10S_EXCEEDED')
    return {'status': 'VALID' if not errors else 'INVALID',
            'errors': sorted(set(errors)), 'summary': summary}


def validate_archive_and_verifier(archive_dir: Path, env: dict | None = None, *,
                                  require_verifier: bool = True) -> dict:
    """Check archive files/hashes and preserve verifier arguments (no execution)."""
    root = Path(archive_dir)
    errors = []
    for rel in REQUIRED_ARCHIVE_FILES:
        if not (root / rel).is_file():
            errors.append('MISSING_' + rel.replace('/', '_').upper())
    if not errors:
        try:
            info = json.loads((root / 'run_info.json').read_text(encoding='utf-8'))
        except (ValueError, OSError):
            errors.append('RUN_INFO_INVALID')
            info = {}
        if not info.get('ended_utc'):
            errors.append('ARCHIVE_NOT_CLOSED')
        fleet = info.get('fleet') or info.get('vehicles') or []
        sysids = set()
        for vehicle in fleet:
            try:
                sysids.add(int(vehicle.get('sysid', -1)))
            except (TypeError, ValueError):
                continue
        if sysids != {1, 2, 3, 4}:
            errors.append('ARCHIVE_FLEET_IDENTITY_INCOMPLETE')
        sums = (root / 'SHA256SUMS').read_text(encoding='utf-8').splitlines()
        checked = 0
        for line in sums:
            if not line.strip():
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                errors.append('SHA256SUMS_MALFORMED')
                continue
            digest, relpath = parts[0], parts[1].lstrip('*')
            target = root / relpath
            if not target.is_file():
                errors.append('SHA256SUMS_TARGET_MISSING')
                continue
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest.lower():
                errors.append('SHA256SUMS_MISMATCH')
            checked += 1
        if checked == 0:
            errors.append('SHA256SUMS_EMPTY')
    command = None
    if require_verifier:
        try:
            command = preflight.verifier_command_from_env(env=env)
            if not all(arg in command for arg in VERIFIER_ARGS):
                errors.append('VERIFIER_ARGS_MISSING')
        except Exception as exc:
            errors.append(type(exc).__name__)
            command = None
    return {'status': 'VALID' if not errors else 'INVALID',
            'errors': sorted(set(errors)), 'verifier_command': command,
            'verifier_executed': False, 'secret_values_exposed': False}


def operator_input_checklist() -> list[dict]:
    """Secure operator-input checklist; contains no values or credentials."""
    fields = list(OWNER_MAP.items())
    return [
        {'field': field, 'owner': owner, 'secure_handling': handling,
         'status': 'MISSING', 'received_timestamp': None}
        for field, (owner, handling) in fields
    ]
