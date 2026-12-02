#!/usr/bin/env python3
"""Authoritative weighted mission evaluation engine (offline, additive).

Implements PHASE 2 section 9 exactly: six normalised components with weights
25/25/20/15/10/5 and six hard safety vetoes. This module is evidence-only: it
reads caller-supplied genuine evidence references, never generates evidence,
never reads organizer ground truth, and never authorizes runtime execution.
Missing or placeholder evidence yields score 0 / BLOCKED, never a default PASS.
"""
from __future__ import annotations

import math
import time
from typing import Any

CLASSIFICATION = 'SS_WEIGHTED_EVALUATION_EVIDENCE_ONLY'
WEIGHTS = {
    'mission_completion': 0.25,
    'communication_resilience': 0.25,
    'relay_role_management': 0.20,
    'fault_recovery_reconfiguration': 0.15,
    'safety_collision_avoidance': 0.10,
    'innovation_technical_merit': 0.05,
}
HARD_VETOES = (
    'battery_reserve', 'return_home_feasible', 'geo_fence',
    'collision_separation', 'command_identity', 'physical_fail_closed',
)
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
CRITICAL_COMPONENTS = ('mission_completion', 'communication_resilience',
                       'safety_collision_avoidance')


class EvaluationError(RuntimeError):
    pass


def _placeholder(value: Any) -> bool:
    return (not isinstance(value, str) or not value.strip()
            or value.strip().upper() in PLACEHOLDERS)


def _score(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out) or not 0.0 <= out <= 1.0:
        return None
    return out


def evaluate(evidence: dict, *, now_wall: float | None = None) -> dict:
    """Evaluate mission evidence; return an EvaluationRecord dict."""
    if not isinstance(evidence, dict):
        raise EvaluationError('evidence must be an object')
    components = evidence.get('components')
    if not isinstance(components, dict):
        raise EvaluationError('components must be an object')
    constraints = evidence.get('constraints')
    if not isinstance(constraints, dict):
        raise EvaluationError('constraints must be an object')

    component_scores: dict[str, dict] = {}
    blocked_components = []
    weighted = 0.0
    for name, weight in WEIGHTS.items():
        item = components.get(name)
        if not isinstance(item, dict) or _placeholder(item.get('evidence_ref')):
            component_scores[name] = {'score': 0.0, 'status': 'BLOCKED',
                                      'reason': 'evidence missing or placeholder'}
            blocked_components.append(name)
            continue
        value = _score(item.get('score'))
        if value is None:
            component_scores[name] = {'score': 0.0, 'status': 'BLOCKED',
                                      'reason': 'score outside [0,1] or non-finite'}
            blocked_components.append(name)
            continue
        component_scores[name] = {'score': value, 'status': 'EVIDENCED',
                                  'evidence_ref': item['evidence_ref']}
        weighted += weight * value

    for name in CRITICAL_COMPONENTS:
        if name in component_scores and component_scores[name]['score'] <= 0.0:
            if name not in blocked_components:
                blocked_components.append(name)
            component_scores[name]['status'] = 'BLOCKED'
            component_scores[name]['reason'] = 'critical component score is zero'

    vetoes = []
    for key in HARD_VETOES:
        if constraints.get(key) is not True:
            vetoes.append(key)

    status = 'BLOCKED' if (vetoes or blocked_components) else 'EVIDENCED'
    complete = status == 'EVIDENCED'
    return {
        'classification': CLASSIFICATION,
        'status': status,
        'complete': complete,
        'weighted_score': round(weighted, 6),
        'weights': dict(WEIGHTS),
        'component_scores': component_scores,
        'blocked_components': blocked_components,
        'vetoes': vetoes,
        'hard_vetoes': list(HARD_VETOES),
        'ground_truth_read': False,
        'runtime_authorized': False,
        'measured_wall_time': float(now_wall) if now_wall is not None else time.time(),
    }


def from_legacy_criteria(criteria: dict, *, evidence_ref: str,
                         constraints: dict | None = None) -> dict:
    """Map existing lifecycle criteria into authoritative evaluation evidence.

    Compatibility adapter only: no new evidence is created. `constraints` must
    contain every HARD_VETOES key set to True; anything missing fails closed.
    """
    if not isinstance(criteria, dict) or _placeholder(evidence_ref):
        raise EvaluationError('legacy criteria or evidence reference invalid')
    complete = lambda key: criteria.get(key) is True
    components = {
        'mission_completion': {
            'score': 1.0 if (complete('all_tasks_verified') and complete('all_landings_verified')) else 0.0,
            'evidence_ref': evidence_ref + ':tasks_and_landings'},
        'communication_resilience': {
            'score': 1.0 if complete('all_deliveries_within_sla') else 0.0,
            'evidence_ref': evidence_ref + ':deliveries'},
        'relay_role_management': {
            'score': 1.0 if complete('relay_role_management') else 0.0,
            'evidence_ref': evidence_ref + ':relay'},
        'fault_recovery_reconfiguration': {
            'score': 1.0 if complete('fault_recovery_reconfiguration') else 0.0,
            'evidence_ref': evidence_ref + ':recovery'},
        'safety_collision_avoidance': {
            'score': 1.0 if complete('physical_safety') else 0.0,
            'evidence_ref': evidence_ref + ':safety'},
        'innovation_technical_merit': {
            'score': 1.0 if complete('innovation_technical_merit') else 0.0,
            'evidence_ref': evidence_ref + ':innovation'},
    }
    return {'components': components, 'constraints': constraints or {}}


def from_summary(summary: dict, *, evidence_ref: str,
                 constraints: dict | None = None) -> dict:
    """Map an existing pipeline summary into authoritative evaluation evidence.

    The summary's `ground_truth` field is never used as evidence.
    """
    if not isinstance(summary, dict) or _placeholder(evidence_ref):
        raise EvaluationError('summary or evidence reference invalid')
    def flag(*keys):
        return all(summary.get(k) is True for k in keys) if keys else False
    components = {
        'mission_completion': {
            'score': 1.0 if flag('task_execution_verified', 'survey_execution_verified') else 0.0,
            'evidence_ref': evidence_ref + ':summary_tasks'},
        'communication_resilience': {
            'score': 1.0 if flag('all_deliveries_within_sla') else 0.0,
            'evidence_ref': evidence_ref + ':summary_delivery'},
        'relay_role_management': {
            'score': 1.0 if summary.get('relay_uav') is not None and bool(summary.get('network_nodes')) else 0.0,
            'evidence_ref': evidence_ref + ':summary_relay'},
        'fault_recovery_reconfiguration': {
            'score': 1.0 if isinstance(summary.get('recovery'), dict) and summary['recovery'] else 0.0,
            'evidence_ref': evidence_ref + ':summary_recovery'},
        'safety_collision_avoidance': {
            'score': 1.0 if isinstance(summary.get('safety_gates'), dict) and summary['safety_gates'] else 0.0,
            'evidence_ref': evidence_ref + ':summary_safety'},
        'innovation_technical_merit': {
            'score': 1.0 if (bool(summary.get('dynamic_enu_verified'))
                             or bool(summary.get('gemini_inference_verified'))) else 0.0,
            'evidence_ref': evidence_ref + ':summary_innovation'},
    }
    return {'components': components, 'constraints': constraints or {}}


def mission_success(evidence: dict, *, now_wall: float | None = None) -> bool:
    """Authoritative boolean success; hard vetoes and blocked evidence force False."""
    return bool(evaluate(evidence, now_wall=now_wall)['complete'])
