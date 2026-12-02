#!/usr/bin/env python3
"""Participant-submitted Part 2 local-simulation execution profile.

SEPARATE from the organizer-approval activation harness. R1 and G11 here are
PARTICIPANT-DELIVERED execution-plan documents, not organizer pre-approvals.
Nothing in this module imports or alters the production gate register, the
complete_task() guard, or the existing activation harness.

Default disabled. Physical MAVLink is permanently blocked. Two execution
methods are supported: local WSL2 SITL+Gazebo and Docker simulation. Commands
are generated as text only; this module never launches a process or container.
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
import r1_runtime_safety as rs
import sim_command_bridge as command_bridge

PARTICIPANT_SIM_ENABLED = False
ACTIVE: dict | None = None
ROOT = Path('/home/surya/pushpak_native')
LOCALHOST = re.compile(r'^(?:udp:)?127\.0\.0\.1:(\d+)$')
METHODS = ('LOCAL_WSL2_SITL_GAZEBO', 'DOCKER_SIMULATION')
PLAN_CLASS = 'PART2_PARTICIPANT_DELIVERABLE'
R1_FIELDS = ('operator', 'run_id', 'scope', 'timestamp_utc', 'expiry_utc',
             'local_only', 'physical_disabled', 'production_gates_untouched',
             'scenario', 'seed', 'duration_s', 'uav_count', 'endpoints',
             'retention_root', 'plan_class')
G11_FIELDS = ('separation_m', 'tree_clearance_m', 'vertical_layer_m',
              'telemetry_age_s', 'link_loss_timeout_s', 'landing_distance_m',
              'abort_owner', 'estop_owner', 'plan_class')
CAPABILITIES = ('example_scenario_inputs', 'four_virtual_uavs', 'ground_to_uav',
                'uav_relay_mesh', 'roi_detection', 'multi_hop_delivery',
                'gcs_ack', 'saved_logs')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
SAFETY_LIMITS = {'max_speed_ms': 10.0, 'max_altitude_m': 100.0,
                 'min_separation_m': 20.0, 'battery_reserve': 0.20,
                 'sortie_cap_s': 1080.0, 'max_hop_m': 100.0}


class ParticipantProfileError(RuntimeError):
    pass


def digest(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


def _non_placeholder(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ParticipantProfileError(f'{label} missing or empty')
    if any(marker in value.upper() for marker in PLACEHOLDERS):
        raise ParticipantProfileError(f'{label} is a placeholder')
    return value


def _time(value: Any, label: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError as exc:
        raise ParticipantProfileError(f'{label} invalid UTC timestamp') from exc


def _no_organizer_approval_claim(plan: dict, label: str) -> None:
    """Participant plans are deliverables, never organizer approvals."""
    for key, value in plan.items():
        lowered = str(key).lower()
        if ('organizer_approval' in lowered or 'approval_status' in lowered
                or 'signed_by_organizer' in lowered):
            if str(value).upper() in ('APPROVED', 'GRANTED', 'TRUE', 'YES'):
                raise ParticipantProfileError(f'{label} claims organizer approval')


def validate_r1_plan(r1: dict, *, now: datetime | None = None) -> dict:
    if not isinstance(r1, dict):
        raise ParticipantProfileError('R1 participant plan missing')
    _no_organizer_approval_claim(r1, 'R1 plan')
    missing = [key for key in R1_FIELDS if r1.get(key) in (None, '', False)]
    if missing:
        raise ParticipantProfileError('R1 plan fields missing: ' + ', '.join(missing))
    if r1['plan_class'] != PLAN_CLASS:
        raise ParticipantProfileError('R1 plan class is not a participant Part 2 deliverable')
    if r1['scope'] != 'LOCAL_DEV_SITL_ONLY':
        raise ParticipantProfileError('R1 scope is not local simulation only')
    for key in ('operator', 'run_id', 'scenario', 'retention_root'):
        _non_placeholder(r1[key], 'R1 ' + key)
    start = _time(r1['timestamp_utc'], 'R1 timestamp')
    end = _time(r1['expiry_utc'], 'R1 expiry')
    reference = now or datetime.now(start.tzinfo)
    if start > reference or end <= reference or end <= start:
        raise ParticipantProfileError('R1 plan UTC window invalid')
    if int(r1['uav_count']) != 4:
        raise ParticipantProfileError('R1 plan must declare four virtual UAVs')
    if int(r1['seed']) != 17:
        raise ParticipantProfileError('R1 plan seed must be the official seed 17')
    duration = float(r1['duration_s'])
    if not 0 < duration <= SAFETY_LIMITS['sortie_cap_s']:
        raise ParticipantProfileError('R1 duration exceeds participant sortie cap')
    endpoints = r1['endpoints']
    if not isinstance(endpoints, (list, tuple)) or len(endpoints) != 4:
        raise ParticipantProfileError('R1 plan must list four localhost endpoints')
    for endpoint in endpoints:
        _endpoint(endpoint, 'R1 endpoint')
    caps = r1.get('capabilities') or {}
    for key in CAPABILITIES:
        if caps.get(key) is not True:
            raise ParticipantProfileError(f'R1 capability missing: {key}')
    for key, limit in SAFETY_LIMITS.items():
        value = r1.get(key, limit)
        if key == 'battery_reserve':
            if not 0 < float(value) < 1:
                raise ParticipantProfileError('R1 battery reserve invalid')
        elif key == 'min_separation_m':
            if float(value) < limit:
                raise ParticipantProfileError('R1 separation below participant minimum')
        elif float(value) > limit:
            raise ParticipantProfileError(f'R1 {key} exceeds participant limit')
    return {'operator': r1['operator'], 'run_id': r1['run_id'],
            'scope': r1['scope'], 'sha256': digest(r1)}


def _endpoint(value: Any, label: str) -> str:
    match = LOCALHOST.match(str(value))
    if not match or not (1024 < int(match.group(1)) < 65536):
        raise ParticipantProfileError(f'{label} is not a valid localhost endpoint')
    return f'127.0.0.1:{match.group(1)}'


def validate_g11_plan(g11: dict) -> rs.RuntimeSafetyConfig:
    if not isinstance(g11, dict):
        raise ParticipantProfileError('G11 participant plan missing')
    _no_organizer_approval_claim(g11, 'G11 plan')
    missing = [key for key in G11_FIELDS if g11.get(key) in (None, '', False)]
    if missing:
        raise ParticipantProfileError('G11 plan fields missing: ' + ', '.join(missing))
    if g11['plan_class'] != PLAN_CLASS:
        raise ParticipantProfileError('G11 plan class is not a participant Part 2 deliverable')
    _non_placeholder(g11['abort_owner'], 'G11 abort_owner')
    _non_placeholder(g11['estop_owner'], 'G11 estop_owner')
    config = rs.RuntimeSafetyConfig(**{k: g11[k] for k in rs_failure_fields()})
    try:
        config.validate()
    except Exception as exc:
        raise ParticipantProfileError(f'G11 plan safety values invalid: {exc}') from exc
    return config


def rs_failure_fields() -> tuple[str, ...]:
    return ('separation_m', 'tree_clearance_m', 'vertical_layer_m',
            'telemetry_age_s', 'link_loss_timeout_s', 'abort_owner',
            'estop_owner', 'landing_distance_m')


def validate_method(method: str, config: dict) -> dict:
    if method not in METHODS:
        raise ParticipantProfileError('unsupported participant execution method')
    if not isinstance(config, dict):
        raise ParticipantProfileError('method configuration missing')
    if config.get('privileged') or config.get('physical_devices'):
        raise ParticipantProfileError('physical or privileged execution is not permitted')
    blob = json.dumps(config)
    for bad in ('0.0.0.0', '192.168', '10.0.0', '/dev/tty', '--privileged'):
        if bad in blob:
            raise ParticipantProfileError('physical or external endpoint/device present')
    if method == 'LOCAL_WSL2_SITL_GAZEBO':
        endpoints = config.get('sitl_endpoints') or []
        if len(endpoints) != 4:
            raise ParticipantProfileError('local method requires four SITL endpoints')
        for endpoint in endpoints:
            _endpoint(endpoint, 'local SITL endpoint')
        return {'method': method, 'endpoints': [_endpoint(e, 'sitl') for e in endpoints],
                'world': str(config.get('world', '')), 'image': None}
    image = str(config.get('image') or '')
    if '@sha256:' not in image:
        raise ParticipantProfileError('Docker image must be digest-pinned')
    network = str(config.get('network') or '')
    if network not in ('host', 'none'):
        raise ParticipantProfileError('Docker network must be host or none only')
    evidence_volume = config.get('evidence_volume')
    if not isinstance(evidence_volume, str) or not evidence_volume:
        raise ParticipantProfileError('Docker evidence volume required')
    return {'method': method, 'image': image, 'network': network,
            'evidence_volume': evidence_volume, 'endpoints': []}


def build_commands(r1: dict, method: str, config: dict, validated: dict) -> dict:
    """Generate text commands only; nothing is executed."""
    run_id = _non_placeholder(r1['run_id'], 'run_id')
    scenario = _non_placeholder(r1['scenario'], 'scenario')
    if method == 'LOCAL_WSL2_SITL_GAZEBO':
        return {
            'startup': 'source /opt/ros/humble/setup.bash && cd %s && ./uavsim/bin/uavsim up %s --team %s --seed 17' % (ROOT, scenario, run_id),
            'participant_entry': 'python3 ss_diagnostics/ss_meity_mission/r1_participant_simulation_profile.py --enable-participant-local-simulation --r1-plan <R1_PART2_JSON> --g11-plan <G11_PART2_JSON> --manifest /tmp/uavsim/rescue/manifest.json',
            'teardown': './uavsim/bin/uavsim down %s --team %s' % (scenario, run_id),
        }
    return {
        'container': 'docker run --rm --network %s --volume %s:/workspace --volume %s:/evidence %s python3 -m uavsim.cli up %s --team %s --seed 17' % (
            validated['network'], ROOT, validated['evidence_volume'],
            validated['image'], scenario, run_id),
        'teardown': 'docker run --rm --network %s --volume %s:/workspace --volume %s:/evidence %s python3 -m uavsim.cli down %s --team %s' % (
            validated['network'], ROOT, validated['evidence_volume'],
            validated['image'], scenario, run_id),
    }


def activate_participant(r1: dict, g11: dict, fleet: dict, method: str,
                         method_config: dict, *, now: datetime | None = None) -> dict:
    """Activate the default-disabled local profile from participant plans."""
    if not PARTICIPANT_SIM_ENABLED:
        raise ParticipantProfileError('participant local-simulation profile disabled')
    if profile.ACTIVE is not None:
        raise ParticipantProfileError('a local activation is already in progress')
    if command_bridge.PHYSICAL_SAFETY != {
            'enabled': False, 'command_enable': False, 'dry_run': True}:
        raise ParticipantProfileError('physical command path must remain fail-closed')
    r1_valid = validate_r1_plan(r1, now=now)
    safety = validate_g11_plan(g11)
    validated = validate_method(method, method_config)
    sysids, endpoints = profile._validate_fleet(fleet)
    activation = {'operator': r1_valid['operator'], 'run_id': r1_valid['run_id'],
                  'timestamp_utc': r1['timestamp_utc'], 'expiry_utc': r1['expiry_utc'],
                  'local_only': True, 'physical_disabled': True,
                  'production_gates_untouched': True}
    profile.LOCAL_SITL_PROFILE_ENABLED = True
    context = profile.activate_local_sitl(activation, fleet, safety, now=now)
    global ACTIVE
    ACTIVE = {'scope': 'PARTICIPANT_LOCAL_SIMULATION_ONLY',
              'method': method, 'run_id': context['run_id'],
              'r1_plan_sha256': r1_valid['sha256'], 'g11_plan_sha256': digest(g11),
              'sysids': sysids, 'endpoints': endpoints,
              'commands': build_commands(r1, method, method_config, validated),
              'capabilities': list(CAPABILITIES),
              'organizer_approval_claim': False,
              'complete_task_enabled': False,
              'physical_disabled': True}
    return dict(ACTIVE)


def deactivate() -> None:
    global ACTIVE, PARTICIPANT_SIM_ENABLED
    profile.deactivate()
    profile.LOCAL_SITL_PROFILE_ENABLED = False
    PARTICIPANT_SIM_ENABLED = False
    ACTIVE = None


def _load_plan(path: Path) -> dict:
    if not path.is_file():
        raise ParticipantProfileError(f'participant plan unavailable: {path.name}')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception as exc:
        raise ParticipantProfileError(f'participant plan JSON invalid: {path.name}') from exc


def main() -> int:
    global PARTICIPANT_SIM_ENABLED
    ap = argparse.ArgumentParser(description='Participant Part 2 local simulation profile')
    ap.add_argument('--enable-participant-local-simulation', action='store_true')
    ap.add_argument('--r1-plan', required=True)
    ap.add_argument('--g11-plan', required=True)
    ap.add_argument('--manifest', default='/tmp/uavsim/rescue/manifest.json')
    ap.add_argument('--method', choices=METHODS, default=METHODS[0])
    ap.add_argument('--sitl-endpoint', action='append', default=[])
    ap.add_argument('--docker-image', default=None)
    ap.add_argument('--docker-network', default='host')
    ap.add_argument('--evidence-volume', default=None)
    args = ap.parse_args()
    if not args.enable_participant_local_simulation:
        print('refused: --enable-participant-local-simulation required', file=__import__('sys').stderr)
        return 2
    config = ({'sitl_endpoints': args.sitl_endpoint} if args.method == METHODS[0]
              else {'image': args.docker_image, 'network': args.docker_network,
                    'evidence_volume': args.evidence_volume})
    try:
        import r1_runtime_manifest as rm
        fleet = rm.load_runtime_manifest(args.manifest)
        PARTICIPANT_SIM_ENABLED = True
        try:
            ctx = activate_participant(_load_plan(Path(args.r1_plan)),
                                       _load_plan(Path(args.g11_plan)), fleet,
                                       args.method, config)
            print(json.dumps(ctx, indent=2, sort_keys=True))
        finally:
            deactivate()
            profile.LOCAL_SITL_PROFILE_ENABLED = False
        return 0
    except (ParticipantProfileError, profile.LocalProfileError,
            rm.RuntimeManifestError) as exc:
        print('refused: ' + str(exc), file=__import__('sys').stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
