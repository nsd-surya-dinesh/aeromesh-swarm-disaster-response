#!/usr/bin/env python3
""" participant-owned mission execution adapter.

Connects SwarmMissionManager preflight to pipeline.run_live() using an explicit
simulation authorization token. It never enables command flags, never enables
AI/Gemini/relay/battery/mission opt-ins and never claims mission acceptance.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pipeline
import r1_participant_p0_integration as p0
import r1_participant_simulation_profile as participant
import r1_swarm_mission_manager as manager
import sim_command_bridge as command_bridge


CLASSIFICATION = 'PARTICIPANT_SIMULATION_EXECUTION_NOT_ACCEPTANCE'


class OrchestratorError(RuntimeError):
    pass


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, indent=2, sort_keys=True, default=str), encoding='utf-8')


def _append(path: Path, obj: dict) -> None:
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(obj, sort_keys=True, default=str) + '\n')


def execute(*, r1_plan: dict, g11_plan: dict, fleet: dict,
            duration_s: int, evidence_dir: Path | str, authorization: Any,
            components: dict[str, Any], tasks: list[dict] | None = None,
            now: datetime | None = None) -> dict:
    """Execute one bounded participant simulation after manager preflight READY."""
    out = Path(evidence_dir)
    out.mkdir(parents=True, exist_ok=True)
    events_path = out / 'manager_events.jsonl'
    errors_path = out / 'errors.jsonl'
    _write(out / 'authorization.json', {
        'generated_utc': _utc(), 'authorization': str(authorization),
        'classification': CLASSIFICATION})

    if authorization is None:
        raise OrchestratorError('simulation authorization token required')
    if command_bridge.PHYSICAL_SAFETY != {'enabled': False, 'command_enable': False,
                                          'dry_run': True}:
        raise OrchestratorError('physical command path must remain fail-closed')
    try:
        auth = authorization.validate(fleet=fleet)
    except Exception as exc:
        _append(errors_path, {'utc': _utc(), 'stage': 'authorization',
                              'error': type(exc).__name__, 'detail': str(exc)})
        raise OrchestratorError('invalid simulation authorization: ' + str(exc)) from exc
    _append(events_path, {'utc': _utc(), 'event': 'AUTHORIZED', 'verdict': auth})

    if not isinstance(components, dict) or not components:
        raise OrchestratorError('manager components required')
    poi_count = int((r1_plan.get('capabilities') or {}).get('poi_count', 10))
    plan = manager.MissionPlan(
        run_id=str(r1_plan.get('run_id') or 'PARTICIPANT_RUNTIME'),
        fleet=fleet, poi_count=poi_count, duration_s=int(duration_s),
        scenario_sha256=r1_plan.get('scenario_sha256'), seed=r1_plan.get('seed'))
    swarm = manager.SwarmMissionManager(plan=plan, components=components,
                                        now_wall=now.timestamp() if now else None)
    preflight = swarm.preflight()
    _write(out / 'preflight.json', {'generated_utc': _utc(), 'preflight': preflight,
                                    'classification': CLASSIFICATION})
    _append(events_path, {'utc': _utc(), 'event': 'PREFLIGHT', 'report': preflight})
    if preflight.get('status') != 'READY':
        _append(errors_path, {'utc': _utc(), 'stage': 'preflight',
                              'error': 'PREFLIGHT_NOT_READY', 'detail': preflight})
        raise OrchestratorError('manager preflight not READY: %s' % preflight.get('status'))

    start = swarm.start()
    if start.get('status') != 'RUNNING':
        raise OrchestratorError('manager start refused: %s' % start.get('status'))
    _append(events_path, {'utc': _utc(), 'event': 'START', 'report': start})
    if tasks:
        allocation = swarm.allocate(tasks)
        _append(events_path, {'utc': _utc(), 'event': 'ALLOCATION', 'report': allocation})

    safety = participant.validate_g11_plan(g11_plan)
    p0_result = None
    started = _utc()
    _write(out / 'mission_start.json', {'utc': started, 'classification': CLASSIFICATION,
                                        'run_id': plan.run_id, 'status': 'MISSION_EXECUTION_START'})
    try:
        p0_result = p0.activate_p0(r1_plan, g11_plan, fleet,
                                   evidence_dir=out / 'p0', now=now,
                                   authorization=authorization)
        _append(events_path, {'utc': _utc(), 'event': 'P0_WIRED', 'report': p0_result})
        result = pipeline.run_live(
            int(duration_s), out / 'live', None, safety_config=safety,
            fleet=fleet, executor_context={'manager': swarm, 'orchestrator': CLASSIFICATION},
            authorization=authorization)
    except Exception as exc:
        _append(errors_path, {'utc': _utc(), 'stage': 'execution',
                              'error': type(exc).__name__, 'detail': str(exc)})
        try:
            swarm.handle_failure(type(exc).__name__)
        except Exception:
            pass
        _append(events_path, {'utc': _utc(), 'event': 'FAILURE',
                              'error': type(exc).__name__, 'detail': str(exc)})
        raise
    else:
        _append(events_path, {'utc': _utc(), 'event': 'EXECUTION_RETURNED',
                              'status': 'SIMULATION_RESULT_NOT_ACCEPTANCE'})
        _write(out / 'execution_result.json', {
            'generated_utc': _utc(), 'classification': CLASSIFICATION,
            'mission_success': None, 'runtime_authorization_granted': False,
            'result': result})
        return {'status': 'SIMULATION_EXECUTION_COMPLETE',
                'classification': CLASSIFICATION, 'manager_state': swarm.state,
                'mission_success': None, 'runtime_authorization_granted': False}
    finally:
        if p0_result is not None:
            p0.deactivate_p0()
        _write(out / 'termination.json', {
            'generated_utc': _utc(), 'classification': CLASSIFICATION,
            'manager_state': swarm.state, 'commands_issued': False,
            'runtime_authorization_granted': False})
