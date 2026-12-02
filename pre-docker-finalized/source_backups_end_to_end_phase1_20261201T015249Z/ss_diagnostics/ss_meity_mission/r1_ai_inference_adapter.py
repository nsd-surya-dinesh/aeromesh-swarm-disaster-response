#!/usr/bin/env python3
"""SS-owned FAIL-CLOSED AI inference adapter (default disabled).

This module does NOT contain a model and does NOT perform inference by itself.
It is a strict contract wrapper around an EXTERNALLY supplied genuine model
artifact or an approved hosted-model endpoint. It:

  * never invents a model, credential, output or timestamp;
  * never prints or logs a credential;
  * rejects target-id-based classification (the prohibited `target_id % 5`
    fallback and equivalent heuristics);
  * records genuine input/output SHA256, model identity, start/end wall time
    and measured inference latency;
  * fails closed on missing/invalid model, timeout, or inference error;
  * marks offline injected runners as TEST_ONLY_ADAPTER_CONTRACT, never as
    evidence of real AI inference.

Two call modes are supported:
  CV_CLASSIFICATION          -- camera-frame analysis
  RELAY_MESSAGE_ANALYSIS     -- semantic analysis of a relayed UAV message

Nothing here bypasses mission_core or the observation/plan bridge.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

OPTIN_ENV = 'SS_AI_INFERENCE_ENABLED'
MODEL_NAME_ENV = 'SS_AI_MODEL_NAME'
MODEL_VERSION_ENV = 'SS_AI_MODEL_VERSION'
ARTIFACT_PATH_ENV = 'SS_AI_MODEL_PATH'
ARTIFACT_SHA_ENV = 'SS_AI_MODEL_SHA256'
ENDPOINT_ENV = 'SS_AI_ENDPOINT'
CREDENTIAL_ENV_NAME_ENV = 'SS_AI_CREDENTIAL_ENV_NAME'
TIMEOUT_ENV = 'SS_AI_TIMEOUT_S'

CV = 'CV_CLASSIFICATION'
RELAY = 'RELAY_MESSAGE_ANALYSIS'
MODES = (CV, RELAY)

# Prohibited "AI" outputs: classifications derived from marker/message id,
# hardcoded local heuristics, or synthetic fixtures presented as inference.
FORBIDDEN_OUTPUT_MARKERS = (
    'target_id % 5', 'target_id%5', 'TARGET_ID_LOOKUP', 'Gemini-Local-Engine',
    'LOCAL_HEURISTIC', 'TEST_ONLY', 'SYNTHETIC', 'FABRICATED', 'PLACEHOLDER',
)
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')


class AIInferenceError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AIInferenceError(label + ' missing')
    if any(p in value.upper() for p in PLACEHOLDERS):
        raise AIInferenceError(label + ' is a placeholder')
    return value


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def model_configuration(*, artifact_required: bool = True) -> dict:
    """Resolve and VERIFY a genuine model configuration from the environment.

    Returns non-secret metadata only. The credential VALUE is never returned.
    """
    name = _non_placeholder(os.environ.get(MODEL_NAME_ENV), 'model name')
    version = _non_placeholder(os.environ.get(MODEL_VERSION_ENV), 'model version')
    result: dict[str, Any] = {
        'model_name': name, 'model_version': version,
        'credential_present': False, 'endpoint_configured': False,
        'artifact_sha256': None, 'artifact_path': None,
    }
    artifact = os.environ.get(ARTIFACT_PATH_ENV)
    if artifact:
        path = Path(artifact)
        if not path.is_file():
            raise AIInferenceError('model artifact unavailable')
        digest = _sha(path.read_bytes())
        declared = os.environ.get(ARTIFACT_SHA_ENV)
        if not isinstance(declared, str) or declared.lower() != digest:
            raise AIInferenceError('model artifact SHA256 mismatch')
        result['artifact_sha256'] = digest
        result['artifact_path'] = path.name  # basename only; no secret path disclosure
    elif artifact_required:
        endpoint = _non_placeholder(os.environ.get(ENDPOINT_ENV), 'model endpoint')
        cred_name = _non_placeholder(os.environ.get(CREDENTIAL_ENV_NAME_ENV),
                                     'credential environment name')
        if cred_name not in os.environ or not os.environ.get(cred_name):
            raise AIInferenceError('approved credential unavailable')
        result['endpoint_configured'] = bool(endpoint)
        result['credential_present'] = True
        # endpoint is recorded only as a hash: no secret URL/credential in logs
        result['endpoint_sha256'] = _sha(endpoint.encode('utf-8'))
    else:
        raise AIInferenceError('model artifact or approved endpoint required')
    return result


def _reject_fabricated(output: dict) -> None:
    if not isinstance(output, dict) or not output:
        raise AIInferenceError('inference output missing')
    blob = json.dumps(output, sort_keys=True, default=str)
    upper = blob.upper()
    for marker in FORBIDDEN_OUTPUT_MARKERS:
        if marker.upper() in upper:
            raise AIInferenceError('fabricated/target-id-based inference rejected')
    if 'Classification' in output or 'classification' in output:
        # A class label is admissible only with a genuine model-returned score.
        if 'confidence' not in output and 'Confidence' not in output:
            raise AIInferenceError('classification without genuine confidence rejected')


def infer(*, mode: str, payload: bytes, uav_id: int | None, event_id: str | None,
          session_id: str, runner: Callable[[dict, bytes], dict],
          model: dict | None = None, now: float | None = None,
          test_only: bool = False) -> dict:
    """Execute one genuine inference through the supplied runner.

    ``runner`` must be an external, genuine model adapter. In offline tests a
    deterministic stub may be injected, but ``test_only=True`` is mandatory and
    the result is labelled TEST_ONLY_ADAPTER_CONTRACT.
    """
    if not enabled():
        raise AIInferenceError('AI inference opt-in required')
    if mode not in MODES:
        raise AIInferenceError('unsupported inference mode')
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise AIInferenceError('inference input missing')
    _non_placeholder(session_id, 'session_id')
    if uav_id is not None:
        try:
            uid = int(uav_id)
        except (TypeError, ValueError) as exc:
            raise AIInferenceError('invalid uav_id') from exc
        if uid <= 0:
            raise AIInferenceError('invalid uav_id')
    else:
        uid = None

    cfg = dict(model or model_configuration())
    cfg.pop('credential_present', None)  # never expose credential state in output
    timeout_raw = os.environ.get(TIMEOUT_ENV, '5.0')
    try:
        timeout_s = float(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise AIInferenceError('invalid inference timeout') from exc
    if not (0 < timeout_s <= 30.0):
        raise AIInferenceError('inference timeout out of range')

    started = time.time() if now is None else float(now)
    input_sha = _sha(bytes(payload))
    record: dict[str, Any] = {
        'mode': mode, 'model_name': cfg.get('model_name'),
        'model_version': cfg.get('model_version'),
        'artifact_sha256': cfg.get('artifact_sha256'),
        'endpoint_sha256': cfg.get('endpoint_sha256'),
        'input_sha256': input_sha, 'uav_id': uid, 'event_id': event_id,
        'session_id': session_id, 'inference_started_wall_time': started,
        'timeout_s': timeout_s, 'classification': 'TEST_ONLY_ADAPTER_CONTRACT' if test_only
        else 'GENUINE_MODEL_INFERENCE', 'physical_mavlink': False,
    }
    try:
        raw = runner(cfg, bytes(payload))
        if raw is None:
            raise AIInferenceError('inference returned no result')
        output = json.loads(json.dumps(raw, sort_keys=True, default=str))
        _reject_fabricated(output)
        record['output'] = output
        record['output_sha256'] = _sha(json.dumps(
            output, sort_keys=True, separators=(',', ':')).encode('utf-8'))
        record['status'] = 'INFERENCE_COMPLETED'
        record['error'] = None
    except TimeoutError:
        record.update({'status': 'TIMEOUT', 'output': None,
                       'output_sha256': None, 'error': 'inference_timeout'})
    except AIInferenceError as exc:
        record.update({'status': 'REJECTED', 'output': None,
                       'output_sha256': None, 'error': str(exc)})
    except Exception as exc:
        # Never include exception text that could leak an endpoint or credential.
        record.update({'status': 'ERROR', 'output': None,
                       'output_sha256': None, 'error': type(exc).__name__})
    record['inference_completed_wall_time'] = time.time()
    record['inference_latency_s'] = round(
        record['inference_completed_wall_time'] - started, 6)
    record['wall_clock_utc'] = datetime.now(timezone.utc).isoformat()
    return record
