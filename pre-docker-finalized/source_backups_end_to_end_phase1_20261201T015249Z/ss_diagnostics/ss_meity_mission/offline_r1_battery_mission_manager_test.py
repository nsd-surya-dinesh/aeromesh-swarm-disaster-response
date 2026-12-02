#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 7 battery management and return-home."""
from __future__ import annotations

import os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_battery_mission_manager as bmm
import ss_world_geometry as wg
import pipeline

OLD = os.environ.get(bmm.OPTIN_ENV)
os.environ[bmm.OPTIN_ENV] = '1'
NOW = time.time()
TMP = Path(tempfile.mkdtemp(prefix='ss_battery_step7_'))
MANIFEST = {'runtime_manifest': True, 'vehicles': [
    {'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1,
     'telemetry': 'udp:127.0.0.1:%d' % (14650 + 10 * i),
     'command': '127.0.0.1:%d' % (14651 + 10 * i),
     'camera_topic': '/ardupilot_iris_gimbal_%d/gimbal_cam/image_raw' % i,
     'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195)} for i in range(4)],
    'gcs_pose_enu': [-615.0, 0.0]}


def power(capacity=100.0, current=10.0, voltage=16.0):
    return {i + 1: {'voltage': voltage, 'current_a': current,
                    'capacity_wh': capacity, 'source': 'TEST_ONLY_OPERATOR_POWER_MODEL'}
            for i in range(4)}


def battery(ratio=0.8, stamp=None):
    return {i + 1: (ratio, NOW if stamp is None else stamp) for i in range(4)}


def manager(**overrides):
    args = dict(manifest=MANIFEST, geometry=wg.WorldGeometry(),
                battery_records=battery(), power_model=power(), now_wall=NOW)
    args.update(overrides)
    return bmm.BatteryMissionManager(**args)


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:160]
    return False, 'no exception raised'


def t_eligible_mission():
    mgr = manager()
    out = mgr.assess(1, mission_elapsed_s=0.0, target_xy=(10.0, 20.0),
                     route_distance_m=0.0)
    return out['eligible'] is True and out['status'] == 'ASSESSED', {
        'remaining': out['remaining_time_s']}


def t_low_battery():
    mgr = manager(battery_records=battery(ratio=0.1))
    ok, msg = expect_error(
        lambda: mgr.assess(1, mission_elapsed_s=0.0, target_xy=(10.0, 20.0),
                           route_distance_m=0.0), 'battery')
    return ok, {'detail': msg}


def t_stale_telemetry():
    mgr = manager(battery_records=battery(stamp=NOW - 100))
    ok, msg = expect_error(
        lambda: mgr.assess(1, mission_elapsed_s=0.0, target_xy=(10.0, 20.0),
                           route_distance_m=0.0), 'stale')
    return ok, {'detail': msg}


def t_inaccurate_endurance():
    mgr = manager(power_model=power(current=-1.0))
    ok, msg = expect_error(
        lambda: mgr.assess(1, mission_elapsed_s=0.0, target_xy=(10.0, 20.0),
                           route_distance_m=0.0), 'current')
    return ok, {'detail': msg}


def t_terrain_climb_cost():
    class Provider:
        def sample(self, x, y, at_wall):
            return {'z': 80.0, 'uncertainty_m': 0.05,
                    'integrity_sha256': 'a' * 64, 'source_identity': 'TEST_ONLY'}
    mgr = manager(provider=Provider())
    out = mgr.assess(1, mission_elapsed_s=0.0, target_xy=(10.0, 20.0),
                     route_distance_m=0.0)
    return out['climb_m'] > 0 and out['terrain_z_m'] == 80.0, {
        'climb_m': out['climb_m']}


def t_infeasible_rth():
    mgr = manager(battery_records=battery(ratio=0.9), power_model=power(capacity=5.0),
                  reserve_ratio=0.0)
    out = mgr.assess(1, mission_elapsed_s=0.0, target_xy=(400.0, 400.0),
                     route_distance_m=0.0)
    return out['eligible'] is False, {'eligible': out['eligible']}


def t_relay_withdrawal_and_replacement():
    class Cmd:
        def __init__(self): self.remaining = None
        def set_remaining_time_s(self, value): self.remaining = value
    mgr = manager()
    cmd = Cmd()
    mgr.trigger_return_home(1, cmd, target_xy=(10.0, 20.0), mission_elapsed_s=0.0)
    excluded = mgr.relay_exclusions()
    replacement = mgr.replacement_for(1, {1: 1, 2: 1})
    return (1 in excluded and cmd.remaining is not None
            and replacement == {1: 2, 2: 2}), {'excluded': sorted(excluded)}


def t_multiple_low_battery():
    records = battery()
    records[1] = (0.1, NOW)
    records[2] = (0.1, NOW)
    mgr = manager(battery_records=records)
    excluded = set()
    for sid in (1, 2):
        ok, _ = expect_error(
            lambda s=sid: mgr.assess(s, mission_elapsed_s=0.0,
                                     target_xy=(10.0, 20.0), route_distance_m=0.0),
            'battery')
        if ok:
            excluded.add(sid)
    return excluded == {1, 2}, {'excluded': sorted(excluded)}


def t_return_home_uses_command_gate_contract():
    class Cmd:
        def __init__(self): self.remaining = None
        def set_remaining_time_s(self, value): self.remaining = value
    mgr = manager()
    cmd = Cmd()
    verdict = mgr.trigger_return_home(1, cmd, target_xy=(10.0, 20.0),
                                      mission_elapsed_s=0.0)
    return (verdict['commands_issued'] is False and cmd.remaining is not None
            and hasattr(cmd, 'set_remaining_time_s')), {}


def t_pipeline_fail_closed():
    class Safety:
        def validate(self): return {'status': 'PASS'}
    old = pipeline.BATTERY_MANAGER
    pipeline.BATTERY_MANAGER = None
    try:
        ok, msg = expect_error(lambda: pipeline._run_live(1, TMP, safety_config=Safety()),
                               'BATTERY_INPUT_UNAVAILABLE')
    finally:
        pipeline.BATTERY_MANAGER = old
    return ok, {'detail': msg}


TESTS = [
    ('eligible_mission', t_eligible_mission),
    ('low_battery', t_low_battery),
    ('stale_telemetry', t_stale_telemetry),
    ('inaccurate_endurance', t_inaccurate_endurance),
    ('terrain_climb_cost', t_terrain_climb_cost),
    ('infeasible_rth', t_infeasible_rth),
    ('relay_withdrawal_replacement', t_relay_withdrawal_and_replacement),
    ('multiple_low_battery', t_multiple_low_battery),
    ('return_home_gate_contract', t_return_home_uses_command_gate_contract),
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
    if OLD is None:
        os.environ.pop(bmm.OPTIN_ENV, None)
    else:
        os.environ[bmm.OPTIN_ENV] = OLD
    sys.exit(0 if all(ok for _, ok in results) else 1)
