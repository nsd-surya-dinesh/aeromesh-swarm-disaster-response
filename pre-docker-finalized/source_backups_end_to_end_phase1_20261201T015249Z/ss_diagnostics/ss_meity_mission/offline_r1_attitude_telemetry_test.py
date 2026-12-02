#!/usr/bin/env python3
"""FOCUSED TEST ONLY — live MAVLink ATTITUDE acceptance and correlation.

No socket, process, simulation or command is started. Message objects are
TEST_ONLY fixtures of genuine MAVLink ATTITUDE shape.
"""
from __future__ import annotations

import sys, time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_participant_p0_integration as p0
import r1_virtual_sensor_integration as vs

ROUTES = {1: {'telemetry_port': 14650, 'name': 'ardupilot_iris_gimbal_0'},
          2: {'telemetry_port': 14660, 'name': 'ardupilot_iris_gimbal_1'},
          3: {'telemetry_port': 14670, 'name': 'ardupilot_iris_gimbal_2'},
          4: {'telemetry_port': 14680, 'name': 'ardupilot_iris_gimbal_3'}}


class Msg:
    def __init__(self, sysid=1, kind='ATTITUDE', q=(1.0, 0.0, 0.0, 0.0), wall=None):
        self.sysid, self.kind, self.q, self.wall = sysid, kind, q, wall or time.time()
        self.time_boot_ms = int(self.wall * 1000) % 1000000
    def get_srcSystem(self): return self.sysid
    def get_type(self): return self.kind


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:150]
    return False, 'no exception raised'


def t_attitude_allowed():
    return 'ATTITUDE' in p0.ALLOWED_TELEMETRY, {}


def t_valid_attitude_accepted():
    v = p0.TelemetrySourceValidator(ROUTES)
    ok = v.accept(14650, Msg(1))
    return ok is True, {}


def t_wrong_sysid_rejected():
    v = p0.TelemetrySourceValidator(ROUTES)
    return v.accept(14650, Msg(2)) is False, {}


def t_unknown_port_rejected():
    v = p0.TelemetrySourceValidator(ROUTES)
    return v.accept(15000, Msg(1)) is False, {}


def t_stored_attitude_parsed_to_enu():
    wall = time.time()
    stored = ({'type': 'ATTITUDE', 'sysid': 1, 'q1': 1.0, 'q2': 0.0,
               'q3': 0.0, 'q4': 0.0, 'time_boot_ms': int(wall * 1000),
               'capture_wall_time': wall}, wall)
    out = vs.parse_attitude_message(stored[0], expected_sysid=1, now_wall=wall)
    q = out['attitude_quaternion']
    return (out['frame_conversion'] == 'BODY_NED_TO_BODY_ENU'
            and all(abs(a - b) < 1e-9 for a, b in zip(q, (0.0, 1.0, 0.0, 0.0)))), {'q': q}


def t_attitude_sink_wired_and_snapshot():
    telemetry = p0.ValidatedTelemetry(ROUTES)
    captured = {}

    def fake_passive(battery, positions, gps, stop, ports, diagnostics, attitude=None):
        captured['attitude'] = attitude
        captured['ports'] = ports

    with mock.patch.object(p0.pipeline, 'passive_telemetry', fake_passive):
        telemetry.start()
    ok_wire = captured.get('attitude') is telemetry.attitude
    telemetry.attitude[1] = ({'type': 'ATTITUDE'}, time.time())
    snap = telemetry.snapshot()
    ok_snap = 'attitude' in snap and snap['telemetry_freshness'][1]['attitude']['present'] is True
    telemetry.stop = p0.threading.Event(); telemetry.stop.set()
    return ok_wire and ok_snap, {'wired': ok_wire, 'snapshot': ok_snap}


TESTS = [
    ('attitude_allowed', t_attitude_allowed),
    ('valid_attitude_accepted', t_valid_attitude_accepted),
    ('wrong_sysid_rejected', t_wrong_sysid_rejected),
    ('unknown_port_rejected', t_unknown_port_rejected),
    ('stored_attitude_parsed_to_enu', t_stored_attitude_parsed_to_enu),
    ('attitude_sink_wired_and_snapshot', t_attitude_sink_wired_and_snapshot),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:200])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
