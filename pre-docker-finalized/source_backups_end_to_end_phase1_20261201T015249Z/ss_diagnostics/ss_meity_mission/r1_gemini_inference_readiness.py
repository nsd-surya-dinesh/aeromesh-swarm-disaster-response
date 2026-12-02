#!/usr/bin/env python3
"""SS-owned Gemini inference readiness gates (offline safe).

This module never reads, prints, hashes or logs the credential value. It only
uses presence/source APIs and delegates model/connectivity to the bounded
`r1_gemini_inference.preflight()`. It validates that an inference record came
from a genuine camera frame with matching hash/identity/timestamp/model and
that no inference result can substitute for ENU, GCS or mission-safety gates.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

import r1_gemini_inference as gemini
import r1_gemini_credentials as credentials

OPTIN_ENV = 'SS_GEMINI_INFERENCE_READINESS_ENABLED'
CLASSIFICATION = 'SS_GEMINI_INFERENCE_READINESS_GATE'
GT_MARKERS = ('ground_truth', 'groundtruth', 'gt_position', 'gt_enu',
              'true_enu', 'true_position', 'organizer_truth', 'target_id')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')


class ReadinessError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ReadinessError('non-finite ' + label) from exc
    if not math.isfinite(out):
        raise ReadinessError('non-finite ' + label)
    return out


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip().upper() in PLACEHOLDERS:
        raise ReadinessError(label + ' missing or placeholder')
    return value


def _reject_ground_truth(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise ReadinessError('input nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in GT_MARKERS):
                raise ReadinessError('ground-truth input rejected: ' + str(key))
            _reject_ground_truth(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_ground_truth(item, depth + 1)
    elif isinstance(obj, str) and any(marker in obj.lower() for marker in GT_MARKERS):
        raise ReadinessError('ground-truth input rejected')


def secure_credential_status() -> dict:
    """Presence and source only; never returns a key value or digest."""
    return {
        'source': credentials.source(), 'present': gemini.credential_present(),
        'value_disclosed': False, 'value_hashed': False, 'value_logged': False,
    }


def bounded_preflight() -> dict:
    """Sanitized connectivity/model result; quota/billing stays NOT_VERIFIED."""
    result = gemini.preflight()
    allowed = ('key_present', 'sdk_version', 'model', 'connectivity',
               'model_available', 'quota_billing', 'error')
    clean = {key: result.get(key) for key in allowed}
    clean['key_value_disclosed'] = False
    return clean


def validate_request(*, mode: str, payload: bytes, original_sha256: str,
                     uav_id: int, event_id: str, session_id: str,
                     width: int | None, height: int | None,
                     frame_capture_wall_time: float, approved_model: str,
                     now_wall: float, window_s: float = 1200.0,
                     context: dict | None = None) -> dict:
    """Validate that inference input is a genuine frame, not truth or fixture."""
    if mode not in (gemini.CV, gemini.RELAY):
        raise ReadinessError('unsupported inference mode')
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise ReadinessError('camera frame payload missing')
    digest = _sha(bytes(payload))
    if (not isinstance(original_sha256, str) or len(original_sha256) != 64
            or digest.lower() != original_sha256.lower()):
        raise ReadinessError('input image hash mismatch')
    try:
        sid = int(uav_id)
    except (TypeError, ValueError) as exc:
        raise ReadinessError('invalid UAV identity') from exc
    if sid not in (1, 2, 3, 4):
        raise ReadinessError('UAV identity outside 1-4')
    _non_placeholder(event_id, 'event_id')
    _non_placeholder(session_id, 'session_id')
    _non_placeholder(approved_model, 'approved model')
    if approved_model != gemini.model_name():
        raise ReadinessError('model identity mismatch')
    if mode == gemini.CV:
        if (not isinstance(width, int) or isinstance(width, bool) or width <= 0
                or not isinstance(height, int) or isinstance(height, bool) or height <= 0):
            raise ReadinessError('image dimensions required')
    wall = _finite(frame_capture_wall_time, 'frame capture time')
    now = _finite(now_wall, 'now_wall')
    if not (now - window_s <= wall <= now + 60.0):
        raise ReadinessError('frame capture time outside run window')
    if context is not None:
        _reject_ground_truth(context)
    if mode == gemini.RELAY:
        try:
            _reject_ground_truth(bytes(payload).decode('utf-8'))
        except UnicodeDecodeError as exc:
            raise ReadinessError('relay payload not UTF-8') from exc
    return {'status': 'VALID', 'mode': mode, 'input_sha256': digest,
            'original_sha256': original_sha256.lower(), 'uav_id': sid,
            'event_id': event_id, 'session_id': session_id, 'model': approved_model,
            'frame_capture_wall_time': wall, 'ground_truth_read': False}


def validate_result(record: dict, *, request: dict, now_wall: float,
                    window_s: float = 1200.0) -> dict:
    """Validate an inference record's provenance; fixtures/failures never pass."""
    if not isinstance(record, dict):
        raise ReadinessError('inference record missing')
    if (record.get('status') != 'INFERENCE_COMPLETED'
            or record.get('classification') != 'GENUINE_GEMINI_INFERENCE'):
        raise ReadinessError('no genuine inference result')
    if record.get('physical_mavlink') is not False:
        raise ReadinessError('physical MAVLink flag invalid')
    output = record.get('output')
    gemini.validate_structured(output, request['mode'])
    _reject_ground_truth(output)
    canonical = json.dumps(output, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if record.get('output_sha256') != _sha(canonical):
        raise ReadinessError('output provenance hash mismatch')
    for key in ('mode', 'uav_id', 'event_id', 'session_id', 'model',
                'original_sha256', 'input_sha256'):
        if record.get(key) != request.get(key):
            raise ReadinessError('inference identity mismatch: ' + key)
    req_wall = _finite(record.get('request_wall_time'), 'request wall time')
    res_wall = _finite(record.get('response_wall_time'), 'response wall time')
    if res_wall < req_wall:
        raise ReadinessError('inference timestamps not ordered')
    now = _finite(now_wall, 'now_wall')
    if not (now - window_s <= req_wall <= now + 60.0):
        raise ReadinessError('inference request outside run window')
    latency = _finite(record.get('latency_s'), 'latency')
    if latency < 0:
        raise ReadinessError('invalid inference latency')
    return {'status': 'VALID', 'output_sha256': record['output_sha256'],
            'model': record['model'], 'mode': record['mode'],
            'ground_truth_read': False}


def assert_no_gate_bypass(inference_status: dict, *, enu_verified: bool,
                          gcs_verified: bool, safety_verified: bool) -> dict:
    """Inference cannot close ENU, GCS or mission-safety gates."""
    if inference_status.get('status') != 'VALID':
        raise ReadinessError('inference not validated')
    verified = bool(enu_verified) and bool(gcs_verified) and bool(safety_verified)
    return {
        'mission_gate_status': 'READY_FOR_SEPARATE_VERIFICATION' if verified else 'BLOCKED',
        'enu_verified': bool(enu_verified), 'gcs_verified': bool(gcs_verified),
        'safety_verified': bool(safety_verified),
        'inference_result_accepted_as_gate': False,
        'runtime_authorization_granted': False,
    }
