#!/usr/bin/env python3
"""TEST ONLY: mesh relay, ACK and GCS delivery verification fixtures."""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parent
ROOT=Path('/home/surya/pushpak_native')
sys.path.insert(0,str(BASE))
import r1_mesh_gcs_delivery as delivery
import mesh_transport as meshmod
import sim_command_bridge as bridge
import run_offline_regressions as runner

OUT=ROOT/'final_evidence/task7_mesh_gcs_offline_results.json'
RESULTS=[]
IMAGE=b'TEST_ONLY_detection_image_payload'


def check(name,fn):
    try: RESULTS.append({'name':name,'status':'PASS','detail':fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name':name,'status':'FAIL','detail':traceback.format_exc()})

def expect(fn,reason,exc=Exception):
    try: fn()
    except exc as error:
        assert reason in str(error),(reason,str(error))
        return {'rejected':True,'reason':str(error)}
    raise AssertionError(f'{reason} not rejected')

def fleet():
    vehicles=[]
    for i in range(4):
        vehicles.append({'name':f'ardupilot_iris_gimbal_{i}','sysid':i+1,
                         'telemetry':f'udp:127.0.0.1:{14650+10*i}',
                         'command':f'127.0.0.1:{14651+10*i}',
                         'camera_topic':f'/uav{i+1}/camera',
                         'spawn_enu':(-606.0,-15.0+6.0*i,0.195)})
    return {'runtime_manifest':True,'vehicles':vehicles,'gcs_pose_enu':(-615.0,0.0)}

def observation(uav=1):
    return {'observation_id':'obs-task7','event_id':'obs-task7','uav_id':uav,
            'roi_id':'roi_8','raw_image_sha256':hashlib.sha256(IMAGE).hexdigest()}

def mesh(counter=None, nodes=None):
    state={'t':100.2}
    def clock():
        value=state['t']; state['t']+=0.1; return value
    points=nodes or {'uav1':(0.0,0.0),'relay1':(80.0,0.0),
                     'relay2':(160.0,0.0),'GCS':(240.0,0.0)}
    return meshmod.MeshTransport(points,ber=0.0,seed=7,clock=clock,
                                 clock_source='WALL_TIME'),state

def packet(uav=1, detection=100.0, created=100.2):
    return delivery.build_packet(observation(uav),IMAGE,fleet(),packet_id='pkt-task7',
                                 detection_wall_time=detection,
                                 created_wall_time=created,now=100.3)

def ack(packet_value, *, nonce=1, receiver='GCS', stamp=104.0, status='ACK_CORRELATED'):
    return {'packet_id':packet_value['packet_id'],
            'transfer_id':packet_value['packet_id'],
            'uav_id':packet_value['uav_id'],
            'source_node':packet_value['source_node'],
            'origin_source_node':packet_value['source_node'],
            'receiver_id':receiver,'status':status,
            'image_sha256':packet_value['image_sha256'],
            'attempt_nonce':nonce,'gcs_received_wall_time':stamp}

def receipt(packet_value, *, stamp=104.0, verification='LOCAL_LOOPBACK'):
    return {'packet_id':packet_value['packet_id'],'uav_id':packet_value['uav_id'],
            'image_sha256':packet_value['image_sha256'],
            'gcs_received_wall_time':stamp,'receipt_verification':verification}

# --- tests -------------------------------------------------------------------
def t_three_hop_delivery():
    m,_=mesh(); p=packet()
    result=delivery.forward(m,p)
    assert result['status']=='DELIVERED' and len(result['hop_events'])>=3
    assert result['hop_validation']['all_hops_within_limit'] is True
    return {'hops':len(result['hop_events']),'path_nodes':4}

def t_ack_correlation():
    p=packet()
    verdict=delivery.correlate_ack(ack(p),p,now=104.01)
    assert verdict['status']=='ACK_VERIFIED'
    return verdict

def t_wrong_ack_packet_rejected():
    p=packet(); a=ack(p); a['packet_id']='other'
    return expect(lambda: delivery.correlate_ack(a,p,now=104.01),'ACK packet_id mismatch')

def t_wrong_ack_receiver_rejected():
    p=packet(); a=ack(p,receiver='OTHER')
    return expect(lambda: delivery.correlate_ack(a,p,now=104.01),'ACK receiver mismatch')

def t_duplicate_ack_rejected():
    p=packet(); a=ack(p,stamp=90.0)
    return expect(lambda: delivery.correlate_ack(a,p,now=104.0),'stale or replayed ACK')

def t_malformed_ack_rejected():
    p=packet(); a=ack(p); a['status']='SENT_ONLY'
    return expect(lambda: delivery.correlate_ack(a,p,now=104.01),'ACK not correlated')

def t_packet_corruption_hash_rejected():
    m,_=mesh(); p=packet(); p['frames'][0]['chunk_sha256']='a'*64
    result=delivery.forward(m,p)
    assert result['status']=='FAILED' and result['failures']
    return {'status':result['status'],'failures':result['failures'][:1]}

def t_missing_relay_rejected():
    m,_=mesh(nodes={'uav1':(0.0,0.0),'GCS':(240.0,0.0)})
    result=delivery.forward(m,packet())
    assert result['status']=='FAILED'
    return {'status':result['status']}

def t_link_loss_observable():
    m,_=mesh(); m.set_link_disturbance('uav1','relay1',1.0,'TEST_ONLY_LINK_LOSS',timestamp=100.0)
    result=delivery.forward(m,packet())
    assert result['status']=='FAILED' and result['failures']
    return {'failed_link':result['failures'][0]['failed_link']}

def t_expired_packet_rejected():
    m,_=mesh(); p=packet(); p['frames'][0]['expires_time']=99.0
    result=delivery.forward(m,p)
    assert result['status']=='FAILED'
    return {'status':result['status']}

def t_out_of_order_hops_rejected():
    bad=[{'sent_at':103.0,'received_at':102.0,'forwarded_at':104.0}]
    return expect(lambda: __import__('delivery_metrics').latency_measurement(
        100.0,100.2,104.0,104.1,hop_events=bad,clock_source='WALL_TIME'),
        'hop timestamps are not ordered')

def t_duplicate_packet_suppression():
    m,_=mesh(); p=packet()
    first=m.send(p['frames'][0],'uav1','GCS',1)
    second=m.send(p['frames'][0],'uav1','GCS',1)
    assert first.get('status')=='MODEL_DELIVERED' and second.get('status')=='DUPLICATE'
    return {'first':first['status'],'second':second['status']}

def t_wrong_uav_identity_rejected():
    return expect(lambda: packet(uav=9),'wrong UAV identity')

def t_wrong_destination_rejected():
    m,_=mesh(); p=packet()
    return expect(lambda: delivery.forward(m,p,dst='OTHER'),'wrong source or destination')

def t_gcs_receipt_timestamp_required():
    p=packet(); r=receipt(p); r.pop('gcs_received_wall_time')
    return expect(lambda: delivery.gcs_receipt(r,p),'actual GCS receipt timestamp missing')

def t_sla_pass():
    os.environ[delivery.OPTIN_ENV]='1'
    p=packet(); m,hops=mesh(); forwarded=delivery.forward(m,p)
    verdict=delivery.sla(100.0,receipt(p),p,ack_wall_time=104.1,
                         hop_events=forwarded['hop_events'], now=104.01)
    assert verdict['status']=='PASS' and verdict['detection_to_gcs_receipt_s']<=10.0
    return {'latency_s':verdict['detection_to_gcs_receipt_s']}

def t_sla_fail_above_10s():
    os.environ[delivery.OPTIN_ENV]='1'
    p=packet()
    verdict=delivery.sla(100.0,receipt(p,stamp=115.0),p,ack_wall_time=115.1,now=115.01)
    assert verdict['status']=='FAIL'
    return {'latency_s':verdict['detection_to_gcs_receipt_s']}

def t_sla_uses_gcs_not_ack_time():
    os.environ[delivery.OPTIN_ENV]='1'
    p=packet()
    verdict=delivery.sla(100.0,receipt(p,stamp=104.0),p,ack_wall_time=120.0,now=104.01)
    assert verdict['status']=='PASS' and verdict['detection_to_gcs_receipt_s']<10
    return {'receipt_latency':verdict['detection_to_gcs_receipt_s'],
            'ack_time_ignored':True}

def t_delivery_summary():
    os.environ[delivery.OPTIN_ENV]='1'
    p=packet(); m,_=mesh(); forwarded=delivery.forward(m,p)
    acknowledged=delivery.correlate_ack(ack(p),p,now=104.01)
    received=delivery.gcs_receipt(receipt(p),p,now=104.01)
    sla=delivery.sla(100.0,receipt(p),p,ack_wall_time=104.1,
                     hop_events=forwarded['hop_events'], now=104.01)
    summary=delivery.delivery_summary([{'packet':p,'forward':forwarded,'ack':acknowledged,
                                        'receipt':received,'sla':sla}])
    assert summary['total_packets']==1 and 1 in summary['per_uav']
    return {'per_uav':summary['per_uav'][1],'pdr':summary['pdr']['pdr']}

def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY=={'enabled':False,'command_enable':False,'dry_run':True}
    return {'physical':'blocked'}

def t_official_files_unchanged():
    world=hashlib.sha256((ROOT/'uavsim/build/worlds/rescue.sdf').read_bytes()).hexdigest()
    scenario=hashlib.sha256((ROOT/'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world=='83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario=='05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world':world,'scenario':scenario}

def t_default_disabled():
    os.environ.pop(delivery.OPTIN_ENV,None)
    assert delivery.ENABLED is False and delivery.requested() is False
    return {'default':'disabled'}

def t_runner_includes_suite():
    names=[n for n,_ in runner.TESTS]
    assert 'r1_task7_mesh_gcs' in names
    assert runner.EXPECTED_CHECKS['r1_task7_mesh_gcs']==23
    return {'suite_count':len(names)}

CASES=[
 ('three_hop_delivery',t_three_hop_delivery),
 ('ack_correlation',t_ack_correlation),
 ('wrong_ack_packet_rejected',t_wrong_ack_packet_rejected),
 ('wrong_ack_receiver_rejected',t_wrong_ack_receiver_rejected),
 ('duplicate_ack_rejected',t_duplicate_ack_rejected),
 ('malformed_ack_rejected',t_malformed_ack_rejected),
 ('packet_corruption_hash_rejected',t_packet_corruption_hash_rejected),
 ('missing_relay_rejected',t_missing_relay_rejected),
 ('link_loss_observable',t_link_loss_observable),
 ('expired_packet_rejected',t_expired_packet_rejected),
 ('out_of_order_hops_rejected',t_out_of_order_hops_rejected),
 ('duplicate_packet_suppression',t_duplicate_packet_suppression),
 ('wrong_uav_identity_rejected',t_wrong_uav_identity_rejected),
 ('wrong_destination_rejected',t_wrong_destination_rejected),
 ('gcs_receipt_timestamp_required',t_gcs_receipt_timestamp_required),
 ('sla_pass',t_sla_pass),
 ('sla_fail_above_10s',t_sla_fail_above_10s),
 ('sla_uses_gcs_not_ack_time',t_sla_uses_gcs_not_ack_time),
 ('delivery_summary',t_delivery_summary),
 ('physical_safety_unchanged',t_physical_safety_unchanged),
 ('official_files_unchanged',t_official_files_unchanged),
 ('default_disabled',t_default_disabled),
 ('runner_includes_suite',t_runner_includes_suite),
]
for name,fn in CASES: check(name,fn)
os.environ.pop(delivery.OPTIN_ENV,None)
OUT.write_text(__import__('json').dumps({'classification':'TEST_ONLY',
 'tests':RESULTS,'summary':{'count':len(RESULTS),
 'passed':sum(1 for r in RESULTS if r['status']=='PASS'),
 'failed':sum(1 for r in RESULTS if r['status']=='FAIL')}},indent=2,sort_keys=True))
for item in RESULTS: print(item['status'],item['name'],str(item['detail'])[:170])
print('TOTAL',len(RESULTS),'PASS',sum(1 for r in RESULTS if r['status']=='PASS'),
      'FAIL',sum(1 for r in RESULTS if r['status']=='FAIL'))
if any(item['status']!='PASS' for item in RESULTS): raise SystemExit(1)
