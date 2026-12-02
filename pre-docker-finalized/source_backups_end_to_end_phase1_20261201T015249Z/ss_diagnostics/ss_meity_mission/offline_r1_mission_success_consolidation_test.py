#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 2 authoritative mission-success consolidation."""
from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_weighted_evaluation as ev
import r1_complete_mission_lifecycle as life

VETOES = tuple(ev.HARD_VETOES)


def fleet():
    vehicles = []
    for i in range(4):
        vehicles.append({'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1,
                         'telemetry': 'udp:127.0.0.1:%d' % (14650 + 10 * i),
                         'command': '127.0.0.1:%d' % (14651 + 10 * i),
                         'camera_topic': '/ardupilot_iris_gimbal_%d/gimbal_cam/image_raw' % i,
                         'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195)})
    return {'runtime_manifest': True, 'vehicles': vehicles, 'gcs_pose_enu': (-615.0, 0.0)}


def constraints(**overrides):
    out = {name: True for name in VETOES}
    out.update(overrides)
    return out


def complete_lifecycle():
    lc = life.MissionLifecycle(fleet())
    for i in range(1, 5):
        lc.task_results['roi_%d' % i] = {
            'completion': {'status': 'COMPLETION_VERIFIED'}, 'uav_id': i}
        lc.delivery_results['pkt_%d' % i] = {'status': 'PASS'}
        lc.landing_results[i] = {'landing_verified': True}
    return lc


def t_successful_mission():
    lc = complete_lifecycle()
    verdict = lc.mission_success(closure={'complete': True}, constraints=constraints())
    detail = verdict['detail']
    return (detail['success'] is True and lc.phase == 'COMPLETE'
            and detail['evaluation']['complete'] is True), {'score': detail['evaluation']['weighted_score']}


def t_incomplete_mission():
    lc = life.MissionLifecycle(fleet())
    verdict = lc.mission_success(closure=None, constraints=constraints())
    detail = verdict['detail']
    return (detail['success'] is False and lc.phase != 'COMPLETE'
            and 'mission_completion' in detail['evaluation']['blocked_components']), {}


def t_missing_evidence_default_vetoes():
    lc = complete_lifecycle()
    verdict = lc.mission_success(closure={'complete': True})
    detail = verdict['detail']
    return detail['success'] is False and len(detail['evaluation']['vetoes']) > 0, {
        'vetoes': detail['evaluation']['vetoes']}


def t_every_hard_veto():
    for name in VETOES:
        lc = complete_lifecycle()
        verdict = lc.mission_success(closure={'complete': True},
                                     constraints=constraints(**{name: False}))
        if verdict['detail']['success'] is not False:
            return False, {'veto': name}
    return True, {'count': len(VETOES)}


def t_physical_safety_from_source():
    lc = complete_lifecycle()
    detail = lc.mission_success(closure={'complete': True},
                                constraints=constraints())['detail']
    return detail['criteria']['physical_safety'] is True, {}


def t_summary_adapter_ignores_ground_truth():
    summary = {'session_id': 'SS_TEST', 'ground_truth': '/organizer/ground_truth.json',
               'task_execution_verified': True, 'survey_execution_verified': True,
               'all_deliveries_within_sla': True, 'relay_uav': 4,
               'network_nodes': {'uav1': [0, 0]}, 'recovery': {'events': []},
               'safety_gates': {'status': 'PASS'}, 'runtime_manifest': True,
               'gemini_inference_verified': True}
    doc = ev.from_summary(summary, evidence_ref='SS_TEST', constraints=constraints())
    verdict = ev.evaluate(doc)
    return (verdict['complete'] is True and verdict['ground_truth_read'] is False
            and 'ground_truth' not in str(verdict['component_scores'])), {
                'score': verdict['weighted_score']}


def t_summary_adapter_fails_closed():
    summary = {'session_id': 'SS_TEST', 'ground_truth': '/organizer/ground_truth.json',
               'task_execution_verified': False, 'survey_execution_verified': False,
               'runtime_manifest': False}
    doc = ev.from_summary(summary, evidence_ref='SS_TEST', constraints={})
    verdict = ev.evaluate(doc)
    return verdict['complete'] is False and bool(verdict['vetoes']), {}


TESTS = [
    ('successful_mission', t_successful_mission),
    ('incomplete_mission', t_incomplete_mission),
    ('missing_evidence_default_vetoes', t_missing_evidence_default_vetoes),
    ('every_hard_veto', t_every_hard_veto),
    ('physical_safety_from_source', t_physical_safety_from_source),
    ('summary_adapter_ignores_ground_truth', t_summary_adapter_ignores_ground_truth),
    ('summary_adapter_fails_closed', t_summary_adapter_fails_closed),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
