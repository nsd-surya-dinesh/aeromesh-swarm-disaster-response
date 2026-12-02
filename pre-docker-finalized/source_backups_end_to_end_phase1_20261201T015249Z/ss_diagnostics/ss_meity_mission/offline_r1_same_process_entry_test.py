#!/usr/bin/env python3
"""TEST ONLY same-process local SITL activation -> pipeline entry tests."""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
EVIDENCE = Path('/home/surya/pushpak_native') / 'final_evidence'
sys.path.insert(0, str(BASE))
import r1_local_sitl_live_entry as entry
import r1_local_sitl_activation as harness
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm
import sim_command_bridge as command_bridge
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_same_process_entry')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = EVIDENCE / 'ss_meity_same_process_entry_results.json'
RESULTS = []
NOW = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
START, EXPIRY = '2026-11-27T23:59:00Z', '2026-11-28T01:00:00Z'
V6 = EVIDENCE / 'ss_meity_r1_authorization_tracking_v6.json'
CORE = BASE / 'mission_core.py'


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=Exception):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def manifest_fixture():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'type': 'ardupilot_iris_gimbal',
            'spawn': {'enu': [-606.0, -15.0 + 6.0 * i, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}},
                {'kind': 'gps', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gps'}},
                {'kind': 'gimbal.3axis', 'id': 'gimbal_cam'}]},
        })
    data = {'gcs': {'pose_enu': [-615.0, 0.0]}, 'vehicles': vehicles}
    path = ROOT / 'manifest.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    return rm.load_runtime_manifest(path), hashlib.sha256(path.read_bytes()).hexdigest()


def r1_payload(**changes):
    value = {'scope': 'LOCAL_DEV_SITL_ONLY', 'operator': 'SS_SIM_OPERATOR',
             'run_id': 'RUN_LOCAL_001', 'local_only': True,
             'physical_disabled': True, 'production_gates_untouched': True}
    value.update(changes)
    return value


def g11_payload(**changes):
    value = {'separation_m': 20.0, 'tree_clearance_m': 5.0, 'vertical_layer_m': 5.0,
             'telemetry_age_s': 5.0, 'link_loss_timeout_s': 10.0,
             'landing_distance_m': 2.0,
             'abort_owner': 'SS_SIM_OPERATOR', 'estop_owner': 'SS_SIM_OPERATOR'}
    value.update(changes)
    return value


def evidence(kind, payload, *, signer='SS_LOCAL_OPERATOR', ref='SIG-LOCAL-001',
             start=START, expiry=EXPIRY):
    obj = {'kind': kind, 'signer': signer, 'signature_reference': ref,
           'timestamp_utc': start, 'expiry_utc': expiry, 'payload': dict(payload)}
    obj['sha256'] = harness.digest(payload)
    return obj


def attestation(r1, g11, manifest_sha, **changes):
    payload = {'r1_authorization_sha256': harness.digest(r1),
               'g11_safety_sha256': harness.digest(g11),
               'manifest_sha256': manifest_sha}
    obj = {'kind': harness.ATTEST_KIND, 'signer': 'SS_LOCAL_ATTESTER',
           'signature_reference': 'SIG-ATTEST-001', 'signature': 'EVIDENCE-BINDING-001',
           'timestamp_utc': START, 'expiry_utc': EXPIRY, 'payload': payload,
           'r1_authorization_sha256': payload['r1_authorization_sha256'],
           'g11_safety_sha256': payload['g11_safety_sha256'],
           'manifest_sha256': payload['manifest_sha256']}
    obj['sha256'] = harness.digest(payload)
    obj.update(changes)
    return obj


def fixture_bundle():
    fleet, sha = manifest_fixture()
    r1 = evidence(harness.R1_KIND, r1_payload())
    g11 = evidence(harness.G11_KIND, g11_payload())
    att = attestation(r1, g11, sha)
    return fleet, sha, r1, g11, att


def write_fixture_files(r1, g11, att):
    paths = {}
    for name, obj in (('authorization.json', r1), ('safety_config.json', g11),
                      ('attestation.json', att)):
        path = ROOT / name
        path.write_text(json.dumps(obj), encoding='utf-8')
        paths[name] = path
    return paths


def reset():
    entry.LIVE_ENTRY_ENABLED = False
    harness.ACTIVATION_ENABLED = False
    profile.LOCAL_SITL_PROFILE_ENABLED = False
    profile.deactivate()
    pipeline.MISSION_COMMANDS_ENABLED = False
    command_bridge.SIM_COMMAND_ENABLED = False


def args_for(paths):
    return {'authorization_path': paths['authorization.json'],
            'safety_path': paths['safety_config.json'],
            'attestation_path': paths['attestation.json'],
            'manifest_path': ROOT / 'manifest.json'}


class TestMode:
    """TEST-ONLY bypass of genuine-input provenance; never used in production."""

    def __init__(self, fleet, r1, g11, att):
        self.fleet, self.r1, self.g11, self.att = fleet, r1, g11, att
        self.saved = {}

    def __enter__(self):
        self.saved = {
            'enabled': entry.LIVE_ENTRY_ENABLED,
            'load': harness._load,
            'rm': rm.load_runtime_manifest,
            'gate': entry.verify_genuine_sources,
        }
        mapping = {'authorization.json': self.r1, 'safety_config.json': self.g11,
                   'attestation.json': self.att}
        entry.LIVE_ENTRY_ENABLED = True
        harness._load = lambda p: mapping[Path(p).name]
        rm.load_runtime_manifest = lambda p: self.fleet
        entry.verify_genuine_sources = lambda paths, objects, fleet: {'test_bypass': True}
        return self

    def __exit__(self, *exc):
        entry.LIVE_ENTRY_ENABLED = self.saved['enabled']
        harness._load = self.saved['load']
        rm.load_runtime_manifest = self.saved['rm']
        entry.verify_genuine_sources = self.saved['gate']
        reset()


# --- default disabled / no bypass -----------------------------------------

def t_default_disabled():
    assert entry.LIVE_ENTRY_ENABLED is False
    assert harness.ACTIVATION_ENABLED is False
    assert profile.LOCAL_SITL_PROFILE_ENABLED is False
    assert profile.ACTIVE is None
    return {'entry': False, 'harness': False, 'profile': False}


def t_cli_requires_explicit_flag():
    src = (BASE / 'r1_local_sitl_live_entry.py').read_text()
    assert "'--enable-same-process-live', action='store_true'" in src
    assert "if not args.enable_same_process_live:" in src
    return {'explicit_flag_required': True}


def t_no_process_network_mavlink():
    src = (BASE / 'r1_local_sitl_live_entry.py').read_text()
    assert all(m not in src for m in ('subprocess', 'Popen', 'socket', 'mavutil', 'pymavlink'))
    return {'process': False, 'network': False, 'mavlink': False}


def t_disabled_refuses_run():
    fleet, sha, r1, g11, att = fixture_bundle()
    paths = write_fixture_files(r1, g11, att)
    return expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                        'same-process live entry disabled', entry.LiveEntryError)


# --- missing inputs --------------------------------------------------------

def t_missing_authorization():
    entry.LIVE_ENTRY_ENABLED = True
    try:
        _, _, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        broken = dict(args_for(paths))
        broken['authorization_path'] = ROOT / 'missing_authorization.json'
        return expect_error(lambda: entry.run_same_process_live(**broken, now=NOW),
                            'evidence file unavailable', harness.ActivationError)
    finally:
        reset()


def t_missing_safety_config():
    entry.LIVE_ENTRY_ENABLED = True
    try:
        _, _, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        broken = dict(args_for(paths))
        broken['safety_path'] = ROOT / 'missing_safety.json'
        return expect_error(lambda: entry.run_same_process_live(**broken, now=NOW),
                            'evidence file unavailable', harness.ActivationError)
    finally:
        reset()


def t_missing_attestation():
    entry.LIVE_ENTRY_ENABLED = True
    try:
        _, _, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        broken = dict(args_for(paths))
        broken['attestation_path'] = ROOT / 'missing_attestation.json'
        return expect_error(lambda: entry.run_same_process_live(**broken, now=NOW),
                            'evidence file unavailable', harness.ActivationError)
    finally:
        reset()


def t_missing_genuine_manifest():
    entry.LIVE_ENTRY_ENABLED = True
    try:
        _, _, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        broken = dict(args_for(paths))
        broken['manifest_path'] = ROOT / 'missing_manifest.json'
        return expect_error(lambda: entry.run_same_process_live(**broken, now=NOW),
                            'runtime manifest unavailable', rm.RuntimeManifestError)
    finally:
        reset()


def t_invalid_json():
    bad = ROOT / 'bad.json'
    bad.write_text('{not json', encoding='utf-8')
    return expect_error(lambda: harness._load(bad),
                        'evidence JSON invalid', harness.ActivationError)


# --- fixture rejection -----------------------------------------------------

def t_fixture_authorization_rejected():
    entry.LIVE_ENTRY_ENABLED = True
    try:
        _, _, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        return expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                            'path is not an authorized evidence location', entry.LiveEntryError)
    finally:
        reset()


def _genuine_gate_objects(paths, r1, g11, att):
    return ({'authorization': paths['authorization.json'],
             'safety_config': paths['safety_config.json'],
             'attestation': paths['attestation.json']},
            {'authorization': r1, 'safety_config': g11, 'attestation': att})


def t_fixture_manifest_rejected():
    """Direct test of the manifest-provenance check (test-only path bypass)."""
    fleet, sha, r1, g11, att = fixture_bundle()
    paths = write_fixture_files(r1, g11, att)
    path_map, objects = _genuine_gate_objects(paths, r1, g11, att)
    saved = entry._genuine_evidence_path
    entry._genuine_evidence_path = lambda path, label: None
    try:
        return expect_error(lambda: entry.verify_genuine_sources(path_map, objects, fleet),
                            'manifest is not the genuine canonical runtime manifest',
                            entry.LiveEntryError)
    finally:
        entry._genuine_evidence_path = saved


def t_fixture_marker_rejected():
    """Direct test of the fixture-marker check (test-only path bypass)."""
    fleet, sha, r1, g11, att = fixture_bundle()
    paths = write_fixture_files(r1, g11, att)
    marked = dict(r1)
    marked['classification'] = 'TEST_ONLY_FIXTURE'
    path_map, objects = _genuine_gate_objects(paths, marked, g11, att)
    saved = entry._genuine_evidence_path
    entry._genuine_evidence_path = lambda path, label: None
    try:
        return expect_error(lambda: entry.verify_genuine_sources(path_map, objects, fleet),
                            'contains a fixture marker', entry.LiveEntryError)
    finally:
        entry._genuine_evidence_path = saved


def t_valid_fixture_never_genuine():
    """A fully valid fixture bundle must still be refused as genuine authorization."""
    entry.LIVE_ENTRY_ENABLED = True
    try:
        fleet, sha, r1, g11, att = fixture_bundle()
        paths = write_fixture_files(r1, g11, att)
        harness.ACTIVATION_ENABLED = False
        profile.LOCAL_SITL_PROFILE_ENABLED = False
        expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                     'path is not an authorized evidence location', entry.LiveEntryError)
        assert profile.ACTIVE is None
        assert harness.ACTIVATION_ENABLED is False
        return {'fixture_accepted': False, 'active': None}
    finally:
        reset()


# --- invalid / expired inputs (test-only provenance bypass) ---------------

def t_expired_authorization_rejected():
    fleet, sha, _, g11, _ = fixture_bundle()
    r1 = evidence(harness.R1_KIND, r1_payload(), expiry='2026-11-27T23:59:59Z')
    with TestMode(fleet, r1, g11, attestation(r1, g11, sha)):
        paths = write_fixture_files(r1, g11, attestation(r1, g11, sha))
        return expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                            'outside valid UTC window', harness.ActivationError)


def t_unsigned_authorization_rejected():
    fleet, sha, _, g11, _ = fixture_bundle()
    r1 = evidence(harness.R1_KIND, r1_payload(), ref='NOT_SUPPLIED')
    with TestMode(fleet, r1, g11, attestation(r1, g11, sha)):
        paths = write_fixture_files(r1, g11, attestation(r1, g11, sha))
        return expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                            'placeholder value', harness.ActivationError)


def t_tampered_g11_rejected():
    fleet, sha, r1, _, _ = fixture_bundle()
    g11 = evidence(harness.G11_KIND, g11_payload())
    g11['payload']['separation_m'] = 10.0
    with TestMode(fleet, r1, g11, attestation(r1, g11, sha)):
        paths = write_fixture_files(r1, g11, attestation(r1, g11, sha))
        return expect_error(lambda: entry.run_same_process_live(**args_for(paths), now=NOW),
                            'payload digest mismatch', harness.ActivationError)


# --- same-process wiring (test-only provenance bypass) --------------------

def t_same_process_context_visible_to_pipeline():
    fleet, sha, r1, g11, att = fixture_bundle()
    with TestMode(fleet, r1, g11, att):
        paths = write_fixture_files(r1, g11, att)
        observed = {}
        saved_manager = entry.run_via_swarm_manager

        def delegate(plan, components, tasks=None, now_wall=None):
            ctx = profile.active_context()
            observed['scope'] = ctx['scope']
            observed['run_id'] = ctx['run_id']
            observed['command_flags'] = (command_bridge.SIM_COMMAND_ENABLED,
                                         pipeline.MISSION_COMMANDS_ENABLED)
            return {'status': 'COMPATIBILITY_COMPLETE', 'runtime_go': False,
                    'launched': False, 'commands_issued': False}

        entry.run_via_swarm_manager = delegate
        try:
            result = entry.run_same_process_live(**args_for(paths), now=NOW)
        finally:
            entry.run_via_swarm_manager = saved_manager
        assert observed['scope'] == 'LOCAL_DEV_SITL_ONLY'
        assert observed['run_id'] == result['run_id']
        assert observed['command_flags'] == (False, False)
        assert result['status'] == 'SAME_PROCESS_LOCAL_SITL_DELEGATED'
        assert profile.ACTIVE is None
        assert command_bridge.SIM_COMMAND_ENABLED is False
        assert pipeline.MISSION_COMMANDS_ENABLED is False
        return {'observed': observed, 'delegated': True}


def t_legacy_pipeline_runner_rejected():
    fleet, sha, r1, g11, att = fixture_bundle()
    with TestMode(fleet, r1, g11, att):
        paths = write_fixture_files(r1, g11, att)
        result = expect_error(
            lambda: entry.run_same_process_live(
                **args_for(paths), now=NOW,
                pipeline_runner=lambda *a, **k: {'ok': True}),
            'unsupported legacy execution', entry.LiveEntryError)
        assert profile.ACTIVE is None
        assert harness.ACTIVATION_ENABLED is False
        assert profile.LOCAL_SITL_PROFILE_ENABLED is False
        assert command_bridge.SIM_COMMAND_ENABLED is False
        assert pipeline.MISSION_COMMANDS_ENABLED is False
        return result


def t_legacy_ground_truth_rejected():
    fleet, sha, r1, g11, att = fixture_bundle()
    with TestMode(fleet, r1, g11, att):
        paths = write_fixture_files(r1, g11, att)
        result = expect_error(
            lambda: entry.run_same_process_live(
                **args_for(paths), now=NOW, ground_truth='/tmp/truth.json'),
            'unsupported legacy execution', entry.LiveEntryError)
        assert profile.ACTIVE is None
        return result


def t_activation_visible_only_in_process():
    fleet, sha, r1, g11, att = fixture_bundle()
    with TestMode(fleet, r1, g11, att):
        paths = write_fixture_files(r1, g11, att)
        saved_manager = entry.run_via_swarm_manager
        entry.run_via_swarm_manager = lambda *a, **k: {
            'status': 'COMPATIBILITY_COMPLETE', 'runtime_go': False,
            'launched': False, 'commands_issued': False}
        try:
            entry.run_same_process_live(**args_for(paths), now=NOW)
        finally:
            entry.run_via_swarm_manager = saved_manager
        import r1_local_sitl_profile as prof
        expect_error(lambda: prof.active_context(),
                     'no active local SITL profile', prof.LocalProfileError)
        return {'active_after_run': False}


# --- gates ----------------------------------------------------------------

def t_production_gate_isolation():
    before = (hashlib.sha256(V6.read_bytes()).hexdigest(),
              hashlib.sha256(CORE.read_bytes()).hexdigest())
    fleet, sha, r1, g11, att = fixture_bundle()
    with TestMode(fleet, r1, g11, att):
        paths = write_fixture_files(r1, g11, att)
        saved_manager = entry.run_via_swarm_manager
        entry.run_via_swarm_manager = lambda *a, **k: {
            'status': 'COMPATIBILITY_COMPLETE', 'runtime_go': False,
            'launched': False, 'commands_issued': False}
        try:
            result = entry.run_same_process_live(**args_for(paths), now=NOW)
        finally:
            entry.run_via_swarm_manager = saved_manager
        after = (hashlib.sha256(V6.read_bytes()).hexdigest(),
                 hashlib.sha256(CORE.read_bytes()).hexdigest())
        assert before == after
        assert result['status'] == 'SAME_PROCESS_LOCAL_SITL_DELEGATED'
        assert 'reason="execution_evidence_required"' in CORE.read_text()
        assert command_bridge.PHYSICAL_SAFETY == {
            'enabled': False, 'command_enable': False, 'dry_run': True}
        return {'v6_unchanged': True, 'core_unchanged': True, 'physical': 'blocked'}


def t_no_flag_writes_or_direct_run_live():
    src = inspect.getsource(entry.run_same_process_live)
    tree = ast.parse(src)

    def dotted(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return '.'.join(reversed(parts))

    flag_targets = {
        'command_bridge.SIM_COMMAND_ENABLED',
        'sim_command_bridge.SIM_COMMAND_ENABLED',
        'pipeline.MISSION_COMMANDS_ENABLED',
    }
    flag_writes = []
    run_live_calls = []
    manager_calls = []
    fail_closed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        else:
            targets = []
        for target in targets:
            if dotted(target) in flag_targets:
                flag_writes.append(dotted(target))
        if isinstance(node, ast.Call):
            name = dotted(node.func)
            if name.endswith('run_live'):
                run_live_calls.append(name)
            if name == 'run_via_swarm_manager':
                manager_calls.append(name)
        if isinstance(node, ast.Raise) and node.exc is not None:
            text = ast.get_source_segment(src, node.exc) or ''
            if ('LiveEntryError' in text and 'unsupported legacy execution' in text):
                fail_closed = True
    assert not flag_writes, flag_writes
    assert not run_live_calls, run_live_calls
    assert manager_calls, 'no manager delegation'
    assert fail_closed, 'no fail-closed unsupported legacy raise'
    return {'flag_writes': flag_writes, 'run_live_calls': run_live_calls,
            'manager_calls': len(manager_calls), 'fail_closed': fail_closed}


def t_genuine_validation_precedes_delegation():
    src = inspect.getsource(entry.run_same_process_live)
    assert 'verify_genuine_sources(paths, objects, fleet)' in src
    assert src.index('verify_genuine_sources(') < src.index('run_via_swarm_manager(')
    return {'genuine_gate_first': True, 'delegation_after_validation': True}


CASES = [
 ('default_disabled', t_default_disabled),
 ('cli_requires_explicit_flag', t_cli_requires_explicit_flag),
 ('no_process_network_mavlink', t_no_process_network_mavlink),
 ('disabled_refuses_run', t_disabled_refuses_run),
 ('missing_authorization', t_missing_authorization),
 ('missing_safety_config', t_missing_safety_config),
 ('missing_attestation', t_missing_attestation),
 ('missing_genuine_manifest', t_missing_genuine_manifest),
 ('invalid_json', t_invalid_json),
 ('fixture_authorization_rejected', t_fixture_authorization_rejected),
 ('fixture_manifest_rejected', t_fixture_manifest_rejected),
 ('fixture_marker_rejected', t_fixture_marker_rejected),
 ('valid_fixture_never_genuine', t_valid_fixture_never_genuine),
 ('expired_authorization_rejected', t_expired_authorization_rejected),
 ('unsigned_authorization_rejected', t_unsigned_authorization_rejected),
 ('tampered_g11_rejected', t_tampered_g11_rejected),
 ('same_process_context_visible_to_pipeline', t_same_process_context_visible_to_pipeline),
 ('legacy_pipeline_runner_rejected', t_legacy_pipeline_runner_rejected),
 ('legacy_ground_truth_rejected', t_legacy_ground_truth_rejected),
 ('no_flag_writes_or_direct_run_live', t_no_flag_writes_or_direct_run_live),
 ('genuine_validation_precedes_delegation', t_genuine_validation_precedes_delegation),
 ('activation_visible_only_in_process', t_activation_visible_only_in_process),
 ('production_gate_isolation', t_production_gate_isolation),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'same-process wiring; genuine inputs absent; fixtures refused',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
