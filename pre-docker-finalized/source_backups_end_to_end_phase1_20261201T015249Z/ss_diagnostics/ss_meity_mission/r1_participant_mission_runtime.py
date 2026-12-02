#!/usr/bin/env python3
"""Participant-local four-UAV mission runtime (opt-in, default-disabled).

Reuses pipeline._run_live, MeshTransport, ExternalGcsSender, GcsReceiver and
P0 wiring. Never reads official ground_truth during mission execution, never
uses Gazebo truth/pose topics, and never sends physical MAVLink commands.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path('/home/surya/pushpak_native')
EVIDENCE = ROOT / 'final_evidence'
SS = ROOT / 'ss_diagnostics/ss_meity_mission'
OPTIN_ENV = 'SS_PARTICIPANT_MISSION_ENABLED'
MISSION_ENABLED = False
ACTIVE: dict | None = None


class MissionRuntimeError(RuntimeError):
    pass


def mission_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise MissionRuntimeError(f'plan unavailable: {path.name}')
    return json.loads(path.read_text(encoding='utf-8'))


class DetectionDerivedTruth:
    """Detection identities only; no positions from organizer ground truth.

    The plain constructor remains TEST_ONLY placeholder data for offline tests.
    Production paths must use from_detections() and validate_genuine().
    """

    def __init__(self, poi_count: int):
        self.rois = [{'id': f'roi_{i}', 'appear_s': 0.0, 'enu': [0.0, 0.0],
                      'marker': {'aruco_id': i}} for i in range(poi_count)]
        self.activation = {f'roi_{i}': 0.0 for i in range(poi_count)}
        self.aruco_to_roi = {i: f'roi_{i}' for i in range(poi_count)}
        self.path = 'DETECTION_DERIVED_NO_GROUND_TRUTH_READ'
        self._genuine = False

    @classmethod
    def from_detections(cls, detections: list[dict], *, poi_count: int | None = None):
        """Build genuine detection-derived truth from observation records."""
        if not isinstance(detections, list) or not detections:
            raise MissionRuntimeError('genuine detection-derived truth required')
        if poi_count is not None and len(detections) != int(poi_count):
            raise MissionRuntimeError('detection count does not match plan')
        rois = []
        for index, item in enumerate(detections):
            if not isinstance(item, dict):
                raise MissionRuntimeError('invalid detection record')
            enu = item.get('enu')
            if (not isinstance(enu, (list, tuple)) or len(enu) < 2
                    or not all(isinstance(float(v), float) and
                               __import__('math').isfinite(float(v)) for v in enu[:2])):
                raise MissionRuntimeError('detection ENU invalid')
            appear = float(item.get('appear_s', -1.0))
            if not __import__('math').isfinite(appear) or appear < 0.0:
                raise MissionRuntimeError('detection appearance invalid')
            if tuple(float(v) for v in enu[:2]) == (0.0, 0.0) and appear == 0.0:
                raise MissionRuntimeError('placeholder detection truth rejected')
            marker = item.get('marker') or {}
            aruco = int(marker.get('aruco_id', index))
            roi_id = str(item.get('id') or item.get('roi_id') or f'roi_{index}')
            rois.append({'id': roi_id, 'appear_s': appear,
                         'enu': [float(v) for v in enu[:2]],
                         'marker': {'aruco_id': aruco}})
        obj = cls(len(rois))
        obj.rois = rois
        obj.activation = {r['id']: r['appear_s'] for r in rois}
        obj.aruco_to_roi = {r['marker']['aruco_id']: r['id'] for r in rois}
        obj._genuine = True
        return obj

    def validate_genuine(self) -> None:
        if not self._genuine:
            raise MissionRuntimeError('placeholder detection truth rejected')
        for roi in self.rois:
            if tuple(roi.get('enu', [])) == (0.0, 0.0) and roi.get('appear_s') == 0.0:
                raise MissionRuntimeError('placeholder detection truth rejected')

    def as_dict(self) -> dict:
        return {'path': self.path, 'rois': self.rois,
                'activation': self.activation, 'aruco_to_roi': self.aruco_to_roi}


def validate_gcs_endpoint(host: str, port: int) -> None:
    if host != '127.0.0.1':
        raise MissionRuntimeError('GCS endpoint must be loopback')
    if not 1024 < int(port) < 65536:
        raise MissionRuntimeError('GCS port out of range')


def start_gcs_receiver(port: int, journal: Path, image_dir: Path, duration_s: int,
                       proc_factory=None) -> Any:
    validate_gcs_endpoint('127.0.0.1', port)
    journal.parent.mkdir(parents=True, exist_ok=True)
    image_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(SS / 'external_gcs_receiver.py'),
           '--host', '127.0.0.1', '--port', str(port),
           '--journal', str(journal), '--duration', str(int(duration_s) + 60),
           '--transport', 'udp', '--image-dir', str(image_dir),
           '--label', 'LOCALHOST_GCS']
    factory = proc_factory or subprocess.Popen
    return factory(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_gcs_receiver(proc: Any | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                proc.wait(timeout=5)
    except Exception:
        pass


@contextlib.contextmanager
def participant_safe_pipeline(truth: DetectionDerivedTruth):
    """Prevent any ground-truth file read or truth-position POI planning."""
    import pipeline
    saved_load = pipeline.load_ground_truth
    saved_plan = pipeline.survey.build_survey_plan

    def no_truth_load(path):
        return truth.as_dict()

    def plan_without_truth(manifest, gt, **kwargs):
        return saved_plan(manifest, truth.as_dict(), **kwargs)

    pipeline.load_ground_truth = no_truth_load
    pipeline.survey.build_survey_plan = plan_without_truth
    try:
        yield pipeline
    finally:
        pipeline.load_ground_truth = saved_load
        pipeline.survey.build_survey_plan = saved_plan


def run_mission(*, r1_plan: dict, g11_plan: dict, fleet: dict,
                duration_s: int, evidence_dir: Path,
                gcs_port: int = 15000, archive_path: Path | None = None,
                receiver_journal: Path | None = None,
                image_dir: Path | None = None,
                now: datetime | None = None,
                proc_factory=None, pipeline_runner=None,
                executor_context: dict | None = None,
                observation_journal: Path | None = None,
                observation_run_id: str | None = None,
                observation_window_s: float = 1200.0) -> dict:
    """Compatibility adapter: delegate supported execution to the swarm manager.

    The legacy direct pipeline/GCS runtime is unsupported and fails closed.
    This function never enables command flags and never issues a command.
    """
    global ACTIVE
    if not mission_requested():
        raise MissionRuntimeError('participant mission opt-in required')

    legacy_controls = {
        'pipeline_runner': pipeline_runner,
        'proc_factory': proc_factory,
        'executor_context': executor_context,
        'archive_path': archive_path,
        'receiver_journal': receiver_journal,
        'image_dir': image_dir,
        'observation_journal': observation_journal,
        'observation_run_id': observation_run_id,
        'gcs_port': None if int(gcs_port) == 15000 else gcs_port,
        'observation_window_s': (None if float(observation_window_s) == 1200.0
                                 else observation_window_s),
    }
    supplied = [name for name, value in legacy_controls.items() if value is not None]
    if supplied:
        raise MissionRuntimeError(
            'unsupported legacy execution: %s bypass is not permitted'
            % ', '.join(sorted(supplied)))

    sys.path[:0] = [str(SS)]
    import pipeline
    import sim_command_bridge as command_bridge
    if command_bridge.PHYSICAL_SAFETY != {'enabled': False, 'command_enable': False,
                                          'dry_run': True}:
        raise MissionRuntimeError('physical command path must remain fail-closed')
    if not fleet.get('runtime_manifest'):
        raise MissionRuntimeError('validated runtime manifest required')

    count = int((r1_plan.get('capabilities') or {}).get('poi_count', 10))
    truth = DetectionDerivedTruth.from_detections(r1_plan.get('detections'), poi_count=count)
    truth.validate_genuine()

    from r1_swarm_mission_manager import MissionPlan
    import r1_complete_mission_lifecycle as lifecycle
    import r1_weighted_evaluation as evaluation

    class _FailClosedCommandGate:
        """Compatibility gate: never authorizes a command."""
        def navigate_enu(self, *args, **kwargs):
            raise MissionRuntimeError(
                'unsupported legacy execution: command dispatch unavailable')

    components = {
        'lifecycle': lifecycle,
        'detection': getattr(pipeline, 'AI_DETECTION_CONTEXT', None),
        'terrain': getattr(pipeline, 'TERRAIN_ENU_CONTEXT', None),
        'relay': getattr(pipeline, 'MESH_RELAY_CONTEXT', None),
        'battery': getattr(pipeline, 'BATTERY_MANAGER', None),
        'gcs': getattr(pipeline, 'EXTERNAL_GCS_SENDER', None),
        'evaluation': evaluation,
        'command_gate': _FailClosedCommandGate(),
    }
    plan = MissionPlan(run_id=str(r1_plan.get('run_id') or 'PARTICIPANT_RUNTIME'),
                       fleet=fleet, poi_count=count, duration_s=int(duration_s))
    now_wall = None
    if now is not None:
        effective = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
        now_wall = effective.timestamp()

    try:
        result = run_via_swarm_manager(plan, components, now_wall=now_wall)
    except Exception as exc:
        raise MissionRuntimeError(
            'unsupported legacy execution: swarm manager unavailable: %s' % exc) from exc

    if (result.get('status') == 'BLOCKED'
            or result.get('runtime_go') is not False
            or result.get('launched') is not False
            or result.get('commands_issued') is not False):
        raise MissionRuntimeError(
            'unsupported legacy execution: manager refused delegation: %s'
            % result.get('status'))

    ACTIVE = {
        'scope': 'PARTICIPANT_MISSION_RUNTIME',
        'truth': truth.path,
        'manager_status': result.get('status'),
        'mission_state': result.get('mission_state'),
        'result': result,
    }
    return {key: value for key, value in ACTIVE.items() if key != 'result'}


SWARM_COMPATIBILITY_NO_DIRECT_FLAG_BYPASS = True


def run_via_swarm_manager(plan, components, tasks=None, now_wall=None) -> dict:
    """Compatibility entry delegating to the unified manager; no flag toggling."""
    import r1_swarm_mission_manager as manager
    swarm = manager.SwarmMissionManager(plan=plan, components=components,
                                        now_wall=now_wall)
    return swarm.compatibility_run(tasks=tasks or [])


def verify_replay(archive_path: Path, *, runner=None, fleet: dict | None = None) -> dict:
    """Structured, read-only archive validation; no substring evidence claims."""
    archive = Path(archive_path)
    if not archive.is_file() or not archive.name.endswith('.tar.gz'):
        raise MissionRuntimeError('archive unavailable')
    digest = h(archive.read_bytes())
    required = ('bag/metadata.yaml', 'SHA256SUMS', 'run_info.json')
    try:
        with tarfile.open(archive, 'r:gz') as bundle:
            names = set(bundle.getnames())
            for member in required:
                if member not in names:
                    raise MissionRuntimeError(f'archive member missing: {member}')
            sums: dict[str, str] = {}
            for line in (bundle.extractfile('SHA256SUMS').read().decode('utf-8').splitlines()):
                parts = line.split()
                if len(parts) >= 2:
                    sums[parts[-1].lstrip('./')] = parts[0]
            verified = 0
            for name, expected in sums.items():
                if name.endswith('ground_truth' + '.json'):
                    continue  # never read truth data, even as an archive member
                member = name if name in names else './' + name
                if member not in names:
                    raise MissionRuntimeError(f'checksum member missing: {name}')
                data = bundle.extractfile(member).read()
                if h(data) != expected:
                    raise MissionRuntimeError(f'checksum mismatch: {name}')
                verified += 1
            metadata = bundle.extractfile('bag/metadata.yaml').read()
            info = json.loads(bundle.extractfile('run_info.json').read().decode('utf-8'))
    except MissionRuntimeError:
        raise
    except Exception as exc:
        raise MissionRuntimeError(f'archive validation failed: {exc!r}') from exc
    if not metadata.strip():
        raise MissionRuntimeError('bag metadata empty')
    if not info.get('ended_utc') or not isinstance(info.get('fleet'), list):
        raise MissionRuntimeError('run state not closed')
    fleet_sysids = sorted(int(v.get('sysid', 0)) for v in info['fleet'] if isinstance(v, dict))
    if fleet is not None:
        expected_sysids = sorted(int(v['sysid']) for v in fleet['vehicles'])
        if fleet_sysids != expected_sysids:
            raise MissionRuntimeError('archive fleet identity mismatch')
    review_code = None
    if runner is not None:
        completed = runner([str(ROOT / 'uavsim/bin/uavsim'), 'review',
                            str(archive), '--no-plot'],
                           capture_output=True, text=True, timeout=60)
        review_code = int(completed.returncode)
        if review_code != 0:
            raise MissionRuntimeError('official replay review failed')
    return {'archive': str(archive), 'archive_sha256': digest,
            'required_members_present': True, 'checksums_verified': verified,
            'ground_truth_read': False, 'run_state_closed': True,
            'fleet_sysids': fleet_sysids, 'replay_returncode': review_code,
            'replay_evidence_valid': bool(verified and metadata.strip())}
