#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 6 dynamic relay and mesh/GCS delivery."""
from __future__ import annotations

import os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_mesh_relay_mission_integration as mri
import r1_mesh_gcs_delivery as delivery
from mesh_transport import MeshTransport
import pipeline

OLD = {k: os.environ.get(k) for k in (mri.OPTIN_ENV, 'SS_MESH_GCS_DELIVERY')}
os.environ[mri.OPTIN_ENV] = '1'
os.environ['SS_MESH_GCS_DELIVERY'] = '1'
NOW = time.time()
TMP = Path(tempfile.mkdtemp(prefix='ss_mesh_relay_step6_'))


def manifest():
    vehicles = []
    for i in range(4):
        vehicles.append({'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1,
                         'telemetry': 'udp:127.0.0.1:%d' % (14650 + 10 * i),
                         'extra_out': ['127.0.0.1:%d' % (14651 + 10 * i)],
                         'command': '127.0.0.1:%d' % (14652 + 10 * i),
                         'camera_topic': '/ardupilot_iris_gimbal_%d/gimbal_cam/image_raw' % i,
                         'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195)})
    return {'runtime_manifest': True, 'vehicles': vehicles,
            'gcs_pose_enu': [-615.0, 0.0]}


def positions():
    return {i + 1: (-606.0, -15.0 + 6.0 * i) for i in range(4)}


def context(**overrides):
    args = dict(manifest=manifest(), positions=positions(),
                battery={1: 0.9, 2: 0.8, 3: 0.7, 4: 0.6},
                availability={1: True, 2: True, 3: True, 4: True},
                link_stats={}, return_home={}, now_wall=NOW + 2.0, battery_reserve=0.2)
    args.update(overrides)
    return mri.MeshRelayContext(**args)


def mesh(ctx):
    nodes = {'GCS': (-615.0, 0.0)}
    for sid, p in positions().items():
        nodes['uav%d' % sid] = p
    m = MeshTransport(nodes, {}, ber=0.0, max_hop_m=100.0)
    ctx.install_on_mesh(m)
    return m


def observation():
    return {'observation_id': 'obs-1', 'event_id': 'obs-1', 'roi_id': 'roi-1',
            'uav_id': 1, 'aruco_id': 1,
            'detector_completed_wall_time': NOW - 1.0,
            'raw_observation_sha256': None}


def ack_for(packet, *, when=None, status='ACK_CORRELATED'):
    when = NOW + 1.5 if when is None else when
    return {'packet_id': packet['packet_id'], 'transfer_id': packet['packet_id'],
            'uav_id': packet['uav_id'], 'source_node': packet['source_node'],
            'origin_source_node': packet['source_node'], 'receiver_id': 'GCS',
            'status': status, 'image_sha256': packet['image_sha256'],
            'attempt_nonce': 1, 'gcs_received_wall_time': when}


def receipt_for(packet, *, when=None):
    when = NOW + 1.0 if when is None else when
    return {'packet_id': packet['packet_id'], 'uav_id': packet['uav_id'],
            'image_sha256': packet['image_sha256'],
            'gcs_received_wall_time': when - 0.1,
            'receipt_verification': 'LOCAL_LOOPBACK'}


def first_packet(ctx, m):
    return delivery.build_packet(observation(), b'test-only-image', manifest(),
                                 packet_id='pkt-1', detection_wall_time=NOW - 1.0,
                                 created_wall_time=NOW - 0.5, now=NOW)


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:160]
    return False, 'no exception raised'


def t_four_uav_delivery():
    ctx = context(); m = mesh(ctx)
    packet = first_packet(ctx, m)
    out = ctx.deliver(mesh=m, observation=observation(), image=b'test-only-image',
                      packet_id='pkt-1', detection_wall_time=NOW - 1.0,
                      created_wall_time=NOW - 0.5, now_wall=NOW + 2.0,
                      ack=ack_for(packet), receipt=receipt_for(packet))
    return (out['forward']['status'] == 'DELIVERED'
            and out['ack']['status'] == 'ACK_VERIFIED'
            and out['receipt']['status'] == 'GCS_RECEIPT_VERIFIED'
            and out['sla']['status'] == 'PASS'
            and out['commands_issued'] is False), {'status': out['forward']['status']}


def t_relay_loss_reassignment():
    ctx = context(); first = ctx.select_relay(); second = ctx.mark_failure(first)
    return first is not None and second is not None and second != first, {
        'first': first, 'second': second}


def t_link_degradation():
    ctx = context(link_stats={'uav1->GCS': {'dropped_ratio': 0.9, 'latency_s': 1.0}})
    chosen = ctx.select_relay()
    return chosen is not None and chosen != 1, {'chosen': chosen}


def t_battery_ineligible():
    ctx = context(battery={1: 0.1, 2: 0.1, 3: 0.1, 4: 0.1})
    return ctx.select_relay() is None, {}


def t_duplicate_packet():
    ctx = context(); m = mesh(ctx)
    args = dict(mesh=m, observation=observation(), image=b'test-only-image',
                packet_id='pkt-dup', detection_wall_time=NOW - 1.0,
                created_wall_time=NOW - 0.5, now_wall=NOW + 2.0)
    packet = delivery.build_packet(observation(), b'test-only-image', manifest(),
                                   packet_id='pkt-dup', detection_wall_time=NOW - 1.0,
                                   created_wall_time=NOW - 0.5, now=NOW)
    ctx.deliver(**args, ack=ack_for(packet), receipt=receipt_for(packet))
    ok, msg = expect_error(lambda: ctx.deliver(**args), 'duplicate')
    return ok, {'detail': msg}


def t_stale_ack():
    ctx = context(); m = mesh(ctx); packet = first_packet(ctx, m)
    ok, msg = expect_error(
        lambda: ctx.deliver(mesh=m, observation=observation(), image=b'test-only-image',
                            packet_id='pkt-stale', detection_wall_time=NOW - 1.0,
                            created_wall_time=NOW - 0.5, now_wall=NOW + 2.0,
                            ack=ack_for(packet, when=NOW - 100), receipt=None), 'ACK')
    return ok, {'detail': msg}


def t_disconnected_gcs():
    ctx = context(); m = mesh(ctx)
    out = ctx.deliver(mesh=m, observation=observation(), image=b'test-only-image',
                      packet_id='pkt-nogcs', detection_wall_time=NOW - 1.0,
                      created_wall_time=NOW - 0.5, now_wall=NOW + 2.0,
                      ack=None, receipt=None)
    return out['receipt'] is None and out['sla'] is None, {}


def t_no_command_bypass():
    ctx = context()
    return (not hasattr(ctx, 'arm') and not hasattr(ctx, 'navigate_enu')
            and not hasattr(ctx, 'takeoff')), {}


def t_pipeline_fail_closed():
    class Safety:
        def validate(self): return {'status': 'PASS'}
    old = pipeline.MESH_RELAY_CONTEXT
    pipeline.MESH_RELAY_CONTEXT = None
    try:
        ok, msg = expect_error(lambda: pipeline._run_live(1, TMP, safety_config=Safety()),
                               'COMMUNICATION_INPUT_UNAVAILABLE')
    finally:
        pipeline.MESH_RELAY_CONTEXT = old
    return ok, {'detail': msg}


TESTS = [
    ('four_uav_delivery', t_four_uav_delivery),
    ('relay_loss_reassignment', t_relay_loss_reassignment),
    ('link_degradation', t_link_degradation),
    ('battery_ineligible', t_battery_ineligible),
    ('duplicate_packet', t_duplicate_packet),
    ('stale_ack', t_stale_ack),
    ('disconnected_gcs', t_disconnected_gcs),
    ('no_command_bypass', t_no_command_bypass),
    ('pipeline_fail_closed', t_pipeline_fail_closed),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    for key, value in OLD.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    sys.exit(0 if all(ok for _, ok in results) else 1)
