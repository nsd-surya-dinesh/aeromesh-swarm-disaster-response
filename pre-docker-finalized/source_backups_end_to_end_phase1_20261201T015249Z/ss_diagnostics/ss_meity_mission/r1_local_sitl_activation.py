#!/usr/bin/env python3
"""Dedicated, default-disabled LOCAL SITL activation harness.

This entry point is the only SS-owned way to activate the Phase 2 local-only
SITL profile. It never launches a process, connects to MAVLink, writes a file,
changes production authorization or enables complete_task(). It verifies
structural evidence binding (SHA256 digests + signature references + UTC
windows); it does NOT claim organizer approval or G7 verifier trust, both of
which remain external gates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import r1_local_sitl_profile as profile

ACTIVATION_ENABLED = False
ROOT = Path('/home/surya/pushpak_native')
EVIDENCE = ROOT / 'final_evidence'
R1_AUTH_PATH = EVIDENCE / 'ss_meity_r1_local_sitl_authorization.json'
G11_SAFETY_PATH = EVIDENCE / 'ss_meity_g11_signed_safety_config.json'
ATTESTATION_PATH = EVIDENCE / 'ss_meity_local_sitl_activation_attestation.json'
MANIFEST_PATH = Path('/tmp/uavsim/rescue/manifest.json')
V6 = EVIDENCE / 'ss_meity_r1_authorization_tracking_v6.json'
CORE = ROOT / 'ss_diagnostics/ss_meity_mission/mission_core.py'

R1_KIND = 'R1_LOCAL_SITL_OPERATOR_AUTHORIZATION'
G11_KIND = 'G11_SIGNED_SAFETY_CONFIG'
ATTEST_KIND = 'LOCAL_SITL_EVIDENCE_ATTESTATION'
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
LOCALHOST = re.compile(r'^(?:udp:)?127\.0\.0\.1:(\d+)$')
EXPECTED_PADS = [(-606.0, -15.0 + 6.0 * i, 0.195) for i in range(4)]
EXPECTED_GCS = (-615.0, 0.0)
G11_FIELDS = ('separation_m', 'tree_clearance_m', 'vertical_layer_m',
              'telemetry_age_s', 'link_loss_timeout_s', 'landing_distance_m',
              'abort_owner', 'estop_owner')
PRODUCTION_EXPECTATION = {'R1_runtime': 'NOT_GRANTED', 'R2': 'NOT_AUTHORIZED',
                          'R3': 'NOT_AUTHORIZED', 'G6_closure': 'NOT_CLOSED'}


class ActivationError(RuntimeError):
    pass


def digest(obj: Any) -> str:
    """Stable SHA256 of a canonical JSON representation."""
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActivationError(f'{label} missing or empty')
    upper = value.upper()
    if any(marker in upper for marker in PLACEHOLDERS):
        raise ActivationError(f'{label} contains a placeholder value')
    return value


def _time(value: Any, label: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError as exc:
        raise ActivationError(f'{label} invalid UTC timestamp') from exc


def _check_window(obj: dict, label: str, now: datetime | None) -> None:
    start = _time(obj.get('timestamp_utc'), label + ' timestamp')
    end = _time(obj.get('expiry_utc'), label + ' expiry')
    reference = now or datetime.now(start.tzinfo)
    if start > reference or end <= reference or end <= start:
        raise ActivationError(f'{label} outside valid UTC window')


def verify_evidence(obj: Any, kind: str, label: str, now: datetime | None) -> dict:
    """Verify signed-evidence structure, UTC window and payload digest."""
    if not isinstance(obj, dict):
        raise ActivationError(f'{label} not an object')
    if obj.get('kind') != kind:
        raise ActivationError(f'{label} kind mismatch')
    signer = _non_placeholder(obj.get('signer'), label + ' signer')
    signature = _non_placeholder(obj.get('signature_reference'), label + ' signature_reference')
    _check_window(obj, label, now)
    payload = obj.get('payload')
    if not isinstance(payload, dict) or not payload:
        raise ActivationError(f'{label} payload missing')
    declared = obj.get('sha256')
    if not isinstance(declared, str) or declared != digest(payload):
        raise ActivationError(f'{label} payload digest mismatch')
    return {'kind': kind, 'signer': signer, 'signature_reference': signature,
            'timestamp_utc': obj['timestamp_utc'], 'expiry_utc': obj['expiry_utc'],
            'sha256': declared, 'payload': dict(payload)}


def verify_attestation(obj: Any, r1: dict, g11: dict, manifest_sha256: str,
                       now: datetime | None) -> dict:
    """Verify the binding record that ties both evidence files and the manifest."""
    verified = verify_evidence(obj, ATTEST_KIND, 'activation attestation', now)
    signature = _non_placeholder(obj.get('signature'), 'activation attestation signature')
    expected = {
        'r1_authorization_sha256': digest(r1),
        'g11_safety_sha256': digest(g11),
        'manifest_sha256': manifest_sha256,
    }
    for key, value in expected.items():
        if obj.get(key) != value:
            raise ActivationError(f'attestation {key} mismatch')
    result = dict(verified)
    result['signature'] = signature
    result['bound'] = expected
    return result


def verify_isolation() -> dict:
    """Read-only check that physical and production gates stay untouched."""
    import pipeline
    import r1_sitl_orchestration as sitl
    import r1_uavsim_lifecycle as lifecycle
    import sim_command_bridge as bridge

    if bridge.PHYSICAL_SAFETY != {'enabled': False, 'command_enable': False, 'dry_run': True}:
        raise ActivationError('physical command path must remain fail-closed')
    if bridge.SIM_COMMAND_ENABLED or pipeline.MISSION_COMMANDS_ENABLED:
        raise ActivationError('command paths must remain disabled before activation')
    if lifecycle.LIFECYCLE_ENABLED or sitl.SITL_ORCHESTRATION_ENABLED:
        raise ActivationError('lifecycle and orchestration must remain disabled before activation')
    data = json.loads(V6.read_text(encoding='utf-8'))
    observed = {'R1_runtime': data['R1_runtime']['status'], 'R2': data['R2'],
                'R3': data['R3'], 'G6_closure': data['G6']['closure']}
    if observed != PRODUCTION_EXPECTATION:
        raise ActivationError('production authorization state changed; harness refused')
    if 'reason="execution_evidence_required"' not in CORE.read_text(encoding='utf-8'):
        raise ActivationError('complete_task guard missing; harness refused')
    return {'physical': 'blocked', 'command_paths': 'disabled',
            'lifecycle': 'disabled', 'orchestration': 'disabled',
            'production': observed, 'complete_task': 'disabled'}


def verify_manifest(fleet: dict, manifest_sha256: str | None = None) -> dict:
    """Validate the genuine runtime manifest before any activation."""
    if not fleet.get('runtime_manifest'):
        raise ActivationError('genuine runtime manifest required')
    source = Path(fleet.get('source') or MANIFEST_PATH)
    if not source.is_file():
        raise ActivationError('runtime manifest file unavailable')
    actual_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    if manifest_sha256 is not None and actual_sha != manifest_sha256:
        raise ActivationError('manifest digest mismatch with attestation')
    vehicles = fleet.get('vehicles', [])
    if len(vehicles) != 4:
        raise ActivationError('local activation requires exactly four vehicles')
    sysids = sorted(int(v.get('sysid', -1)) for v in vehicles)
    if sysids != [1, 2, 3, 4]:
        raise ActivationError('SYSIDs must be exactly 1-4')
    endpoints = set()
    mapping = {}
    for vehicle in vehicles:
        sid = int(vehicle['sysid'])
        for label, value in (('telemetry', vehicle.get('telemetry')),
                             ('command', vehicle.get('command'))):
            match = LOCALHOST.match(str(value))
            if not match or not (1024 < int(match.group(1)) < 65536):
                raise ActivationError(f'SYSID {sid} {label} is not a valid localhost endpoint')
            endpoint = f'127.0.0.1:{match.group(1)}'
            if endpoint in endpoints:
                raise ActivationError('endpoint collision across SITL instances')
            endpoints.add(endpoint)
        spawn = tuple(float(x) for x in vehicle.get('spawn_enu', ()))
        expected = EXPECTED_PADS[sid - 1]
        if len(spawn) != 3 or any(abs(a - b) > 1e-6 for a, b in zip(spawn, expected)):
            raise ActivationError(f'SYSID {sid} spawn pad mismatch')
        if not vehicle.get('camera_topic'):
            raise ActivationError(f'SYSID {sid} camera capability missing')
        mapping[sid] = {'telemetry': vehicle['telemetry'], 'command': vehicle['command'],
                        'spawn_enu': spawn, 'camera_topic': vehicle['camera_topic']}
    blob = json.dumps(fleet)
    for bad in ('0.0.0.0', '192.168', '10.0.0', '::'):
        if bad in blob:
            raise ActivationError('physical or external endpoint present')
    gcs = tuple(float(x) for x in fleet.get('gcs_pose_enu', ()))
    if len(gcs) != 2 or any(abs(a - b) > 1e-6 for a, b in zip(gcs, EXPECTED_GCS)):
        raise ActivationError('GCS pose mismatch')
    return {'manifest_sha256': actual_sha, 'sysids': sysids, 'mapping': mapping,
            'gcs_pose_enu': gcs}


def activate(r1_auth: Any, g11_config: Any, attestation: Any, fleet: dict, *,
             now: datetime | None = None) -> dict:
    """Activate local SITL only after all evidence and isolation checks pass."""
    global ACTIVATION_ENABLED
    if not ACTIVATION_ENABLED:
        raise ActivationError('local activation harness disabled')
    if not profile.LOCAL_SITL_PROFILE_ENABLED:
        raise ActivationError('local SITL profile not explicitly enabled')
    if profile.ACTIVE is not None:
        raise ActivationError('an activation is already in progress')
    isolation = verify_isolation()
    r1 = verify_evidence(r1_auth, R1_KIND, 'R1 operator authorization', now)
    g11 = verify_evidence(g11_config, G11_KIND, 'G11 signed safety config', now)
    payload = r1['payload']
    if _non_placeholder(payload.get('scope'), 'R1 scope') != 'LOCAL_DEV_SITL_ONLY':
        raise ActivationError('R1 authorization scope is not local SITL only')
    for key in ('local_only', 'physical_disabled', 'production_gates_untouched'):
        if payload.get(key) is not True or payload.get(key) == 'TEST_ONLY':
            raise ActivationError(f'R1 authorization {key} not affirmed')
    _non_placeholder(payload.get('operator'), 'R1 operator')
    _non_placeholder(payload.get('run_id'), 'R1 run_id')
    safety_payload = g11['payload']
    for key in G11_FIELDS:
        if key not in safety_payload:
            raise ActivationError(f'G11 safety field missing: {key}')
    import r1_runtime_safety as rs
    try:
        safety = rs.RuntimeSafetyConfig(**{k: safety_payload[k] for k in G11_FIELDS})
        safety.validate()
    except Exception as exc:
        raise ActivationError(f'G11 safety configuration invalid: {exc}') from exc
    manifest = verify_manifest(fleet)
    attested = verify_attestation(attestation, r1_auth, g11_config,
                                  manifest['manifest_sha256'], now)
    activation = {
        'operator': payload['operator'], 'run_id': payload['run_id'],
        'timestamp_utc': r1['timestamp_utc'], 'expiry_utc': r1['expiry_utc'],
        'local_only': True, 'physical_disabled': True,
        'production_gates_untouched': True,
    }
    context = profile.activate_local_sitl(activation, fleet, safety, now=now)
    context['activation_harness'] = {
        'status': 'ACTIVE_LOCAL_SITL_ONLY',
        'r1_authorization_sha256': digest(r1_auth),
        'g11_safety_sha256': digest(g11_config),
        'manifest_sha256': manifest['manifest_sha256'],
        'attestation_sha256': digest(attestation),
        'attestation_signers': [attested['signer'], r1['signer'], g11['signer']],
        'verification': 'STRUCTURAL_EVIDENCE_BINDING_ONLY',
        'organizer_approval_claim': False,
        'verifier_trust_claim': False,
    }
    context['physical_isolation'] = isolation
    return context


def deactivate() -> None:
    profile.deactivate()


def _load(path: Path) -> dict:
    if not path.is_file():
        raise ActivationError(f'evidence file unavailable: {path.name}')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception as exc:
        raise ActivationError(f'evidence JSON invalid: {path.name}') from exc


def main() -> int:
    """Auditable CLI: prints the activation context; never writes a file."""
    global ACTIVATION_ENABLED
    ap = argparse.ArgumentParser(description='LOCAL SITL activation harness (default disabled)')
    ap.add_argument('--enable-local-activation', action='store_true',
                    help='explicit per-run operator enablement; required')
    ap.add_argument('--authorization', default=str(R1_AUTH_PATH))
    ap.add_argument('--safety-config', default=str(G11_SAFETY_PATH))
    ap.add_argument('--attestation', default=str(ATTESTATION_PATH))
    ap.add_argument('--manifest', default=str(MANIFEST_PATH))
    args = ap.parse_args()
    if not args.enable_local_activation:
        print('activation refused: --enable-local-activation required', file=__import__('sys').stderr)
        return 2
    ACTIVATION_ENABLED = True
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        import r1_runtime_manifest as rm
        fleet = rm.load_runtime_manifest(args.manifest)
        context = activate(_load(Path(args.authorization)),
                           _load(Path(args.safety_config)),
                           _load(Path(args.attestation)), fleet)
        print(json.dumps(context, indent=2, sort_keys=True))
        return 0
    except ActivationError as exc:
        print('activation refused: ' + str(exc), file=__import__('sys').stderr)
        return 1
    finally:
        deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False
        ACTIVATION_ENABLED = False


if __name__ == '__main__':
    raise SystemExit(main())
