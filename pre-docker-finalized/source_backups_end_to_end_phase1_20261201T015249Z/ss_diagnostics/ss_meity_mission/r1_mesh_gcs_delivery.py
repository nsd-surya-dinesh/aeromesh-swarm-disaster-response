#!/usr/bin/env python3
"""SS-owned multi-hop/ACK/GCS delivery verification boundary (default-disabled).

Uses the existing simulation-model MeshTransport, transfer codec and delivery
metrics. No runtime forwarding is claimed; no command is sent; ground truth is
never read. All identities are exact field comparisons.
"""
from __future__ import annotations

import hashlib
import math
import os
import time
from datetime import datetime, timezone
from typing import Any

from delivery_metrics import (latency_measurement, packet_delivery_ratio_from_events,
                              validate_hops, latency_summary)
from r1_four_uav_coordination import validate_manifest_fleet
from transfer_protocol import encode_transfer, sha256_bytes

OPTIN_ENV='SS_MESH_GCS_DELIVERY'
ENABLED=False
SLA_S=10.0
MAX_HOP_M=100.0


class DeliveryError(RuntimeError):
    pass


def requested()->bool:
    return os.environ.get(OPTIN_ENV)=='1'


def _finite(*values):
    for value in values:
        try: number=float(value)
        except (TypeError,ValueError) as exc: raise DeliveryError('non-numeric delivery field') from exc
        if not math.isfinite(number): raise DeliveryError('NaN or infinity in delivery field')


def build_packet(observation: dict, image: bytes, fleet: dict, *, packet_id: str,
                 detection_wall_time: float, created_wall_time: float,
                 now: float | None=None, ttl_s: float=30.0) -> dict:
    validate_manifest_fleet(fleet)
    if not isinstance(observation, dict):
        raise DeliveryError('observation missing')
    sid=int(observation.get('uav_id',-1))
    vehicle=next((v for v in fleet['vehicles'] if int(v['sysid'])==sid), None)
    if vehicle is None:
        raise DeliveryError('wrong UAV identity')
    for key in ('observation_id','event_id','roi_id'):
        if not isinstance(observation.get(key),str) or not observation[key]:
            raise DeliveryError('missing observation identity: '+key)
    _finite(detection_wall_time, created_wall_time, ttl_s)
    current=time.time() if now is None else float(now)
    if created_wall_time < detection_wall_time or created_wall_time > current+1.0:
        raise DeliveryError('packet creation timestamp invalid')
    image_sha=sha256_bytes(image)
    claimed=observation.get('raw_image_sha256') or observation.get('raw_observation_sha256')
    if claimed is not None and claimed!=image_sha:
        raise DeliveryError('payload image SHA256 mismatch')
    metadata={'observation_id':observation['observation_id'],
              'event_id':observation['event_id'],'uav_id':sid,
              'source_node':'uav%d'%sid,'destination_node':'GCS',
              'origin_source_node':'uav%d'%sid,'roi_id':observation['roi_id'],
              'detection_completed_wall_time':float(detection_wall_time),
              'detection_wall_time':float(detection_wall_time),
              'detection_monotonic':float(detection_wall_time),
              'raw_observation_sha256':image_sha,
              'classification':'TEST_ONLY_DELIVERY_FIXTURE'}
    frames=encode_transfer(packet_id, image, metadata,
                           created_time=float(created_wall_time),
                           expires_time=float(created_wall_time)+float(ttl_s),
                           clock_source='WALL_TIME', ttl_s=float(ttl_s),
                           require_observation_id=True)
    return {'packet_id':packet_id,'source_node':'uav%d'%sid,'destination_node':'GCS',
            'uav_id':sid,'image_sha256':image_sha,'payload_sha256':frames[0]['payload_sha256'],
            'metadata':metadata,'frames':frames,'chunk_count':len(frames),
            'detection_wall_time':float(detection_wall_time),
            'created_wall_time':float(created_wall_time)}


def forward(mesh, packet: dict, *, src: str|None=None, dst: str='GCS',
            attempt: int=1, route_token: dict|None=None) -> dict:
    if not isinstance(packet,dict) or not packet.get('frames'):
        raise DeliveryError('packet frames missing')
    source=src or packet['source_node']
    if source!=packet['source_node'] or dst!=packet['destination_node']:
        raise DeliveryError('wrong source or destination')
    results=[]
    for frame in packet['frames']:
        results.append(mesh.send(frame, source, dst, attempt=int(attempt),
                                 route_token=route_token))
    delivered=all(r.get('status')=='MODEL_DELIVERED' for r in results)
    hop_events=[]
    for result in results:
        for event in result.get('hop_events',[]):
            hop_events.append(event)
    failures=[r for r in results if r.get('status')!='MODEL_DELIVERED']
    return {'packet_id':packet['packet_id'],'status':'DELIVERED' if delivered else 'FAILED',
            'source':source,'destination':dst,'attempt':int(attempt),
            'chunk_count':len(results),'hop_events':hop_events,
            'hop_validation':validate_hops(hop_events, max_hop_m=MAX_HOP_M),
            'failures':[{'status':f.get('status'),'failed_link':f.get('failed_link')} for f in failures],
            'classification':'SIMULATOR_MODEL','runtime_forwarding_verified':False,
            'commands_issued':False}


def correlate_ack(ack: dict, packet: dict, *, receiver_id: str='GCS',
                  expected_attempt: int=1, now: float|None=None,
                  max_age_s: float=10.0) -> dict:
    if not isinstance(ack,dict) or not isinstance(packet,dict):
        raise DeliveryError('ACK or packet missing')
    checks={'packet_id':(ack.get('packet_id'),packet.get('packet_id')),
            'transfer_id':(ack.get('transfer_id'),packet.get('packet_id')),
            'uav_id':(int(ack.get('uav_id',-1)),int(packet.get('uav_id',-2))),
            'source_node':(ack.get('source_node'),packet.get('source_node')),
            'origin':(ack.get('origin_source_node'),packet.get('source_node')),
            'receiver':(ack.get('receiver_id') or ack.get('destination_node'),
                        receiver_id)}
    for name,(actual,expected) in checks.items():
        if actual!=expected:
            raise DeliveryError('ACK '+name+' mismatch')
    if ack.get('status') not in ('ACK_CORRELATED','ACK_SENT'):
        raise DeliveryError('ACK not correlated')
    if ack.get('image_sha256')!=packet.get('image_sha256'):
        raise DeliveryError('ACK image hash mismatch')
    nonce=ack.get('attempt_nonce') or ack.get('packet_nonce')
    if nonce is not None and int(nonce)!=int(expected_attempt):
        raise DeliveryError('ACK attempt mismatch')
    stamp=ack.get('gcs_received_wall_time') or ack.get('ack_wall_time')
    _finite(stamp)
    current=time.time() if now is None else float(now)
    age=current-float(stamp)
    if age < -1.0 or age > float(max_age_s):
        raise DeliveryError('stale or replayed ACK')
    return {'status':'ACK_VERIFIED','packet_id':packet['packet_id'],
            'uav_id':int(packet['uav_id']),'receiver_id':receiver_id,
            'attempt':int(expected_attempt),'ack_wall_time':float(stamp),
            'commands_issued':False}


def gcs_receipt(receipt: dict, packet: dict, *, now: float|None=None,
                max_age_s: float=10.0, require_external: bool=False) -> dict:
    if not isinstance(receipt,dict) or not isinstance(packet,dict):
        raise DeliveryError('receipt or packet missing')
    if receipt.get('packet_id')!=packet.get('packet_id'):
        raise DeliveryError('receipt packet identity mismatch')
    if receipt.get('uav_id')!=packet.get('uav_id'):
        raise DeliveryError('receipt UAV identity mismatch')
    if receipt.get('image_sha256')!=packet.get('image_sha256'):
        raise DeliveryError('receipt image hash mismatch')
    stamp=receipt.get('gcs_received_wall_time')
    if stamp is None:
        raise DeliveryError('actual GCS receipt timestamp missing')
    _finite(stamp)
    current=time.time() if now is None else float(now)
    if float(stamp) > current+1.0 or current-float(stamp) > float(max_age_s):
        raise DeliveryError('stale or future GCS receipt')
    if require_external and receipt.get('receipt_verification')!='AUTHENTICATED_RECEIVER_JOURNAL':
        raise DeliveryError('independent GCS receipt verification absent')
    return {'status':'GCS_RECEIPT_VERIFIED','packet_id':packet['packet_id'],
            'uav_id':int(packet['uav_id']),'gcs_received_wall_time':float(stamp),
            'image_sha256':packet['image_sha256'],
            'receipt_verification':receipt.get('receipt_verification','LOCAL_LOOPBACK')}


def sla(detection_wall_time: float, receipt: dict, packet: dict, *,
        ack_wall_time: float|None=None, hop_events: list|None=None,
        measurement_class: str='LOCALHOST_INTEGRATION',
        now: float|None=None) -> dict:
    if not requested():
        raise DeliveryError('mesh/GCS integration disabled')
    verified=gcs_receipt(receipt,packet,now=now)
    created=float(packet['created_wall_time'])
    ack=float(ack_wall_time) if ack_wall_time is not None else float(verified['gcs_received_wall_time'])
    measurement=latency_measurement(
        detection_timestamp=float(detection_wall_time),
        packet_created_timestamp=created,
        gcs_receipt_timestamp=float(verified['gcs_received_wall_time']),
        ack_timestamp=ack,
        queue_timestamp=float(detection_wall_time),
        first_send_timestamp=created,
        hop_events=list(hop_events or []),
        clock_source='WALL_TIME', clock_domain='WALL_TIME',
        measurement_class=measurement_class,
        receipt_valid=True, expired=False,
        packet_id=packet['packet_id'])
    latency=float(measurement['detection_to_gcs_receipt_s'])
    return {'status':'PASS' if latency<=SLA_S else 'FAIL',
            'detection_to_gcs_receipt_s':round(latency,3),'sla_s':SLA_S,
            'receipt':verified,'measurement':measurement,
            'sla_end':'GCS_RECEIPT','commands_issued':False}


def delivery_summary(records: list[dict]) -> dict:
    sent=[]; receipts=[]; per_uav={}
    for record in records:
        packet=record['packet']; uid=int(packet['uav_id'])
        sent.append(packet['packet_id'])
        per_uav.setdefault(uid,{'packets':0,'delivered':0,'missing_acks':0,'failures':0,'latencies':[]})
        per_uav[uid]['packets']+=1
        if record.get('forward',{}).get('status')=='DELIVERED':
            per_uav[uid]['delivered']+=1
        else:
            per_uav[uid]['failures']+=1
        if record.get('ack',{}).get('status')!='ACK_VERIFIED':
            per_uav[uid]['missing_acks']+=1
        if record.get('receipt'):
            receipts.append({'packet_id':packet['packet_id'],'payload_valid':True,
                             'image_valid':True,'clock_source':'WALL_TIME'})
        if record.get('sla'):
            per_uav[uid]['latencies'].append(record['sla']['detection_to_gcs_receipt_s'])
    pdr=packet_delivery_ratio_from_events(sent,receipts,clock_source='WALL_TIME')
    return {'per_uav':per_uav,'pdr':pdr,
            'latency_summary':latency_summary(
                [{'detection_to_gcs_receipt_s':v} for uid in per_uav
                 for v in per_uav[uid]['latencies']],min_samples=1),
            'total_packets':len(sent),'total_receipts':len(receipts),
            'classification':'TEST_ONLY_DELIVERY_FIXTURE','runtime_verified':False}
