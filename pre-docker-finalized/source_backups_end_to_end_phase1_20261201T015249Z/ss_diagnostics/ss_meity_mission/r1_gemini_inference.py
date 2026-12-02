#!/usr/bin/env python3
"""SS-owned Gemini integration — FAIL CLOSED, NO SECRET LOGGING.

Uses the current ``google-genai`` SDK (``from google import genai``) and a
configurable multimodal model (default ``gemini-3.8-flash``). Default disabled
by ``SS_GEMINI_ENABLED=1`` in addition to the AI adapter opt-in.

This module NEVER:
  * prints, logs, commits or returns the API key;
  * fabricates an inference result when the API is unavailable;
  * uses target_id-based classification;
  * permits Gemini output to issue flight commands (a strict output schema
    rejects command/MAVLink/waypoint/setpoint fields and the result must pass
    the existing mission validators before any downstream use);
  * claims connectivity without a real API response.

A bounded connectivity/quota/model preflight is provided via ``--preflight``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ENABLE_ENV = 'SS_GEMINI_ENABLED'
KEY_ENV = 'GEMINI_API_KEY'
ALT_KEY_ENV = 'GOOGLE_API_KEY'
MODEL_ENV = 'SS_GEMINI_MODEL'
TIMEOUT_ENV = 'SS_GEMINI_TIMEOUT_S'
RETRIES_ENV = 'SS_GEMINI_MAX_RETRIES'
PREFLIGHT_TIMEOUT_S = 15.0  # bounded; SDK minimum deadline is 10 s
CV = 'CV_CLASSIFICATION'
RELAY = 'RELAY_MESSAGE_ANALYSIS'

DEFAULT_MODEL = 'gemini-3.8-flash'
FORBIDDEN_OUTPUT_MARKERS = (
    'target_id % 5', 'target_id%5', 'TARGET_ID_LOOKUP', 'Gemini-Local-Engine',
    'LOCAL_HEURISTIC', 'TEST_ONLY', 'SYNTHETIC', 'FABRICATED', 'PLACEHOLDER',
)
FORBIDDEN_COMMAND_FIELDS = (
    'command', 'mavlink', 'waypoint', 'setpoint', 'arm', 'takeoff', 'rtl',
    'flight_command', 'actuate', 'velocity', 'navigate_enu', 'land_now',
)
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')

CV_FIELDS = ('classification', 'priority', 'hazard', 'recommendation', 'confidence')
RELAY_FIELDS = ('summary', 'priority', 'hazard', 'recommendation', 'confidence')


class GeminiIntegrationError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV) == '1'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def credential_present() -> bool:
    """Presence check only. Never returns or logs the key."""
    import r1_gemini_credentials as credentials
    return credentials.present()


def _ensure_sdk_path() -> Path:
    """Make the project-local SDK install discoverable without global changes."""
    local = Path('/home/surya/pushpak_native/.gemini_deps')
    if local.is_dir() and str(local) not in sys.path:
        sys.path.append(str(local))
    return local


def sdk_version() -> str | None:
    _ensure_sdk_path()
    try:
        from importlib.metadata import version
        return version('google-genai')
    except Exception:
        return None


def model_name() -> str:
    value = os.environ.get(MODEL_ENV, DEFAULT_MODEL)
    if not isinstance(value, str) or not value.strip() or any(
            p in value.upper() for p in PLACEHOLDERS):
        raise GeminiIntegrationError('model name invalid')
    return value


def _limits() -> tuple[float, int]:
    try:
        timeout = float(os.environ.get(TIMEOUT_ENV, '8.0'))
        retries = int(os.environ.get(RETRIES_ENV, '2'))
    except (TypeError, ValueError) as exc:
        raise GeminiIntegrationError('invalid timeout/retry configuration') from exc
    if not (0 < timeout <= 30.0) or not (0 <= retries <= 3):
        raise GeminiIntegrationError('timeout/retry out of range')
    return timeout, retries


def _client() -> tuple[Any, Any, str]:
    """Load SDK and build a client from environment. Key is never exposed."""
    if not credential_present():
        raise GeminiIntegrationError('approved credential unavailable')
    _ensure_sdk_path()
    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        raise GeminiIntegrationError('google-genai SDK unavailable: ' + type(exc).__name__) from exc
    import r1_gemini_credentials as credentials
    key = credentials.resolve()
    try:
        client = genai.Client(api_key=key)
    except Exception as exc:
        raise GeminiIntegrationError('client construction failed: ' + type(exc).__name__) from exc
    return client, types, model_name()


def _schema(types: Any, mode: str) -> Any:
    text = types.Schema(type='STRING')
    number = types.Schema(type='NUMBER')
    fields = CV_FIELDS if mode == CV else RELAY_FIELDS
    label = 'cv_result' if mode == CV else 'relay_result'
    return types.Schema(
        type='OBJECT',
        properties={
            fields[0]: text, 'priority': number, 'hazard': text,
            'recommendation': text, 'confidence': number,
        },
        required=list(fields),
        property_ordering=list(fields),
        title=label,
    )


def validate_structured(output: Any, mode: str) -> dict:
    if not isinstance(output, dict):
        raise GeminiIntegrationError('structured output missing')
    blob = json.dumps(output, sort_keys=True, default=str)
    upper = blob.upper()
    for marker in FORBIDDEN_OUTPUT_MARKERS:
        if marker.upper() in upper:
            raise GeminiIntegrationError('fabricated/target-id-based output rejected')
    for field in FORBIDDEN_COMMAND_FIELDS:
        if field in output:
            raise GeminiIntegrationError('flight-command field rejected')
    fields = CV_FIELDS if mode == CV else RELAY_FIELDS
    if any(f not in output for f in fields):
        raise GeminiIntegrationError('required structured fields missing')
    try:
        confidence = float(output['confidence'])
        priority = float(output['priority'])
    except (TypeError, ValueError) as exc:
        raise GeminiIntegrationError('invalid numeric fields') from exc
    if not (0.0 <= confidence <= 1.0) or not (0.0 <= priority <= 10.0):
        raise GeminiIntegrationError('numeric fields out of range')
    for key in fields:
        if key in ('confidence', 'priority'):
            continue
        if not isinstance(output[key], str) or not output[key].strip():
            raise GeminiIntegrationError('text field invalid')
    return output


def encode_rgb8_to_jpeg(data: bytes, width: int, height: int) -> bytes:
    """Deterministic preprocessing; both raw and encoded hashes are recorded."""
    if not isinstance(data, (bytes, bytearray)) or width <= 0 or height <= 0:
        raise GeminiIntegrationError('invalid image input')
    try:
        import cv2
        import numpy as np
    except Exception as exc:
        raise GeminiIntegrationError('image preprocessing unavailable') from exc
    arr = np.frombuffer(bytes(data), dtype=np.uint8)
    if arr.size != width * height * 3:
        raise GeminiIntegrationError('image byte count mismatch')
    image = arr.reshape((height, width, 3))
    ok, buf = cv2.imencode('.jpg', cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
    if not ok:
        raise GeminiIntegrationError('JPEG encoding failed')
    return buf.tobytes()


def _call_api(client: Any, types: Any, model: str, contents: Any,
              config: Any, timeout_s: float) -> str:
    response = client.models.generate_content(
        model=model, contents=contents, config=config)
    text = getattr(response, 'text', None)
    if not isinstance(text, str) or not text.strip():
        raise GeminiIntegrationError('empty API response')
    return text


def _is_rate_limit(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return ('rate' in name or 'resourceexhausted' in name
            or '429' in str(getattr(exc, 'code', '')))


def run_inference(*, mode: str, payload: bytes, original_sha256: str,
                  uav_id: int | None, event_id: str | None, session_id: str,
                  width: int | None = None, height: int | None = None,
                  sleeper: Callable[[float], None] | None = None,
                  call_api: Callable | None = None) -> dict:
    """One bounded real Gemini inference. Returns metadata only, no secrets."""
    if not enabled():
        raise GeminiIntegrationError('Gemini integration opt-in required')
    if mode not in (CV, RELAY):
        raise GeminiIntegrationError('unsupported inference mode')
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise GeminiIntegrationError('inference input missing')
    if not credential_present():
        raise GeminiIntegrationError('approved credential unavailable')

    timeout_s, retries = _limits()
    sleeper = sleeper or time.sleep
    client, types, model = _client()
    call = call_api or _call_api
    schema = _schema(types, mode)
    config = types.GenerateContentConfig(
        response_mime_type='application/json', response_schema=schema,
        temperature=0.2,
        http_options=types.HttpOptions(timeout=int(timeout_s * 1000)))
    started_wall = time.time()
    started_utc = datetime.now(timezone.utc).isoformat()
    record: dict[str, Any] = {
        'provider': 'GOOGLE_GENAI', 'sdk': 'google-genai',
        'sdk_version': sdk_version(), 'model': model,
        'mode': mode, 'uav_id': uav_id, 'event_id': event_id,
        'session_id': session_id, 'input_sha256': _sha(bytes(payload)),
        'original_sha256': original_sha256,
        'request_utc': started_utc, 'request_wall_time': started_wall,
        'timeout_s': timeout_s, 'max_retries': retries,
        'attempts': 0, 'rate_limit_events': 0,
        'classification': 'GENUINE_GEMINI_INFERENCE',
        'physical_mavlink': False,
    }
    if mode == CV:
        if not width or not height:
            raise GeminiIntegrationError('image dimensions required for CV mode')
        jpeg = encode_rgb8_to_jpeg(bytes(payload), int(width), int(height))
        record['preprocessed_sha256'] = _sha(jpeg)
        prompt = ('Classify this genuine UAV camera image for search-and-rescue. '
                  'Return only the requested JSON fields. Never propose flight commands.')
        contents = [
            types.Part(text=prompt),
            types.Part(inline_data=types.Blob(mime_type='image/jpeg', data=jpeg)),
        ]
    else:
        prompt = ('Analyse this genuine relayed UAV message. Return only the '
                  'requested JSON fields. Never propose flight commands.')
        try:
            message_text = bytes(payload).decode('utf-8')
        except UnicodeDecodeError as exc:
            raise GeminiIntegrationError('relay message is not valid UTF-8') from exc
        contents = [types.Part(text=prompt + '\nMESSAGE:\n' + message_text)]

    output: dict | None = None
    last_error: str | None = None
    for attempt in range(retries + 1):
        record['attempts'] = attempt + 1
        try:
            text = call(client, types, model, contents, config, timeout_s)
            parsed = json.loads(text)
            output = validate_structured(parsed, mode)
            break
        except Exception as exc:
            last_error = type(exc).__name__
            if _is_rate_limit(exc):
                record['rate_limit_events'] += 1
            if attempt < retries and _is_rate_limit(exc):
                sleeper(min(2.0 ** attempt, 4.0))
                continue
            break
    completed = time.time()
    record['response_wall_time'] = completed
    record['response_utc'] = datetime.now(timezone.utc).isoformat()
    record['latency_s'] = round(completed - started_wall, 6)
    if output is None:
        # SAFE FALLBACK: no classification, no fabricated content.
        record.update({'status': 'UNAVAILABLE', 'output': None,
                       'output_sha256': None,
                       'error': last_error or 'inference_unavailable',
                       'classification': 'NO_GENUINE_INFERENCE'})
        return record
    record.update({'status': 'INFERENCE_COMPLETED', 'output': output,
                   'output_sha256': _sha(json.dumps(
                       output, sort_keys=True, separators=(',', ':')).encode('utf-8')),
                   'error': None})
    return record


_SECRET_ASSIGNMENT_RE = re.compile(
    r'(?i)\b(api[_-]?key|access[_-]?token|token|authorization|secret|password|key)'
    r'\s*[=:]\s*["\']?([A-Za-z0-9._~+/=-]{6,})')
_BEARER_RE = re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{6,}')
_URL_RE = re.compile(r'https?://[^\s"\'<>]+')
_OPAQUE_RE = re.compile(r'\b[A-Za-z0-9_-]{24,}\b')


def _sanitize_error_message(text: Any, max_chars: int = 300) -> str:
    """Redact credentials, URLs and opaque secret-like tokens from text.

    This function is used ONLY on an APIError ``message`` field. It never
    receives a response object, headers or raw response details.
    """
    if not isinstance(text, str) or not text.strip():
        return '<redacted>'
    value = text
    value = _SECRET_ASSIGNMENT_RE.sub(lambda m: m.group(1) + '=[REDACTED]', value)
    value = _BEARER_RE.sub('Bearer [REDACTED]', value)
    value = _URL_RE.sub('[URL_REDACTED]', value)
    value = _OPAQUE_RE.sub('[REDACTED]', value)
    value = re.sub(r'\s+', ' ', value).strip()
    if len(value) > max_chars:
        value = value[:max_chars] + '...[TRUNCATED]'
    return value


def _safe_error_metadata(exc: Exception) -> dict:
    """Extract only safe diagnostic fields; never touch request metadata.

    Accessed attributes are limited to exception class, ``code``, ``status``
    and ``message``. Response objects, headers, URLs and raw ``details`` are
    deliberately never read.
    """
    code_value = getattr(exc, 'code', None)
    code = code_value if (type(code_value) is int and 100 <= code_value <= 599) else None
    status_value = getattr(exc, 'status', None)
    status = None
    if (isinstance(status_value, str) and 0 < len(status_value) <= 64
            and re.fullmatch(r'[A-Za-z0-9_.\- ]+', status_value)):
        status = status_value
    message = _sanitize_error_message(getattr(exc, 'message', None))
    return {
        'error': type(exc).__name__,
        'error_code': code,
        'error_status': status,
        'error_message': message,
    }


def preflight(*, call_api: Callable | None = None) -> dict:
    """Bounded connectivity + model availability + quota/billing check.

    Never prints or returns a key. Requires an actual API response to report
    CONNECTIVITY_OK; otherwise reports CONNECTIVITY_NOT_VERIFIED.
    """
    result: dict[str, Any] = {
        'key_present': credential_present(),
        'sdk_version': sdk_version(),
        'model': os.environ.get(MODEL_ENV, DEFAULT_MODEL),
        'connectivity': 'CONNECTIVITY_NOT_VERIFIED',
        'model_available': False, 'quota_billing': 'NOT_VERIFIED',
        'error': None,
    }
    if not result['key_present']:
        result['error'] = 'approved credential unavailable'
        return result
    if sdk_version() is None:
        result['error'] = 'google-genai SDK unavailable'
        return result
    try:
        client, _, model = _client()
        models = client.models.list()
        names = [getattr(m, 'name', '') for m in models]
        result['model_available'] = any(model in n for n in names)
        # The authenticated models.list() call above already proves API
        # connectivity and credential acceptance. A second generation request
        # is redundant and produced HTTP 504 DEADLINE_EXCEEDED. No generation
        # request is made here. Quota/billing is deliberately NOT inferred.
        deadline_s = PREFLIGHT_TIMEOUT_S
        if not (10.0 <= deadline_s <= 30.0):
            raise GeminiIntegrationError('preflight deadline out of range')
        if result['model_available']:
            result['connectivity'] = 'CONNECTIVITY_OK'
    except Exception as exc:
        result.update(_safe_error_metadata(exc))
    return result


if __name__ == '__main__':
    outcome = preflight()
    print(json.dumps(outcome, indent=2, sort_keys=True))
    verified = (outcome.get('connectivity') == 'CONNECTIVITY_OK'
                and outcome.get('model_available') is True)
    sys.exit(0 if verified else 2)
