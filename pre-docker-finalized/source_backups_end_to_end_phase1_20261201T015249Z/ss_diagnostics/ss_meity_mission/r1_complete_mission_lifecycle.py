#!/usr/bin/env python3
"""SS-owned complete four-UAV mission lifecycle boundary (default-disabled).

Integrates existing Task 5 coordination, Task 6 genuine detection/completion and
Task 7 delivery/SLA without sending commands or reading ground truth. Every
completion and mission-success decision is fail-closed.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from r1_four_uav_coordination import FleetCoordinator, strict_separation
from r1_genuine_task_lifecycle import validate_frame, guard_assignment, guard_completion, panel_status
from r1_mesh_gcs_delivery import sla as delivery_sla
from r1_shutdown_capture import verify_closure, preserve_incomplete
from r1_meity_config import (MAX_ALTITUDE_M, MAX_SPEED_MS, MIN_SEPARATION_M,
                             MISSION_DEADLINE_S, CONSERVATIVE_FLIGHT_CAP_S,
                             PLANNING_BUDGET_S, BATTERY_RESERVE, MIN_ALTITUDE_M)
from mission_core import MAX_TELEMETRY_AGE_S

OPTIN_ENV='SS_COMPLETE_MISSION_LIFECYCLE'
ENABLED=False
PHASES=('PLANNING','TAKEOFF','SURVEY','RECOVERY','LANDING','COMPLETE','ABORTED')


class LifecycleError(RuntimeError):
    pass


def requested()->bool:
    return os.environ.get(OPTIN_ENV)=='1'


def _finite(*values):
    for value in values:
        try: number=float(value)
        except (TypeError,ValueError) as exc: raise LifecycleError('non-numeric mission field') from exc
        if not math.isfinite(number): raise LifecycleError('NaN or infinity in mission field')


@dataclass
class MissionLifecycle:
    fleet: dict
    coordinator: FleetCoordinator = field(init=False)
    phase: str='PLANNING'
    started_monotonic: float=field(default_factory=time.monotonic)
    aborted: dict|None=None
    task_results: dict[str,dict]=field(default_factory=dict)
    delivery_results: dict[str,dict]=field(default_factory=dict)
    landing_results: dict[int,dict]=field(default_factory=dict)
    audit: list[dict]=field(default_factory=list)

    def __post_init__(self):
        self.coordinator=FleetCoordinator(self.fleet)

    def _log(self,event,detail):
        row={'utc':datetime.now(timezone.utc).isoformat(),'event':event,
             'phase':self.phase,'detail':detail,'commands_issued':False}
        self.audit.append(row)
        return row

    def validate_plan(self,waypoints:list[tuple[float,float]], *,
                      altitude_m:float, speed_ms:float)->dict:
        if self.phase!='PLANNING':
            raise LifecycleError('plan validation only in PLANNING phase')
        _finite(altitude_m,speed_ms)
        if not MIN_ALTITUDE_M<=float(altitude_m)<=MAX_ALTITUDE_M:
            raise LifecycleError('waypoint altitude outside envelope')
        if not 0<float(speed_ms)<=MAX_SPEED_MS:
            raise LifecycleError('waypoint speed above 10 m/s')
        for point in waypoints:
            if not isinstance(point,(list,tuple)) or len(point)<2:
                raise LifecycleError('malformed waypoint')
            _finite(point[0],point[1])
        return self._log('PLAN_VALIDATED',{'waypoints':len(waypoints),
                                           'altitude_m':float(altitude_m),
                                           'speed_ms':float(speed_ms)})

    def begin_takeoff(self,sysid:int,evidence:dict,*,airborne_positions=None)->dict:
        if self.phase not in ('PLANNING','TAKEOFF'):
            raise LifecycleError('takeoff phase invalid')
        if self.aborted:
            raise LifecycleError('mission aborted: '+str(self.aborted['reason']))
        self.phase='TAKEOFF'
        verdict=self.coordinator.authorize_takeoff(sysid,evidence,
                                                   airborne_positions=airborne_positions)
        return self._log('STAGGERED_TAKEOFF',verdict['detail'])

    def continuous_safety(self,positions:dict,speeds:dict|None=None,
                          telemetry_ages:dict|None=None)->dict:
        if self.aborted:
            raise LifecycleError('mission aborted: '+str(self.aborted['reason']))
        result=self.coordinator.check_continuous(positions,speeds=speeds,
                                                 telemetry_ages=telemetry_ages)
        if result['event']=='SAFE_ABORT':
            self.abort(result['detail']['reason'])
        return result

    def integrate_task(self,frame:dict,engine:Any,mission_id:str,task_id:str,
                       *,expected_uav_id:int,retention_root:Path,
                       approval:dict,v2_path:Path,
                       seen_event_ids:set|None=None)->dict:
        if not requested():
            raise LifecycleError('complete lifecycle integration disabled')
        observation=validate_frame(frame,fleet=self.fleet,now_wall=time.time(),
                                   seen_event_ids=seen_event_ids or set())
        assignment=guard_assignment(observation,task_id,engine=engine,
                                    mission_id=mission_id,
                                    expected_uav_id=expected_uav_id)
        completion=guard_completion(
            engine,mission_id=mission_id,task_id=task_id,uav_id=expected_uav_id,
            attempt=1,evidence_path=v2_path,approval=approval,
            retention_root=retention_root,
            observed_event_ids=[observation['observation_id']],fleet=self.fleet)
        self.task_results[task_id]={'assignment':assignment,'completion':completion,
                                    'uav_id':expected_uav_id}
        return self._log('TASK_LIFECYCLE_COMPLETE',{'task_id':task_id,
                                                    'status':completion['status']})

    def integrate_delivery(self,packet:dict,receipt:dict,detection_wall_time:float,
                           *,ack_wall_time:float|None=None,hop_events:list|None=None,
                           now:float|None=None)->dict:
        verdict=delivery_sla(detection_wall_time,receipt,packet,
                             ack_wall_time=ack_wall_time,hop_events=hop_events,
                             now=now)
        self.delivery_results[packet['packet_id']]=verdict
        return self._log('DELIVERY_SLA',{'packet_id':packet['packet_id'],
                                         'status':verdict['status'],
                                         'latency_s':verdict['detection_to_gcs_receipt_s']})

    def enforce_endurance(self,elapsed_s:float,battery_ratio:float,
                          *,now:float|None=None)->dict:
        _finite(elapsed_s,battery_ratio)
        if not 0<=float(battery_ratio)<=1:
            raise LifecycleError('battery ratio invalid')
        if float(elapsed_s)>CONSERVATIVE_FLIGHT_CAP_S:
            return self.abort('18-minute sortie cap exceeded')
        if float(elapsed_s)>PLANNING_BUDGET_S:
            return self.abort('planning budget exceeded')
        if float(elapsed_s)>MISSION_DEADLINE_S:
            return self.abort('45-minute mission deadline exceeded')
        if float(battery_ratio)<=BATTERY_RESERVE:
            return self.abort('battery reserve exhausted')
        return {'status':'PASS','elapsed_s':float(elapsed_s),
                'battery_ratio':float(battery_ratio),
                'sortie_cap_s':CONSERVATIVE_FLIGHT_CAP_S,
                'mission_deadline_s':MISSION_DEADLINE_S}

    def enforce_mission_deadline(self,elapsed_s:float)->dict:
        _finite(elapsed_s)
        if float(elapsed_s)>MISSION_DEADLINE_S:
            return self.abort('45-minute mission deadline exceeded')
        return {'status':'PASS','elapsed_s':float(elapsed_s),
                'mission_deadline_s':MISSION_DEADLINE_S}

    def recovery_targets(self)->dict:
        if self.aborted:
            raise LifecycleError('mission aborted: '+str(self.aborted['reason']))
        self.phase='RECOVERY'
        targets={}
        for sid,vehicle in self.coordinator.states.items():
            spawn=self.coordinator.spawns[sid]
            _finite(*spawn[:2])
            targets[sid]={'target_enu':spawn,'source':'canonical manifest spawn_enu',
                          'rtl_used':False}
            self.coordinator.recovery_target(sid)
        return self._log('RECOVERY_TARGETS',targets)['detail']

    def verify_landing(self,sysid:int,evidence:dict|None)->dict:
        if not isinstance(evidence,dict) or evidence.get('source')!='INDEPENDENT':
            result={'landing_verified':False,'reason':'NO_INDEPENDENT_LANDING_EVIDENCE'}
        elif evidence.get('uav_id')!=int(sysid):
            result={'landing_verified':False,'reason':'LANDING_UAV_IDENTITY_MISMATCH'}
        elif evidence.get('rtl_used'):
            result={'landing_verified':False,'reason':'RTL_PROHIBITED'}
        else:
            age=time.time()-float(evidence.get('wall_time',float('-inf')))
            if not math.isfinite(age) or age< -1.0 or age>MAX_TELEMETRY_AGE_S:
                result={'landing_verified':False,'reason':'STALE_LANDING_EVIDENCE'}
            else:
                result={'landing_verified':bool(evidence.get('at_pad')),
                        'reason':None if evidence.get('at_pad') else 'NOT_AT_OWN_PAD'}
        self.landing_results[int(sysid)]=result
        return result

    def abort(self,reason:str)->dict:
        self.phase='ABORTED'
        self.aborted={'reason':reason,'utc':datetime.now(timezone.utc).isoformat(),
                      'commands_issued':False,'rtl_used':False}
        return self._log('SAFE_ABORT',self.aborted)

    def mission_success(self,*,closure:dict|None=None,constraints:dict|None=None)->dict:
        import sim_command_bridge as bridge
        physical_fail_closed = (bridge.PHYSICAL_SAFETY ==
                                {'enabled': False, 'command_enable': False, 'dry_run': True}
                                and not bridge.SIM_COMMAND_ENABLED)
        criteria={
          'no_abort':self.aborted is None,
          'all_tasks_verified':len(self.task_results)==4 and all(
              r['completion']['status']=='COMPLETION_VERIFIED'
              for r in self.task_results.values()),
          'all_deliveries_within_sla':len(self.delivery_results)>=4 and all(
              r['status']=='PASS' for r in self.delivery_results.values()),
          'all_landings_verified':len(self.landing_results)==4 and all(
              r['landing_verified'] for r in self.landing_results.values()),
          'archive_closed':bool(closure and closure.get('complete')),
          'physical_safety':physical_fail_closed,
        }
        import r1_weighted_evaluation as weighted
        resolved = dict(constraints or {})
        resolved.setdefault('physical_fail_closed', physical_fail_closed)
        evidence = weighted.from_legacy_criteria(
            criteria, evidence_ref='LEGACY_LIFECYCLE', constraints=resolved)
        verdict = weighted.evaluate(evidence)
        success = bool(verdict['complete'])
        if success:
            self.phase='COMPLETE'
        return self._log('MISSION_SUCCESS_EVALUATION',
                         {'criteria':criteria,'success':success,'evaluation':verdict})

    def archive(self,run_dir:Path,evidence_dir:Path)->dict:
        verdict=verify_closure(run_dir)
        if not verdict['complete']:
            verdict['preservation']=preserve_incomplete(
                run_dir,evidence_dir,'complete lifecycle closure incomplete')
        self._log('ARCHIVE_CHECK',verdict)
        return verdict
