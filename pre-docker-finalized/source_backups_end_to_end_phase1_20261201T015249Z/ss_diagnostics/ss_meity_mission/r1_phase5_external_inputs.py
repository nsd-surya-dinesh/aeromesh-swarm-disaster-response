#!/usr/bin/env python3
"""SS-owned validators for externally supplied production inputs.

This module never creates, signs or infers an approval, trust root, threshold or
runtime value. It makes missing/invalid configuration produce clear actionable
errors while preserving fail-closed behavior.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import r1_execution_evidence as ee
import r1_mission_logger as ml
import r1_runtime_safety as runtime_safety

EXPECTED_SCHEMA = 'SS_R1_EXECUTION_EVIDENCE_V2'
EXPECTED_FIELD_COUNT = 35
REQUIRED_VERIFIER_FIELDS = ('verifier_id', 'trust_root_ref', 'procedure_ref')
REQUIRED_CLOCK_FIELDS = ('source', 'correlation_ref', 'max_drift_s', 'evidence_sha256')


class ExternalInputError(ValueError):
    pass


def load_json_config(path: str | Path) -> dict:
    """Read an operator-supplied JSON file; fail closed with an actionable error."""
    target = Path(path)
    if not target.is_file():
        raise ExternalInputError(f'configuration file missing: {target}')
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except Exception as exc:
        raise ExternalInputError(f'configuration JSON invalid: {target}: {exc}') from exc
    if not isinstance(data, dict):
        raise ExternalInputError(f'configuration must be a JSON object: {target}')
    return data


def validate_verifier(data: dict) -> dict:
    missing = [k for k in REQUIRED_VERIFIER_FIELDS
               if not isinstance(data.get(k), str) or not data.get(k)]
    for key in REQUIRED_VERIFIER_FIELDS:
        value = data.get(key)
        if isinstance(value, str) and 'TEST_ONLY' in value:
            raise ExternalInputError(f'TEST_ONLY value rejected for {key}')
    if missing:
        raise ExternalInputError('missing verifier fields: ' + ', '.join(missing))
    return {'verifier_id': data['verifier_id'], 'trust_root_ref': data['trust_root_ref'],
            'procedure_ref': data['procedure_ref'], 'status': 'EXTERNAL_INPUT_VERIFIED',
            'approval_granted': False}


def validate_schema_compatibility() -> dict:
    """Verify V2 schema source compatibility with the Phase 1 §7 logger."""
    finalize_source = ml.MissionLogger.finalize.__code__.co_consts
    logger_schema_present = any(isinstance(c, str) and c == 'SS_MEITY_R1_MISSION_LOG_V1'
                                for c in finalize_source)
    checks = {
        'v2_schema': ee.V2_SCHEMA == EXPECTED_SCHEMA,
        'v2_field_count': len(ee.V2_ALLOWED_FIELDS) == EXPECTED_FIELD_COUNT,
        'verifier_present': hasattr(ee, 'verify_execution_evidence'),
        'completion_present': hasattr(ee, 'complete_task_from_execution_evidence'),
        'logger_schema_present': logger_schema_present,
        'comms_source_labels': 'source' in ml.MissionLogger.comms_event.__code__.co_varnames,
    }
    if not all(checks.values()):
        raise ExternalInputError('schema compatibility failed: ' +
                                 ', '.join(k for k, v in checks.items() if not v))
    return {'checks': checks, 'status': 'TECHNICAL_COMPATIBLE',
            'production_approval': 'PENDING_EXTERNAL'}


def validate_clock_correlation(data: dict) -> dict:
    missing = [k for k in REQUIRED_CLOCK_FIELDS
               if data.get(k) is None or data.get(k) == '']
    if missing:
        raise ExternalInputError('missing clock correlation fields: ' + ', '.join(missing))
    if data['source'] != 'ROS_CLOCK':
        raise ExternalInputError('production §7 clock source must be ROS_CLOCK')
    drift = float(data['max_drift_s'])
    if not (drift > 0 and drift < 1.0):
        raise ExternalInputError('operator max_drift_s must be >0 and <1 s')
    digest = str(data['evidence_sha256'])
    if len(digest) != 64 or any(c not in '0123456789abcdefABCDEF' for c in digest):
        raise ExternalInputError('clock evidence SHA256 invalid')
    return {'source': data['source'], 'correlation_ref': data['correlation_ref'],
            'max_drift_s': drift, 'status': 'EXTERNAL_INPUT_VERIFIED',
            'approval_granted': False}


def validate_safety_config_dict(data: dict) -> dict:
    required = ('separation_m', 'tree_clearance_m', 'vertical_layer_m',
                'telemetry_age_s', 'link_loss_timeout_s', 'abort_owner',
                'estop_owner', 'landing_distance_m')
    missing = [k for k in required if k not in data or data[k] is None]
    if missing:
        raise ExternalInputError('missing G11 safety fields: ' + ', '.join(missing))
    config = runtime_safety.RuntimeSafetyConfig(**data)
    try:
        config.validate()
    except runtime_safety.SafetyConfigError as exc:
        raise ExternalInputError(str(exc)) from exc
    return {'fields': list(required), 'status': 'OPERATOR_VALUES_VALIDATED',
            'approval_granted': False}


def verify_gcs_ack(record: dict, *, expected_image_sha256: str,
                   retries_expected: int | None = None,
                   expected_uav_id: int | None = None) -> dict:
    """Verify one delivery record; never infer an ACK that is not present."""
    external = record.get('external_direct') or {}
    if external.get('status') != 'ACK_CORRELATED':
        raise ExternalInputError('ACK_CORRELATED absent; delivery not verified')
    if external.get('image_sha256') != expected_image_sha256:
        raise ExternalInputError('receiver image SHA256 mismatch')
    if external.get('payload_sha256') != expected_image_sha256:
        raise ExternalInputError('receiver payload SHA256 mismatch')
    if record.get('external_receipt_verified') is not True:
        raise ExternalInputError('independent receipt verification absent')
    if expected_uav_id is not None:
        if int(record.get('uav_id', -1)) != int(expected_uav_id):
            raise ExternalInputError('delivery record UAV identity mismatch')
        expected_node = 'uav%d' % int(expected_uav_id)
        if record.get('source_node') not in (None, expected_node):
            raise ExternalInputError('delivery source node mismatch')
        ack_node = external.get('origin_source_node')
        if ack_node not in (None, expected_node):
            raise ExternalInputError('ACK originating UAV mismatch')
    attempts = int(external.get('attempts', 1))
    if retries_expected is not None and attempts > int(retries_expected):
        raise ExternalInputError('ACK attempts exceed configured retries')
    return {'status': 'ACK_VERIFIED', 'image_sha256': expected_image_sha256,
            'attempts': attempts, 'approval_granted': False}


def validate_docker_static(dockerfile: str | Path, entrypoint: str | Path) -> dict:
    df = Path(dockerfile).read_text(encoding='utf-8')
    ep = Path(entrypoint).read_text(encoding='utf-8')
    checks = {
        'base_digest_argument': 'ARG MISSION_BASE' in df,
        'physical_disabled': 'PHYSICAL_ENABLED=false' in df,
        'command_disabled': 'COMMAND_ENABLE=false' in df,
        'dry_run': 'DRY_RUN=true' in df,
        'organizer_assets_absent': all(x not in df for x in ('uavsim', 'meity_grand_challenge')),
        'entrypoint_safety_config': '--safety-config' in ep,
        'entrypoint_archive_path': '--archive-path' in ep,
        'entrypoint_exec': 'exec python3' in ep,
    }
    if not all(checks.values()):
        raise ExternalInputError('Docker static checks failed: ' +
                                 ', '.join(k for k, v in checks.items() if not v))
    return {'checks': checks, 'image_built': False,
            'base_digest': 'OPERATOR_SUPPLIED_REQUIRED',
            'status': 'STATIC_VALIDATION_PASS'}


def validate_archive_preflight(path: str | Path) -> dict:
    archive = Path(path)
    if not archive.is_file() or not archive.name.endswith('.tar.gz'):
        raise ExternalInputError('organizer archive missing or not .tar.gz')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return {'path': str(archive), 'sha256': digest, 'size': archive.stat().st_size,
            'modified': False, 'status': 'REFERENCE_ONLY'}
