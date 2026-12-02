#!/usr/bin/env python3
"""TEST ONLY: complete four-UAV mission lifecycle validation fixtures."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

BASE=Path(__file__).resolve().parent
ROOT=Path('/home/surya/pushpak_native')
sys.path.insert(0,str(BASE)); sys.path.insert(0,str(ROOT/'uavsim'))
import pipeline
import r1_complete_mission_lifecycle as life
from r1_four_uav_coordination import REQUIRED_TYPES as FLIGHT_TYPES
import r1_genuine_task_lifecycle as genuine
import r1_mesh_gcs_delivery as delivery
import r1_execution_evidence as evidence
import ss_world_geometry as wg
import sim_command_bridge as bridge
import run_offline_regressions as runner
from mission_core import GuardedMissionExecutionEngine
from core.mission.models import MissionTask

RAW=(ROOT/'final_evidence/ss_roi8live_20261125T175722Z/adapter/live/detections/'
     'uav1_frame87_73697e81174f.raw')
TMP=Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_task8_lifecycle')
TMP.mkdir(parents=True,exist_ok=True)
OUT=ROOT/'final_evidence/task8_lifecycle_offline_results.json'
RESULTS=[]


def check(n,fn):
    try: RESULTS.append({'name':n,'status':'PASS','detail':fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name':n,'status':'FAIL','detail':traceback.format_exc()})

def expect(fn,reason,exc=Exception):
    try: fn()
    except exc as e:
        assert reason in str(e),(reason,str(e))
        return {'rejected':True,'reason':str(e)}
    raise AssertionError(f'{reason} not rejected')

def fleet():
    vs=[]
    for i in range(4):
        vs.append({'name':f'ardupilot_iris_gimbal_{i}','sysid':i+1,
                   'telemetry':f'udp:127.0.0.1:{14650+10*i}',
                   'command':f'127.0.0.1:{14651+10*i}',
                   'camera_topic':f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
                   'spawn_enu':(-606.0,-15.0+6.0*i,0.195)})
    return {'runtime_manifest':True,'vehicles':vs,'gcs_pose_enu':(-615.0,0.0)}

def fresh(): return life.MissionLifecycle(fleet())

def takeoff_evidence(xyz=(0,0,15)):
    return {'position_ned':(xyz[1],xyz[0],-xyz[2]),'telemetry_age_s':1.0,
            'battery_ratio':0.8,'message_types':list(FLIGHT_TYPES),
            'verified_climb':True,
            'heartbeat':{'armed':True,'guided':True,'age_s':1.0}}

def approved(root):
    return {'approval_id':'TASK8_OFFLINE_APPROVAL','scope':'R1_SIMULATION_ONLY',
            'gates':{f'G{i}':True for i in range(1,13)},
            'verifier_id':'OFFLINE_VERIFIER','retention_root':str(root),
            'timestamp_source':'WALL_TIME','expiry_utc':'2099-01-01T00:00:00Z'}

def engine_with_task():
    eng=GuardedMissionExecutionEngine()
    mid=eng.create_mission('task8-genuine',vehicle_ids=[1,2,3,4]).mission_id
    eng.validate_mission(mid); eng.start_mission(mid)
    eng.add_task(mid,MissionTask(task_id='roi_8',task_type='survey_roi',
                                 payload={'aruco_id':8,'roi_id':'roi_8'}))
    return eng,mid

# --- tests -------------------------------------------------------------------
def t_four_manifest_validation():
    lc=fresh()
    assert len(lc.coordinator.identity['sysids'])==4
    return {'sysids':lc.coordinator.identity['sysids']}

def t_plan_validation():
    lc=fresh(); v=lc.validate_plan([(0.0,0.0),(10.0,10.0)],altitude_m=15.0,speed_ms=10.0)
    assert v['event']=='PLAN_VALIDATED'
    return {'waypoints':2}

def t_plan_speed_rejected():
    lc=fresh()
    return expect(lambda: lc.validate_plan([(0,0)],altitude_m=15.0,speed_ms=10.1),'speed above 10')

def t_plan_altitude_rejected():
    lc=fresh()
    return expect(lambda: lc.validate_plan([(0,0)],altitude_m=101.0,speed_ms=10.0),'altitude outside')

def t_staggered_takeoff():
    lc=fresh()
    lc.begin_takeoff(1,takeoff_evidence())
    lc.begin_takeoff(2,takeoff_evidence((30,0,15)),airborne_positions={1:(0,0,15)})
    assert lc.coordinator.states[3].state=='NEW'
    return {'airborne':[1,2]}

def t_continuous_separation_abort():
    lc=fresh()
    lc.begin_takeoff(1,takeoff_evidence())
    lc.begin_takeoff(2,takeoff_evidence((30,0,15)),airborne_positions={1:(0,0,15)})
    result=lc.continuous_safety({1:(0,0,-15),2:(1,1,-15)})
    assert lc.phase=='ABORTED' and '3-D separation' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_telemetry_loss_abort():
    lc=fresh()
    lc.begin_takeoff(1,takeoff_evidence())
    lc.begin_takeoff(2,takeoff_evidence((30,0,15)),airborne_positions={1:(0,0,15)})
    lc.continuous_safety({1:(0,0,-15)})
    assert lc.phase=='ABORTED' and 'telemetry loss' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_endurance_cap_abort():
    lc=fresh(); result=lc.enforce_endurance(1081.0,0.8)
    assert lc.phase=='ABORTED' and 'sortie cap' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_planning_budget_abort():
    lc=fresh(); lc.enforce_endurance(865.0,0.8)
    assert 'planning budget' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_mission_deadline_abort():
    lc=fresh(); lc.enforce_mission_deadline(2701.0)
    assert 'deadline' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_battery_reserve_abort():
    lc=fresh(); lc.enforce_endurance(100.0,0.2)
    assert 'battery reserve' in lc.aborted['reason']
    return {'abort':lc.aborted['reason']}

def t_recovery_targets_all_four():
    lc=fresh(); targets=lc.recovery_targets()
    assert set(targets)=={1,2,3,4}
    for sid in range(1,5):
        assert targets[sid]['target_enu']==tuple(float(v) for v in fleet()['vehicles'][sid-1]['spawn_enu'])
        assert targets[sid]['rtl_used'] is False
    return {'sysids':sorted(targets),'rtl':False}

def t_landing_correct_identity():
    lc=fresh()
    evidence={'source':'INDEPENDENT','uav_id':2,'wall_time':time.time(),
              'at_pad':True,'rtl_used':False}
    verdict=lc.verify_landing(2,evidence)
    assert verdict['landing_verified'] is True
    return verdict

def t_landing_wrong_identity_rejected():
    lc=fresh(); verdict=lc.verify_landing(3,{'source':'INDEPENDENT','uav_id':2,
        'wall_time':time.time(),'at_pad':True,'rtl_used':False})
    assert verdict['landing_verified'] is False and 'IDENTITY' in verdict['reason']
    return verdict

def t_landing_missing_evidence_rejected():
    lc=fresh(); verdict=lc.verify_landing(1,None)
    assert verdict['reason']=='NO_INDEPENDENT_LANDING_EVIDENCE'
    return verdict

def t_landing_stale_rejected():
    lc=fresh(); verdict=lc.verify_landing(1,{'source':'INDEPENDENT','uav_id':1,
        'wall_time':time.time()-60,'at_pad':True,'rtl_used':False})
    assert verdict['reason']=='STALE_LANDING_EVIDENCE'
    return verdict

def t_mission_success_partial_rejected():
    lc=fresh(); verdict=lc.mission_success(closure=None)
    assert verdict['detail']['success'] is False
    return {'success':False}

def t_mission_success_all_criteria():
    lc=fresh()
    for i in range(1,5):
        lc.task_results[f'roi_{i}']={'completion':{'status':'COMPLETION_VERIFIED'},'uav_id':i}
        lc.delivery_results[f'pkt_{i}']={'status':'PASS'}
        lc.landing_results[i]={'landing_verified':True}
    constraints={k:True for k in ('battery_reserve','return_home_feasible','geo_fence',
                                  'collision_separation','command_identity','physical_fail_closed')}
    verdict=lc.mission_success(closure={'complete':True},constraints=constraints)
    assert verdict['detail']['success'] is True and lc.phase=='COMPLETE'
    return {'success':True,'criteria':verdict['detail']['criteria']}

def t_archive_incomplete_preservation():
    lc=fresh(); run=TMP/'incomplete_run'
    (run/'bag').mkdir(parents=True,exist_ok=True)
    (run/'bag/metadata.yaml').write_text('duration_s: 1\n')
    verdict=lc.archive(run,TMP/'evidence_archive')
    assert verdict['complete'] is False and 'preservation' in verdict
    assert (run/'bag/metadata.yaml').exists()
    return {'complete':False,'preserved':True}

def t_delivery_sla_integration():
    os.environ[delivery.OPTIN_ENV]='1'; os.environ[life.OPTIN_ENV]='1'
    image=b'TEST_ONLY_task8_image'
    obs={'observation_id':'obs8','event_id':'obs8','uav_id':1,'roi_id':'roi_8',
         'raw_image_sha256':hashlib.sha256(image).hexdigest()}
    packet=delivery.build_packet(obs,image,fleet(),packet_id='pkt-task8',
                                 detection_wall_time=100.0,created_wall_time=100.2,now=100.3)
    receipt={'packet_id':'pkt-task8','uav_id':1,'image_sha256':packet['image_sha256'],
             'gcs_received_wall_time':104.0,'receipt_verification':'LOCAL_LOOPBACK'}
    lc=fresh()
    verdict=lc.integrate_delivery(packet,receipt,100.0,now=104.01)
    assert verdict['detail']['status']=='PASS'
    return {'status':verdict['detail']['status']}

def t_genuine_task_integration():
    os.environ[genuine.OPTIN_ENV]='1'; os.environ[life.OPTIN_ENV]='1'
    data=RAW.read_bytes()
    markers,_=pipeline.detect(data,'bgr8',640,480)
    frame={'data':data,'sha256':hashlib.sha256(data).hexdigest(),'uav_id':1,
           'camera_id':0,'topic':fleet()['vehicles'][0]['camera_topic'],
           'wall_time':time.time(),'sim_time_s':100.0,'roi_id':'roi_8',
           'corners':markers[0][1],'event_id':'task8-genuine-obs',
           'provenance':{'source':genuine.PROVENANCE_SOURCE,
                         'detector_parameters':{'dictionary':'DICT_4X4_50'}}}
    eng,mid=engine_with_task()
    root=TMP/'task8_evidence'; root.mkdir(parents=True,exist_ok=True)
    snap=wg.make_immutable_snapshot(wg.WorldGeometry(),mission_id=mid,attempt=1,
                                    source_hash='a'*64).record()
    path=root/'evidence.json'; stamp=time.time()
    rec=evidence.create_v2_evidence_file(path,mission_id=mid,task_id='roi_8',
        uav_id=1,attempt=1,executor_id='OFFLINE_EXECUTOR',executor_version='OFFLINE_V0',
        producer_id='OFFLINE_PRODUCER',verifier_id='OFFLINE_VERIFIER',
        verifier_status='VERIFIED',roi_id='roi_8',started_at=stamp-1,completed_at=stamp,
        timestamp_source='WALL_TIME',clock_domain='WALL_TIME',
        raw_camera_refs=['OFFLINE://raw/roi_8'],roi_detection_refs=['OFFLINE://roi/roi_8'],
        gps_refs=[],evidence_file_path=str(path),retention_root=str(root),
        geometry_snapshot=snap,classification=evidence.V2_PRODUCTION_CLASSIFICATION,
        coverage={'covered_cells':1,'total_cells':1,'unvisited_cells':0,
                  'claimed_complete_coverage':False})
    rec['observation_event_ids']=['task8-genuine-obs']; rec['canonical_sha256']=evidence.v2_digest(rec)
    path.write_text(json.dumps(rec,sort_keys=True,separators=(',',':'))+'\n')
    lc=fresh()
    result=lc.integrate_task(frame,eng,mid,'roi_8',expected_uav_id=1,
                             retention_root=root,approval=approved(root),
                             v2_path=path,seen_event_ids=set())
    assert result['detail']['status']=='COMPLETION_VERIFIED'
    return {'status':result['detail']['status']}

def t_physical_safety():
    assert bridge.PHYSICAL_SAFETY=={'enabled':False,'command_enable':False,'dry_run':True}
    return {'physical':'blocked'}

def t_official_files():
    world=hashlib.sha256((ROOT/'uavsim/build/worlds/rescue.sdf').read_bytes()).hexdigest()
    scenario=hashlib.sha256((ROOT/'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world=='83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario=='05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world':world,'scenario':scenario}

def t_default_disabled():
    os.environ.pop(life.OPTIN_ENV,None)
    assert life.ENABLED is False and life.requested() is False
    return {'default':'disabled'}

def t_runner_includes_suite():
    names=[n for n,_ in runner.TESTS]
    assert 'r1_task8_lifecycle' in names
    assert runner.EXPECTED_CHECKS['r1_task8_lifecycle']==25
    return {'suite_count':len(names)}

CASES=[
 ('four_manifest_validation',t_four_manifest_validation),
 ('plan_validation',t_plan_validation),
 ('plan_speed_rejected',t_plan_speed_rejected),
 ('plan_altitude_rejected',t_plan_altitude_rejected),
 ('staggered_takeoff',t_staggered_takeoff),
 ('continuous_separation_abort',t_continuous_separation_abort),
 ('telemetry_loss_abort',t_telemetry_loss_abort),
 ('endurance_cap_abort',t_endurance_cap_abort),
 ('planning_budget_abort',t_planning_budget_abort),
 ('mission_deadline_abort',t_mission_deadline_abort),
 ('battery_reserve_abort',t_battery_reserve_abort),
 ('recovery_targets_all_four',t_recovery_targets_all_four),
 ('landing_correct_identity',t_landing_correct_identity),
 ('landing_wrong_identity_rejected',t_landing_wrong_identity_rejected),
 ('landing_missing_evidence_rejected',t_landing_missing_evidence_rejected),
 ('landing_stale_rejected',t_landing_stale_rejected),
 ('mission_success_partial_rejected',t_mission_success_partial_rejected),
 ('mission_success_all_criteria',t_mission_success_all_criteria),
 ('archive_incomplete_preservation',t_archive_incomplete_preservation),
 ('delivery_sla_integration',t_delivery_sla_integration),
 ('genuine_task_integration',t_genuine_task_integration),
 ('physical_safety',t_physical_safety),
 ('official_files',t_official_files),
 ('default_disabled',t_default_disabled),
 ('runner_includes_suite',t_runner_includes_suite),
]
for n,fn in CASES: check(n,fn)
for key in (life.OPTIN_ENV,genuine.OPTIN_ENV,delivery.OPTIN_ENV): os.environ.pop(key,None)
OUT.write_text(json.dumps({'classification':'TEST_ONLY',
 'tests':RESULTS,'summary':{'count':len(RESULTS),
 'passed':sum(1 for r in RESULTS if r['status']=='PASS'),
 'failed':sum(1 for r in RESULTS if r['status']=='FAIL')}},indent=2,sort_keys=True))
for item in RESULTS: print(item['status'],item['name'],str(item['detail'])[:170])
print('TOTAL',len(RESULTS),'PASS',sum(1 for r in RESULTS if r['status']=='PASS'),
      'FAIL',sum(1 for r in RESULTS if r['status']=='FAIL'))
if any(item['status']!='PASS' for item in RESULTS): raise SystemExit(1)
