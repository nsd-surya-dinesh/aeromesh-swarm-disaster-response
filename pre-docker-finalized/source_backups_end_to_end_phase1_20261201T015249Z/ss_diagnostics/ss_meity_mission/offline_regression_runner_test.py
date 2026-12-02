#!/usr/bin/env python3
"""Offline regression-runner count integrity tests."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_offline_regressions as runner

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_regression_runner_offline_20261126_r2_blocker_closure.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        results.append((name, 'FAIL', repr(exc)))


def t_underreported_pass_rejected():
    result = runner.parse_suite_result('mission_core', 0, 'TOTAL 10 PASS 9', 0.1)
    assert result['count_valid'] is False and result['failed'] >= 1
    return result


def t_missing_total_rejected():
    result = runner.parse_suite_result('mission_core', 0, 'everything looked fine', 0.1)
    assert result['count_valid'] is False and result['passed'] == 0
    return result


def t_pass_exceeds_total_rejected():
    result = runner.parse_suite_result('mission_core', 0, 'TOTAL 10 PASS 11 FAIL 0', 0.1)
    assert result['count_valid'] is False and result['failed'] > 0
    return result


def t_wrong_expected_count_rejected():
    result = runner.parse_suite_result('mission_core', 0, 'TOTAL 1 PASS 1 FAIL 0', 0.1)
    assert result['count_valid'] is False
    return result


def t_valid_result_accepted():
    result = runner.parse_suite_result('mission_core', 0, 'TOTAL 10 PASS 10 FAIL 0', 0.1)
    assert result['count_valid'] is True and result['failed'] == 0
    return result


for name, fn in [
    ('underreported_pass_rejected', t_underreported_pass_rejected),
    ('missing_total_rejected', t_missing_total_rejected),
    ('pass_exceeds_total_rejected', t_pass_exceeds_total_rejected),
    ('wrong_expected_count_rejected', t_wrong_expected_count_rejected),
    ('valid_result_accepted', t_valid_result_accepted),
]:
    check(name, fn)

OUT.write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
