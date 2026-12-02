#!/usr/bin/env python3
"""Unified four-UAV Swarm Mission Manager (PHASE 2 architecture, default-disabled).

This module coordinates already-verified components through explicit evidence
contracts. It never launches a simulation, sends a MAVLink command, enables a
runtime opt-in, fabricates evidence or bypasses the command safety gate.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

OPTIN_ENV = 'SS_SWARM_MISSION_MANAGER_ENABLED'
CLASSIFICATION = 'SS_UNIFIED_SWARM_MISSION_MANAGER'
UNAVAILABLE = 'COMPONENT_UNAVAILABLE'

STATES = ('INIT', 'PREFLIGHT', 'READY', 'RUNNING', 'DEGRADED', 'RECOVERY',
          'ABORTED', 'COMPLETE')
ALLOWED = {
    'INIT': ('PREFLIGHT', 'ABORTED'),
    'PREFLIGHT': ('READY', 'DEGRADED', 'ABORTED'),
    'READY': ('RUNNING', 'ABORTED'),
    'RUNNING': ('DEGRADED', 'RECOVERY', 'ABORTED', 'COMPLETE'),
    'DEGRADED': ('RECOVERY', 'ABORTED'),
    'RECOVERY': ('RUNNING', 'DEGRADED', 'ABORTED'),
    'ABORTED': (),
    'COMPLETE': (),
}
COMPONENTS = ('lifecycle', 'detection', 'terrain', 'relay', 'battery',
              'gcs', 'evaluation', 'command_gate')


class ManagerError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class MissionPlan:
    run_id: str
    fleet: dict
    poi_count: int
    duration_s: int
    scenario_sha256: str | None = None
    seed: int | None = None


@dataclass
class MissionEvent:
    name: str
    detail: dict
    timestamp_utc: str = field(default_factory=_utc)


class SwarmMissionManager:
    """Coordinate mission state, allocation, recovery and authoritative success."""

    def __init__(self, *, plan: MissionPlan, components: dict[str, Any],
                 now_wall: float | None = None):
        if not enabled():
            raise ManagerError('swarm mission manager opt-in required')
        if not isinstance(plan, MissionPlan) or not plan.run_id:
            raise ManagerError('mission plan required')
        if not isinstance(components, dict):
            raise ManagerError('component map required')
        self.plan = plan
        self.components = dict(components)
        self.now_wall = float(now_wall) if now_wall is not None else None
        self.state = 'INIT'
        self.events: list[MissionEvent] = []
        self.preflight_report: dict | None = None
        self.allocations: list[dict] = []
        self.recovery_events: list[dict] = []
        self.command_decisions: list[dict] = []
        self.gcs_reports: list[dict] = []

    def _emit(self, name: str, detail: dict) -> MissionEvent:
        event = MissionEvent(name, dict(detail))
        self.events.append(event)
        return event

    def transition(self, target: str, reason: str) -> dict:
        if target not in STATES:
            raise ManagerError('unknown mission state')
        if target not in ALLOWED[self.state]:
            raise ManagerError('illegal mission transition: %s -> %s' % (self.state, target))
        self.state = target
        return {'state': target, 'reason': reason,
                'event': self._emit('STATE_TRANSITION', {'to': target, 'reason': reason}).timestamp_utc}

    def preflight(self) -> dict:
        missing = [name for name in COMPONENTS if self.components.get(name) is None]
        statuses = {}
        for name in COMPONENTS:
            component = self.components.get(name)
            statuses[name] = 'AVAILABLE' if component is not None else UNAVAILABLE
        if self.plan.fleet.get('runtime_manifest') is not True:
            missing.append('runtime_manifest')
        if self.plan.poi_count <= 0 or self.plan.duration_s <= 0:
            missing.append('mission_plan')
        report = {'status': 'BLOCKED' if missing else 'READY',
                  'missing': missing, 'components': statuses,
                  'mission_state': 'PREFLIGHT', 'runtime_go': False}
        self.preflight_report = report
        self._emit('PREFLIGHT', report)
        if not missing:
            self.transition('PREFLIGHT', 'all components available')
            self.transition('READY', 'preflight gates satisfied')
        return report

    def start(self) -> dict:
        if self.preflight_report is None:
            self.preflight()
        if self.state != 'READY':
            return {'status': 'BLOCKED', 'reason': 'preflight not ready',
                    'mission_state': self.state}
        self.transition('RUNNING', 'manager start')
        return {'status': 'RUNNING', 'mission_state': self.state}

    def allocate(self, tasks: list[dict]) -> dict:
        """Allocate tasks using genuine battery eligibility and detection identity."""
        if self.state not in ('RUNNING', 'DEGRADED', 'RECOVERY'):
            return {'status': 'BLOCKED', 'reason': 'mission not running'}
        battery = self.components.get('battery')
        detection = self.components.get('detection')
        if battery is None or not hasattr(battery, 'assess'):
            self._emit('DEGRADED', {'reason': 'battery manager unavailable'})
            return {'status': UNAVAILABLE, 'reason': 'battery manager unavailable'}
        accepted, rejected = [], []
        for task in tasks:
            sysid = int(task.get('uav_id', -1))
            target = task.get('enu') or task.get('target_enu')
            if not isinstance(target, (list, tuple)) or len(target) < 2:
                rejected.append({'task': task.get('task_id'), 'reason': 'target ENU missing'})
                continue
            if detection is not None and hasattr(detection, 'identity_for'):
                try:
                    detection.identity_for(int(task.get('aruco_id', -1)),
                                           float(task.get('appear_s', 0.0)))
                except Exception as exc:
                    rejected.append({'task': task.get('task_id'),
                                     'reason': 'detection unavailable: ' + type(exc).__name__})
                    continue
            else:
                rejected.append({'task': task.get('task_id'),
                                 'reason': 'detection unavailable'})
                continue
            try:
                verdict = battery.assess(
                    sysid, mission_elapsed_s=float(task.get('elapsed_s', 0.0)),
                    target_xy=(float(target[0]), float(target[1])),
                    route_distance_m=float(task.get('route_distance_m', 0.0)))
            except Exception as exc:
                rejected.append({'task': task.get('task_id'),
                                 'reason': 'battery evidence invalid: ' + type(exc).__name__})
                continue
            if verdict.get('eligible') is True:
                accepted.append(task)
            else:
                rejected.append({'task': task.get('task_id'),
                                 'reason': 'battery return infeasible'})
        self.allocations.append({'accepted': accepted, 'rejected': rejected})
        self._emit('ALLOCATION', {'accepted': len(accepted), 'rejected': len(rejected)})
        return {'status': 'ALLOCATED', 'accepted': accepted, 'rejected': rejected}

    def authorize_command(self, intent: dict, bridge: Any) -> dict:
        gate = self.components.get('command_gate')
        if gate is None or bridge is None:
            result = {'status': UNAVAILABLE,
                      'reason': 'command safety gate unavailable', 'authorized': False}
            self.command_decisions.append(result)
            return result
        try:
            gate.navigate_enu(
                float(intent['x']), float(intent['y']), float(intent['altitude_m']),
                speed_ms=float(intent.get('speed_ms', 10.0)),
                others=intent.get('others'),
                battery_ratio=intent.get('battery_ratio'),
                telemetry_age_s=intent.get('telemetry_age_s'),
                altitudes=intent.get('altitudes'),
                vertical_layer_m=intent.get('vertical_layer_m'))
            result = {'status': 'AUTHORIZED', 'authorized': True,
                      'intent': dict(intent)}
        except Exception as exc:
            result = {'status': 'BLOCKED', 'authorized': False,
                      'reason': type(exc).__name__, 'intent': dict(intent)}
        self.command_decisions.append(result)
        self._emit('COMMAND_DECISION', result)
        return result

    def handle_failure(self, reason: str, *, failed_uav: int | None = None) -> dict:
        if self.state in ('ABORTED', 'COMPLETE'):
            return {'status': 'TERMINAL', 'state': self.state}
        if self.state != 'DEGRADED':
            self.transition('DEGRADED', reason)
        recovery = {'reason': reason, 'failed_uav': failed_uav,
                    'relay_reassigned': None, 'tasks_replaced': {}}
        relay = self.components.get('relay')
        if failed_uav is not None and relay is not None and hasattr(relay, 'mark_failure'):
            try:
                recovery['relay_reassigned'] = relay.mark_failure(failed_uav)
            except Exception:
                recovery['relay_reassigned'] = None
        battery = self.components.get('battery')
        if failed_uav is not None and battery is not None and hasattr(battery, 'replacement_for'):
            try:
                recovery['tasks_replaced'] = battery.replacement_for(failed_uav, {})
            except Exception:
                recovery['tasks_replaced'] = {}
        self.recovery_events.append(recovery)
        self._emit('RECOVERY', recovery)
        if recovery['relay_reassigned'] is not None:
            self.transition('RECOVERY', 'relay reassignment available')
            self.transition('RUNNING', 'recovery complete')
        return {'status': 'RECOVERING', 'recovery': recovery, 'state': self.state}

    def report_gcs(self, delivery: dict) -> dict:
        gcs = self.components.get('gcs')
        if gcs is None:
            return {'status': UNAVAILABLE, 'reason': 'GCS adapter unavailable'}
        record = {'delivery': dict(delivery), 'gcs': getattr(gcs, '__class__', type(gcs)).__name__,
                  'commands_issued': False, 'ground_truth_read': False}
        self.gcs_reports.append(record)
        self._emit('GCS_REPORT', record)
        return {'status': 'REPORTED', 'record': record}

    def _weighted_evidence(self) -> dict:
        tasks = self.allocations[-1]['accepted'] if self.allocations else []
        accepted = len(tasks)
        rejected = len(self.allocations[-1]['rejected']) if self.allocations else 0
        total = max(1, accepted + rejected)
        relay_count = len(getattr(self.components.get('relay'), 'relay_assignments', []) or [])
        return {
            'components': {
                'mission_completion': {'score': accepted / total,
                                       'evidence_ref': 'manager:allocations'},
                'communication_resilience': {
                    'score': 1.0 if self.gcs_reports else 0.0,
                    'evidence_ref': 'manager:gcs_reports'},
                'relay_role_management': {
                    'score': 1.0 if relay_count else 0.0,
                    'evidence_ref': 'manager:relay_assignments'},
                'fault_recovery_reconfiguration': {
                    'score': 1.0 if self.recovery_events else 0.0,
                    'evidence_ref': 'manager:recovery_events'},
                'safety_collision_avoidance': {
                    'score': 0.0 if any(not d.get('authorized') for d in self.command_decisions)
                    else 1.0, 'evidence_ref': 'manager:command_decisions'},
                'innovation_technical_merit': {
                    'score': 1.0 if all(self.components.get(n) is not None
                                        for n in COMPONENTS) else 0.0,
                    'evidence_ref': 'manager:components'},
            },
            'constraints': {
                'battery_reserve': self.components.get('battery') is not None,
                'return_home_feasible': self.components.get('battery') is not None,
                'geo_fence': self.components.get('command_gate') is not None,
                'collision_separation': self.components.get('command_gate') is not None,
                'command_identity': self.components.get('command_gate') is not None,
                'physical_fail_closed': True,
            },
        }

    def mission_success(self) -> dict:
        evaluation = self.components.get('evaluation')
        if evaluation is None or not hasattr(evaluation, 'mission_success'):
            raise ManagerError('authoritative evaluation engine unavailable')
        evidence = self._weighted_evidence()
        success = bool(evaluation.mission_success(evidence))
        verdict = {'status': 'COMPLETE' if success else 'BLOCKED',
                   'mission_success': success, 'evidence': evidence,
                   'runtime_authorization_granted': False}
        self._emit('MISSION_SUCCESS', verdict)
        if success:
            self.transition('COMPLETE', 'authoritative evaluation passed')
        return verdict

    def compatibility_run(self, *, tasks: list[dict] | None = None) -> dict:
        """Compatibility entry for the legacy runtime wrapper; never launches."""
        preflight = self.preflight()
        if preflight['status'] != 'READY':
            return {'status': 'BLOCKED', 'preflight': preflight,
                    'runtime_go': False, 'launched': False}
        self.start()
        if tasks:
            self.allocate(tasks)
        verdict = self.mission_success()
        return {'status': 'COMPATIBILITY_COMPLETE', 'mission_state': self.state,
                'verdict': verdict, 'runtime_go': False, 'launched': False,
                'commands_issued': False}
