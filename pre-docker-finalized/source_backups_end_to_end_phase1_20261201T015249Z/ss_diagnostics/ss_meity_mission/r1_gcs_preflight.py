#!/usr/bin/env python3
"""SS-owned GCS configuration preflight — fail closed, no secret values.

Validates operator-supplied endpoint, trust, clock, identity and anchor
configuration WITHOUT creating or embedding certificates, keys or endpoints.
It never prints, logs or returns secret values; only field names and error
categories. File existence checks are enabled by default and can be disabled
only for in-memory offline contract tests (no fake files are created).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

ENABLE_ENV = 'SS_GCS_PREFLIGHT_ENABLED'
REQUIRED_FIELDS = (
    'SS_GCS_HOST', 'SS_GCS_PORT',
    'SS_GCS_DESTINATION_ID', 'SS_GCS_RECEIVER_ID',
    'SS_GCS_EVIDENCE_JOURNAL', 'SS_GCS_ANCHOR_TRUST_ROOT_ID',
    'SS_GCS_ANCHOR_ATTESTATION_PATH', 'SS_GCS_ANCHOR_KEY_FILE',
    'SS_GCS_VERIFIER_ID', 'SS_GCS_VERIFIER_PROCEDURE_REF',
)
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')


class GCSPreflightError(RuntimeError):
    pass


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GCSPreflightError(label + ' missing')
    if any(p in value.upper() for p in PLACEHOLDERS):
        raise GCSPreflightError(label + ' is a placeholder')
    return value


def validate_gcs_preflight(*, env: dict | None = None, now: float | None = None,
                           check_files: bool = True) -> dict:
    """Return a secret-free readiness report; fail closed on any gap."""
    source = os.environ if env is None else env
    result: dict[str, Any] = {
        'status': 'BLOCKED', 'missing': [], 'errors': [],
        'endpoint_class': 'NOT_VERIFIED', 'config_hash': None,
        'verifier_status': 'NOT_VERIFIED', 'quota_billing': 'NOT_VERIFIED',
    }
    for key in REQUIRED_FIELDS:
        if not source.get(key):
            result['missing'].append(key)
    trust_inline, trust_path = source.get('SS_GCS_TRUST_POLICY_JSON'), source.get('SS_GCS_TRUST_POLICY_PATH')
    clock_inline, clock_path = source.get('SS_GCS_CLOCK_EVIDENCE_JSON'), source.get('SS_GCS_CLOCK_EVIDENCE_PATH')
    if not trust_inline and not trust_path:
        result['missing'].append('SS_GCS_TRUST_POLICY_JSON_OR_PATH')
    if not clock_inline and not clock_path:
        result['missing'].append('SS_GCS_CLOCK_EVIDENCE_JSON_OR_PATH')
    if result['missing']:
        return result

    try:
        import json
        from gcs_config import GcsConfig, is_loopback_host, load_json_object
        from clock_sync import ClockSyncEvidence

        config = GcsConfig.from_env(source)
        result['endpoint_class'] = config.endpoint_class
        result['config_hash'] = config.config_hash
        errors = config.validate(now=now)
        if errors:
            result['errors'].extend(errors)

        trust_data = load_json_object(trust_inline, trust_path)
        clock_data = load_json_object(clock_inline, clock_path)
        if trust_data is None:
            result['errors'].append('TRUST_POLICY_MISSING')
        else:
            trust = config.trust_policy
            result['errors'].extend(trust.validate(now=now))
        if clock_data is None:
            result['errors'].append('CLOCK_EVIDENCE_MISSING')
        else:
            clock = ClockSyncEvidence.from_dict(clock_data)
            result['errors'].extend(clock.validate(now=now))

        _non_placeholder(source.get('SS_GCS_VERIFIER_ID'), 'verifier_id')
        _non_placeholder(source.get('SS_GCS_VERIFIER_PROCEDURE_REF'), 'verifier_procedure_ref')
        result['verifier_status'] = 'IDENTITY_PRESENT_NOT_AUTHORIZED'

        if check_files:
            for key in ('SS_GCS_ANCHOR_ATTESTATION_PATH', 'SS_GCS_ANCHOR_KEY_FILE'):
                path = Path(source[key])
                if not path.is_file() or path.stat().st_size <= 0:
                    result['errors'].append(key + '_FILE_UNAVAILABLE')
    except Exception as exc:
        # These exception messages are source-owned field/error names; they
        # never contain credential values, URLs or headers.
        result['errors'].append(str(exc) or type(exc).__name__)

    # Deduplicate while preserving order; never include raw exception text.
    result['errors'] = list(dict.fromkeys(result['errors']))
    if not result['errors'] and not result['missing']:
        result['status'] = 'READY_FOR_LIVE_VERIFICATION'
    return result


def verifier_command_from_env(env: dict | None = None) -> list[str]:
    """Build the verifier argv from required fields; no secret is embedded."""
    source = os.environ if env is None else env
    for key in ('SS_GCS_ANCHOR_KEY_FILE', 'SS_GCS_ANCHOR_TRUST_ROOT_ID'):
        if not source.get(key):
            raise GCSPreflightError(key + ' required for verifier command')
    return [
        'python3', 'ss_diagnostics/ss_meity_mission/deployment/verify_external_evidence_bundle.py',
        '--bundle', source.get('SS_GCS_EVIDENCE_BUNDLE', '<BUNDLE_PATH>'),
        '--evaluation-time', source.get('SS_GCS_EVALUATION_TIME', '<UTC_EPOCH>'),
        '--anchor-key-file', source['SS_GCS_ANCHOR_KEY_FILE'],
        '--trust-root-id', source['SS_GCS_ANCHOR_TRUST_ROOT_ID'],
    ]
