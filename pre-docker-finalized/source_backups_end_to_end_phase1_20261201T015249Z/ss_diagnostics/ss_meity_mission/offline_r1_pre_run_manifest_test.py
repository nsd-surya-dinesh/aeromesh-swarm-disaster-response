#!/usr/bin/env python3
"""FOCUSED TEST ONLY — pre-run manifest template contract."""
from __future__ import annotations
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_pre_run_manifest as m


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:140]
    return False, 'no exception'


def t_default_placeholder_run_id_rejected():
    ok, _ = expect_error(lambda: m.build_template('TEST_ONLY_RUN'), 'placeholder')
    return ok, {}


def t_template_is_deterministic_and_classified():
    a = m.build_template('RUN-PRERUN-001')
    b = m.build_template('RUN-PRERUN-001')
    ok = (a == b
          and a['classification'] == m.CLASSIFICATION
          and a['runtime_manifest'] is False
          and a['run_id'] == 'RUN-PRERUN-001'
          and a['world']['sha256'] == '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
          and a['scenario']['sha256'] == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a')
    return ok, {}


def t_template_validate_and_pending_fields():
    doc = m.build_template('RUN-PRERUN-002')
    result = m.validate_template(doc)
    ok = (result['status'] == 'PRE_RUN_TEMPLATE_VALID'
          and result['runtime_claim'] is False
          and all(v['heartbeat_confirmed'] == m.PENDING for v in doc['vehicles']))
    return ok, {'status': result['status']}


def t_template_rejects_runtime_claim():
    doc = m.build_template('RUN-PRERUN-003')
    doc['runtime_manifest'] = True
    ok, _ = expect_error(lambda: m.validate_template(doc), 'must not claim')
    return ok, {}


def t_template_rejects_external_endpoint():
    doc = m.build_template('RUN-PRERUN-004')
    doc['vehicles'][0]['endpoints']['mavlink'] = '0.0.0.0:14650'
    ok, _ = expect_error(lambda: m.validate_template(doc), 'non-loopback')
    return ok, {}


TESTS = [
    ('placeholder_rejected', t_default_placeholder_run_id_rejected),
    ('deterministic_and_classified', t_template_is_deterministic_and_classified),
    ('validate_pending_fields', t_template_validate_and_pending_fields),
    ('runtime_claim_rejected', t_template_rejects_runtime_claim),
    ('external_endpoint_rejected', t_template_rejects_external_endpoint),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:200])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
