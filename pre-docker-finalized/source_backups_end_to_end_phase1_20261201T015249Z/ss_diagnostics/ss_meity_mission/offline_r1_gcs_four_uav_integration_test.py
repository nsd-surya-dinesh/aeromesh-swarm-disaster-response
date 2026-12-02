#!/usr/bin/env python3
"""FOCUSED TEST ONLY — four-UAV telemetry→GCS integration contract.

No socket, process, MAVLink command, live telemetry or receipt is created.
All fleet/message values are manifest fixtures with TEST_ONLY identity.
"""
from __future__ import annotations
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_gcs_four_uav_integration as integration


def fleet(**changes):
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'camera_topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw',
            'spawn_enu': [-606.0, -15.0 + 6.0 * i, 0.195],
            'spawn': {'enu': [-606.0, -15.0 + 6.0 * i, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb',
                 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}}]},
        })
    value = {'runtime_manifest': True, 'vehicles': vehicles,
             'gcs': {'pose_enu': [-615.0, 0.0]}}
    value.update(changes)
    return value


class Msg:
    def __init__(self, sysid, kind='SYS_STATUS'):
        self.sid, self.kind = sysid, kind
    def get_srcSystem(self): return self.sid
    def get_type(self): return self.kind


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:150]
    return False, 'no exception'


def t_four_distinct_configs():
    cfg = integration.build_four_stream_config(fleet())
    ok = (cfg['listener_count'] == 4 and cfg['duplicate_listener'] is False
          and cfg['expected_ports'] == {1: 14650, 2: 14660, 3: 14670, 4: 14680}
          and len(cfg['vehicles']) == 4
          and len({v['port'] for v in cfg['vehicles']}) == 4)
    return ok, {'ports': sorted(v['port'] for v in cfg['vehicles'])}


def t_correct_sysid_port_mapping():
    cfg = integration.build_four_stream_config(fleet())
    ok = all(integration.validate_stream_identity(
        cfg, 14650 + 10 * (sid - 1), Msg(sid))['accepted'] for sid in (1, 2, 3, 4))
    return ok, {}


def t_wrong_or_duplicate_sysid():
    cfg = integration.build_four_stream_config(fleet())
    dup = fleet()
    dup['vehicles'][1]['sysid'] = 1
    rejected, _ = expect_error(lambda: integration.build_four_stream_config(dup), 'duplicate')
    wrong_port = integration.validate_stream_identity(cfg, 14650, Msg(2))
    ok = rejected and not wrong_port['accepted'] and wrong_port['reason'] == 'identity_mismatch'
    return ok, {'wrong_port': wrong_port['reason']}


def t_unknown_sender():
    cfg = integration.build_four_stream_config(fleet())
    result = integration.validate_stream_identity(cfg, 14650, Msg(9))
    unknown_port = integration.validate_stream_identity(cfg, 15500, Msg(1))
    return (not result['accepted'] and not unknown_port['accepted']), {}


def t_missing_uav_stream():
    bad = fleet(); bad['vehicles'].pop()
    rejected, detail = expect_error(lambda: integration.build_four_stream_config(bad), 'four')
    return rejected, {'detail': detail}


def t_stale_stream_contract():
    cfg = integration.build_four_stream_config(fleet())
    ok = (cfg['freshness_window_s'] == 5.0
          and cfg['required_types'] == list(integration.REQUIRED_TYPES)
          and cfg['runtime_connectivity_proven'] is False)
    return ok, {}


def t_receiver_restart_and_shutdown():
    cfg = integration.build_four_stream_config(fleet())
    descriptor = integration.prepare_existing_receiver(cfg)
    ok1 = (descriptor['status'] == 'READY_FOR_LIVE_START'
           and descriptor['receiver_class'] == 'ValidatedTelemetry'
           and descriptor['started'] is False)
    clean = integration.assess_lifecycle({
        'complete': True, 'monitor_joined': True,
        'receiver': {'complete': True},
        'recorder': {'complete': True, 'counters': {'silent_loss': 0}}})
    dirty = integration.assess_lifecycle({'complete': False})
    return ok1 and clean['accepted'] and not dirty['accepted'], {}


def t_event_correlation():
    result = integration.correlation_contract(sysid=2, event_id='evt-2', wall_time=time.time())
    ok = (result['correlation_status'] == 'CONTRACT_VALID'
          and result['gcs_endpoint'] == '127.0.0.1:15000'
          and result['receipt_verified'] is False)
    rejected, _ = expect_error(
        lambda: integration.correlation_contract(sysid=1, event_id='e', wall_time=1.0,
                                                 gcs_host='gcs.example.org'), 'trust bundle')
    return ok and rejected, {}


def t_invalid_trust_configuration():
    cfg = integration.build_four_stream_config(fleet())
    bad = dict(cfg); bad['duplicate_listener'] = True
    rejected, _ = expect_error(lambda: integration.prepare_existing_receiver(bad), 'duplicate listener')
    no_manifest, _ = expect_error(lambda: integration.build_four_stream_config({'runtime_manifest': False}), 'manifest')
    return rejected and no_manifest, {}


TESTS = [
    ('four_distinct_configs', t_four_distinct_configs),
    ('sysid_port_mapping', t_correct_sysid_port_mapping),
    ('wrong_duplicate_sysid', t_wrong_or_duplicate_sysid),
    ('unknown_sender', t_unknown_sender),
    ('missing_uav_stream', t_missing_uav_stream),
    ('stale_stream_contract', t_stale_stream_contract),
    ('receiver_restart_shutdown', t_receiver_restart_and_shutdown),
    ('event_correlation', t_event_correlation),
    ('invalid_trust_configuration', t_invalid_trust_configuration),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
