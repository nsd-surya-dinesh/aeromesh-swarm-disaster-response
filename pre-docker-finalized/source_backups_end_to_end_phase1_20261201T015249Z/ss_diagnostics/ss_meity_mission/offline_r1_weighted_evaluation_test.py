#!/usr/bin/env python3
"""FOCUSED TEST ONLY — weighted evaluation engine (step 1)."""
from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_weighted_evaluation as ev

NOW = 1796000000.0


def evidence(score=1.0, missing=(), veto_false=(), placeholder=False):
    components = {
        name: {'score': score, 'evidence_ref': 'TEST_ONLY' if placeholder else 'genuine://%s' % name}
        for name in ev.WEIGHTS
    }
    for name in missing:
        components.pop(name, None)
    constraints = {name: True for name in ev.HARD_VETOES}
    for name in veto_false:
        constraints[name] = False
    return {'components': components, 'constraints': constraints}


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:150]
    return False, 'no exception raised'


def t_weights_exact():
    return (ev.WEIGHTS == {
        'mission_completion': 0.25, 'communication_resilience': 0.25,
        'relay_role_management': 0.20, 'fault_recovery_reconfiguration': 0.15,
        'safety_collision_avoidance': 0.10, 'innovation_technical_merit': 0.05}
        and abs(sum(ev.WEIGHTS.values()) - 1.0) < 1e-12), {}


def t_all_evidence_pass():
    out = ev.evaluate(evidence(), now_wall=NOW)
    return (out['complete'] is True and out['status'] == 'EVIDENCED'
            and abs(out['weighted_score'] - 1.0) < 1e-9), {'score': out['weighted_score']}


def t_weighted_calculation():
    scores = {'mission_completion': 1.0, 'communication_resilience': 0.0,
              'relay_role_management': 1.0, 'fault_recovery_reconfiguration': 0.0,
              'safety_collision_avoidance': 1.0, 'innovation_technical_merit': 0.0}
    doc = evidence()
    for k, v in scores.items():
        doc['components'][k]['score'] = v
    out = ev.evaluate(doc, now_wall=NOW)
    expected = 0.25 + 0.20 + 0.10
    return abs(out['weighted_score'] - expected) < 1e-9, {'score': out['weighted_score']}


def t_missing_component():
    out = ev.evaluate(evidence(missing=['mission_completion']), now_wall=NOW)
    return ('mission_completion' in out['blocked_components']
            and out['complete'] is False
            and out['component_scores']['mission_completion']['score'] == 0.0), {}


def t_placeholder_evidence():
    out = ev.evaluate(evidence(placeholder=True), now_wall=NOW)
    return out['status'] == 'BLOCKED' and out['complete'] is False, {}


def t_out_of_range_score():
    doc = evidence()
    doc['components']['mission_completion']['score'] = 1.5
    out = ev.evaluate(doc, now_wall=NOW)
    return out['status'] == 'BLOCKED' and out['complete'] is False, {}


def t_each_hard_veto():
    for name in ev.HARD_VETOES:
        out = ev.evaluate(evidence(veto_false=[name]), now_wall=NOW)
        if name not in out['vetoes'] or out['complete'] is not False:
            return False, {'veto': name}
    return True, {'count': len(ev.HARD_VETOES)}


def t_veto_overrides_perfect_score():
    out = ev.evaluate(evidence(score=1.0, veto_false=['geo_fence']), now_wall=NOW)
    return out['weighted_score'] > 0.99 and out['complete'] is False, {'score': out['weighted_score']}


def t_no_ground_truth_field():
    out = ev.evaluate(evidence(), now_wall=NOW)
    return out['ground_truth_read'] is False and out['runtime_authorized'] is False, {}


def t_mission_success_consistency():
    good = ev.mission_success(evidence(), now_wall=NOW)
    bad = ev.mission_success(evidence(veto_false=['physical_fail_closed']), now_wall=NOW)
    return good is True and bad is False, {'good': good, 'bad': bad}


def t_invalid_evidence():
    ok1, _ = expect_error(lambda: ev.evaluate(None), 'evidence must be an object')
    ok2, _ = expect_error(lambda: ev.evaluate({'components': {}}), 'constraints must be an object')
    return ok1 and ok2, {}


TESTS = [
    ('weights_exact', t_weights_exact),
    ('all_evidence_pass', t_all_evidence_pass),
    ('weighted_calculation', t_weighted_calculation),
    ('missing_component', t_missing_component),
    ('placeholder_evidence', t_placeholder_evidence),
    ('out_of_range_score', t_out_of_range_score),
    ('each_hard_veto', t_each_hard_veto),
    ('veto_overrides_perfect_score', t_veto_overrides_perfect_score),
    ('no_ground_truth_field', t_no_ground_truth_field),
    ('mission_success_consistency', t_mission_success_consistency),
    ('invalid_evidence', t_invalid_evidence),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:200])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
