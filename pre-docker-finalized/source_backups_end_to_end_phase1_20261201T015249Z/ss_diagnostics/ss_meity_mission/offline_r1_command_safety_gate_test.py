#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 3 command-intent safety gate."""
from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_command_safety_gate as gate


class Safety:
    separation_m = 20.0
    vertical_layer_m = 5.0
    telemetry_age_s = 5.0
    battery_reserve = 0.20
    endurance_s = 1080.0
    budget_s = 864.0
    tree_clearance_m = 5.0
    link_loss_timeout_s = 10.0
    landing_distance_m = 2.0
    abort_owner = 'TEST_ONLY_ABORT'
    estop_owner = 'TEST_ONLY_ESTOP'

    def validate(self):
        return {'status': 'PASS'}


class Delegate:
    def __init__(self, sysid=1):
        self.sysid = sysid
        self.last_position_enu = (10.0, 20.0, 15.0)
        self.calls = []

    def navigate_enu(self, *a, **k):
        self.calls.append(('navigate_enu', a, k))
        return {'status': 'SENT'}

    def set_velocity_enu(self, *a, **k):
        self.calls.append(('set_velocity_enu', a, k))
        return {'status': 'SENT'}

    def takeoff(self, *a, **k):
        self.calls.append(('takeoff', a, k))
        return {'status': 'SENT'}

    def arm(self, *a, **k):
        self.calls.append(('arm', a, k))
        return {'status': 'SENT'}

    def land(self, *a, **k):
        self.calls.append(('land', a, k))
        return {'status': 'SENT'}

    def return_to_simulation_home(self, *a, **k):
        self.calls.append(('return_to_simulation_home', a, k))
        return {'status': 'SENT'}

    def set_guided(self, *a, **k):
        self.calls.append(('set_guided', a, k))
        return {'status': 'SENT'}

    def set_gimbal_nadir(self, *a, **k):
        self.calls.append(('set_gimbal_nadir', a, k))
        return {'status': 'SENT'}


def fleet():
    vehicles = []
    for i in range(4):
        vehicles.append({'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1,
                         'telemetry': 'udp:127.0.0.1:%d' % (14650 + 10 * i),
                         'command': '127.0.0.1:%d' % (14651 + 10 * i),
                         'camera_topic': '/ardupilot_iris_gimbal_%d/gimbal_cam/image_raw' % i,
                         'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195)})
    return {'runtime_manifest': True, 'vehicles': vehicles, 'gcs_pose_enu': (-615.0, 0.0)}


def guarded(climb=True):
    d = Delegate()
    g = gate.GuardedCommandBridge(d, fleet=fleet(), safety_config=Safety())
    if climb:
        g.set_climb_verified(True)
    return g, d


def nav(g, **overrides):
    args = dict(x=10.0, y=20.0, altitude_m=15.0, speed_ms=10.0,
                battery_ratio=0.8, telemetry_age_s=1.0,
                others={2: (100.0, 100.0)}, altitudes={2: 20.0}, vertical_layer_m=5.0)
    args.update(overrides)
    return g.navigate_enu(**args)


def expect_refused(fn, needle):
    try:
        fn()
    except gate.CommandSafetyError as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:150]
    return False, 'command was not refused'


def t_valid_command_authorized():
    g, d = guarded()
    nav(g)
    return len(d.calls) == 1 and g.decisions[-1]['authorized'] is True, {}


def t_geofence_violation():
    g, d = guarded()
    ok, msg = expect_refused(lambda: nav(g, x=2000.0), 'geo-fence')
    return ok and not d.calls, {'detail': msg}


def t_separation_violation():
    g, d = guarded()
    ok, msg = expect_refused(
        lambda: nav(g, others={2: (11.0, 20.0)}, altitudes={2: 15.0}), 'separation')
    return ok and not d.calls, {'detail': msg}


def t_altitude_violation():
    g, d = guarded()
    ok, msg = expect_refused(lambda: nav(g, altitude_m=500.0), 'altitude')
    return ok and not d.calls, {'detail': msg}


def t_speed_violation():
    g, d = guarded()
    ok, msg = expect_refused(lambda: nav(g, speed_ms=12.0), 'speed')
    return ok and not d.calls, {'detail': msg}


def t_battery_violation():
    g, d = guarded()
    ok, msg = expect_refused(lambda: nav(g, battery_ratio=0.1), 'battery')
    return ok and not d.calls, {'detail': msg}


def t_stale_telemetry():
    g, d = guarded()
    ok, msg = expect_refused(lambda: nav(g, telemetry_age_s=30.0), 'telemetry')
    return ok and not d.calls, {'detail': msg}


def t_climb_not_verified():
    g, d = guarded(climb=False)
    ok, msg = expect_refused(lambda: nav(g), 'climb')
    return ok and not d.calls, {'detail': msg}


def t_return_home_feasibility():
    g, d = guarded()
    d.last_position_enu = (400.0, 400.0, 80.0)
    g.set_remaining_time_s(5.0)
    ok, msg = expect_refused(lambda: g.return_to_simulation_home(15.0), 'return-home')
    return ok and not d.calls, {'detail': msg}


def t_combined_failure():
    g, d = guarded()
    try:
        nav(g, x=2000.0, altitude_m=500.0, speed_ms=20.0, battery_ratio=0.1)
    except gate.CommandSafetyError as exc:
        refused = True
        detail = str(exc)
    else:
        refused, detail = False, 'command was not refused'
    reasons = ('geo-fence', 'altitude', 'speed', 'battery', 'separation',
               'telemetry', 'climb', 'return-home', 'physical')
    return (refused and not d.calls
            and any(word in detail.lower() for word in reasons)), {'detail': detail}


def t_no_alternate_bypass():
    src = Path(__file__).with_name('pipeline.py').read_text(encoding='utf-8')
    return ('GuardedCommandBridge' in src and
            src.count('sim_command.SimulationCommandBridge(') == 1), {}


TESTS = [
    ('valid_command_authorized', t_valid_command_authorized),
    ('geofence_violation', t_geofence_violation),
    ('separation_violation', t_separation_violation),
    ('altitude_violation', t_altitude_violation),
    ('speed_violation', t_speed_violation),
    ('battery_violation', t_battery_violation),
    ('stale_telemetry', t_stale_telemetry),
    ('climb_not_verified', t_climb_not_verified),
    ('return_home_feasibility', t_return_home_feasibility),
    ('combined_failure', t_combined_failure),
    ('no_alternate_bypass', t_no_alternate_bypass),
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
    sys.exit(0 if all(ok for _, ok in results) else 1)
