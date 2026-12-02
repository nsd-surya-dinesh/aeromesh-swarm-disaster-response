#!/usr/bin/env python3
"""Same-process LOCAL SITL activation -> SwarmMissionManager delegation.

After genuine-input validation and local activation, supported execution is
delegated to ``r1_participant_mission_runtime.run_via_swarm_manager``. This
module never enables command flags, never calls ``pipeline.run_live`` directly,
never launches a process, never writes evidence, and never touches production
gates. Default disabled; explicit per-run operator enablement is required.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import r1_local_sitl_activation as harness
import r1_local_sitl_profile as profile
import r1_runtime_manifest as rm
from r1_participant_mission_runtime import run_via_swarm_manager

LIVE_ENTRY_ENABLED = False
ROOT = Path('/home/surya/pushpak_native')
EVIDENCE = ROOT / 'final_evidence'
DEFAULT_AUTHORIZATION = harness.R1_AUTH_PATH
DEFAULT_SAFETY = harness.G11_SAFETY_PATH
DEFAULT_ATTESTATION = harness.ATTESTATION_PATH
GENUINE_MANIFEST = rm.RUNTIME_MANIFEST_PATH
FIXTURE_MARKERS = ('TEST_ONLY', 'FIXTURE', 'SAMPLE', 'DRAFT', 'TEMPLATE')
NON_GENUINE_PARTS = ('source_before', 'passed_attempt', 'failed_attempt',
                     'snapshot', 'opencode', 'fixture', 'test_only')


class LiveEntryError(RuntimeError):
    pass


def _genuine_evidence_path(path: Path, label: str) -> None:
    """Structural provenance check; genuine files live only in final_evidence root."""
    target = Path(path)
    if not target.is_absolute():
        raise LiveEntryError(f'{label} path must be absolute')
    if target.parent != EVIDENCE or target.suffix.lower() != '.json':
        raise LiveEntryError(f'{label} path is not an authorized evidence location')
    lowered = str(target).lower()
    if any(part in lowered for part in NON_GENUINE_PARTS):
        raise LiveEntryError(f'{label} path is a test or snapshot location')


def _reject_fixture_object(obj: object, label: str) -> None:
    """Reject fixture/TEST_ONLY markings anywhere inside supplied evidence."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_text = str(key).upper()
            if any(marker in key_text for marker in FIXTURE_MARKERS):
                raise LiveEntryError(f'{label} contains a fixture marker')
            _reject_fixture_object(value, label)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            _reject_fixture_object(value, label)
    elif isinstance(obj, str):
        upper = obj.upper()
        if any(marker in upper for marker in FIXTURE_MARKERS):
            raise LiveEntryError(f'{label} contains a fixture marker')


def verify_genuine_sources(paths: dict, objects: dict, fleet: dict) -> dict:
    """Refuse to proceed unless inputs are genuine, non-fixture evidence."""
    for label, path in paths.items():
        target = Path(path)
        if not target.is_file():
            raise LiveEntryError(f'{label} unavailable')
        _genuine_evidence_path(target, label)
        _reject_fixture_object(objects[label], label)
    if not fleet.get('runtime_manifest'):
        raise LiveEntryError('genuine runtime manifest required')
    source = Path(fleet.get('source') or '')
    if source != GENUINE_MANIFEST:
        raise LiveEntryError('manifest is not the genuine canonical runtime manifest')
    if not source.is_file():
        raise LiveEntryError('genuine runtime manifest unavailable')
    return {'authorization': str(Path(paths['authorization']).name),
            'safety_config': str(Path(paths['safety_config']).name),
            'attestation': str(Path(paths['attestation']).name),
            'manifest': str(source),
            'classification': 'GENUINE_INPUTS_REQUIRED_NO_FIXTURE_ACCEPTED'}


def run_same_process_live(*, authorization_path=DEFAULT_AUTHORIZATION,
                          safety_path=DEFAULT_SAFETY,
                          attestation_path=DEFAULT_ATTESTATION,
                          manifest_path=GENUINE_MANIFEST,
                          duration_s: int = 1080,
                          evidence_dir: Path | str | None = None,
                          ground_truth: str | None = None,
                          archive_path: str | None = None,
                          now=None,
                          pipeline_runner=None) -> dict:
    """Validate genuine inputs and delegate supported execution to the manager."""
    if not LIVE_ENTRY_ENABLED:
        raise LiveEntryError('same-process live entry disabled')
    if (harness.ACTIVATION_ENABLED or profile.LOCAL_SITL_PROFILE_ENABLED
            or profile.ACTIVE is not None):
        raise LiveEntryError('an activation is already in progress')
    legacy_controls = {
        'pipeline_runner': pipeline_runner,
        'ground_truth': ground_truth,
    }
    supplied = [name for name, value in legacy_controls.items() if value is not None]
    if supplied:
        raise LiveEntryError(
            'unsupported legacy execution: %s bypass is not permitted'
            % ', '.join(sorted(supplied)))

    paths = {'authorization': Path(authorization_path),
             'safety_config': Path(safety_path),
             'attestation': Path(attestation_path)}
    objects = {label: harness._load(path) for label, path in paths.items()}
    fleet = rm.load_runtime_manifest(Path(manifest_path))
    genuine = verify_genuine_sources(paths, objects, fleet)

    harness.ACTIVATION_ENABLED = True
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    try:
        context = harness.activate(objects['authorization'], objects['safety_config'],
                                   objects['attestation'], fleet, now=now)
        active = profile.active_context()
        if active['scope'] != 'LOCAL_DEV_SITL_ONLY':
            raise LiveEntryError('active profile is not local SITL only')

        from r1_swarm_mission_manager import MissionPlan
        import r1_complete_mission_lifecycle as lifecycle
        import r1_weighted_evaluation as evaluation

        components = {
            'lifecycle': lifecycle,
            'detection': getattr(__import__('pipeline'), 'AI_DETECTION_CONTEXT', None),
            'terrain': getattr(__import__('pipeline'), 'TERRAIN_ENU_CONTEXT', None),
            'relay': getattr(__import__('pipeline'), 'MESH_RELAY_CONTEXT', None),
            'battery': getattr(__import__('pipeline'), 'BATTERY_MANAGER', None),
            'gcs': getattr(__import__('pipeline'), 'EXTERNAL_GCS_SENDER', None),
            'evaluation': evaluation,
            'command_gate': None,
        }
        poi_count = int(objects['authorization']['payload'].get('poi_count', 10))
        plan = MissionPlan(run_id=str(context['run_id']), fleet=fleet,
                           poi_count=poi_count, duration_s=int(duration_s))
        now_wall = None
        if now is not None:
            effective = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
            now_wall = effective.timestamp()

        result = run_via_swarm_manager(plan, components, now_wall=now_wall)
        if (result.get('status') == 'BLOCKED'
                or result.get('runtime_go') is not False
                or result.get('launched') is not False
                or result.get('commands_issued') is not False):
            raise LiveEntryError(
                'unsupported legacy execution: manager refused delegation: %s'
                % result.get('status'))
        target_dir = Path(evidence_dir) if evidence_dir is not None else (
            EVIDENCE / 'ss_meity_r1_runs' / str(context['run_id']) / 'live')
        return {'status': 'SAME_PROCESS_LOCAL_SITL_DELEGATED',
                'scope': context['scope'], 'run_id': context['run_id'],
                'activation_id': context['activation_id'],
                'genuine_inputs': genuine,
                'evidence_dir': str(target_dir),
                'archive_path': archive_path,
                'physical_isolation': context['physical_isolation'],
                'manager_result': result}
    finally:
        harness.deactivate()
        profile.LOCAL_SITL_PROFILE_ENABLED = False
        harness.ACTIVATION_ENABLED = False


def main() -> int:
    ap = argparse.ArgumentParser(
        description='Same-process LOCAL SITL activation and live pipeline (default disabled)')
    ap.add_argument('--enable-same-process-live', action='store_true',
                    help='explicit per-run operator enablement; required')
    ap.add_argument('--authorization', default=str(DEFAULT_AUTHORIZATION))
    ap.add_argument('--safety-config', default=str(DEFAULT_SAFETY))
    ap.add_argument('--attestation', default=str(DEFAULT_ATTESTATION))
    ap.add_argument('--manifest', default=str(GENUINE_MANIFEST))
    ap.add_argument('--duration', type=int, default=1080)
    ap.add_argument('--evidence-dir', default=None)
    ap.add_argument('--ground-truth', default=None)
    ap.add_argument('--archive-path', default=None)
    args = ap.parse_args()
    if not args.enable_same_process_live:
        print('refused: --enable-same-process-live required', file=sys.stderr)
        return 2
    try:
        result = run_same_process_live(
            authorization_path=args.authorization, safety_path=args.safety_config,
            attestation_path=args.attestation, manifest_path=args.manifest,
            duration_s=args.duration, evidence_dir=args.evidence_dir,
            ground_truth=args.ground_truth, archive_path=args.archive_path)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    except (LiveEntryError, harness.ActivationError, rm.RuntimeManifestError) as exc:
        print('refused: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
