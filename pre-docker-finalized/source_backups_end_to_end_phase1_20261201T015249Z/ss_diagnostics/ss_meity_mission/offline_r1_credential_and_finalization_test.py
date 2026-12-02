#!/usr/bin/env python3
"""FOCUSED TEST ONLY — secure credential resolver + manifest finalization."""
from __future__ import annotations
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_gemini_credentials as cred
import r1_pre_run_manifest as manifest

MANIFEST_COPY = Path('/home/surya/pushpak_native/final_evidence/SS_MEITY_RUN015_TELEMETRY_REHEARSAL_P2_TELEMETRY_REHEARSAL_20261129T060000Z/manifest_copy.json')
SECRET = 'TEST_ONLY_SECRET_VALUE_1234567890'


def cleanup():
    for key in [cred.KEY_ENV, cred.ALT_KEY_ENV, cred.FILE_ENV]:
        os.environ.pop(key, None)


def t_env_credential_presence():
    cleanup()
    os.environ[cred.KEY_ENV] = SECRET
    ok = cred.present() and cred.source() == 'ENVIRONMENT_VARIABLE'
    cleanup()
    return ok, {}


def t_file_credential_no_leak():
    cleanup()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / 'key.txt'
        p.write_text(SECRET + '\n', encoding='utf-8')
        os.environ[cred.FILE_ENV] = str(p)
        ok = cred.present() and cred.source() == 'OPERATOR_MANAGED_FILE'
        value = cred.resolve()
        ok = ok and value == SECRET
        # No secret in any serializable status output.
        status = json.dumps({'present': cred.present(), 'source': cred.source()})
        ok = ok and SECRET not in status
        cleanup()
        return ok, {}


def t_missing_credential():
    cleanup()
    ok = (not cred.present()) and cred.source() == 'NOT_AVAILABLE'
    try:
        cred.resolve()
        ok = False
    except Exception:
        pass
    return ok, {}


def t_finalize_from_genuine_manifest():
    template = manifest.build_template('RUN-FINALIZE-001')
    if not MANIFEST_COPY.is_file():
        return False, {'reason': 'genuine manifest copy unavailable'}
    final = manifest.finalize_from_runtime(template, MANIFEST_COPY)
    result = manifest.validate_finalized(final)
    ok = (result['status'] == 'FINALIZED_MANIFEST_CONTRACT_VALID'
          and final['runtime_manifest'] is True
          and len(final['vehicles']) == 4
          and final['mission_completed'] == manifest.PENDING
          and final['ended_utc'] == manifest.PENDING
          and len(final['runtime_source_sha256']) == 64)
    return ok, {'status': result['status'], 'vehicles': len(final['vehicles'])}


def t_finalize_rejects_missing_runtime_manifest():
    template = manifest.build_template('RUN-FINALIZE-002')
    try:
        manifest.finalize_from_runtime(template, '/nonexistent/manifest.json')
        return False, {}
    except Exception:
        return True, {}


TESTS = [
    ('env_credential_presence', t_env_credential_presence),
    ('file_credential_no_leak', t_file_credential_no_leak),
    ('missing_credential', t_missing_credential),
    ('finalize_from_genuine_manifest', t_finalize_from_genuine_manifest),
    ('finalize_missing_rejected', t_finalize_rejects_missing_runtime_manifest),
]

if __name__ == '__main__':
    cleanup()
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:220])
    cleanup()
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
