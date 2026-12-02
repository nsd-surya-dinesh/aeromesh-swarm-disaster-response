#!/usr/bin/env python3
"""TEST ONLY: four-UAV coordination and safety-state-machine tests."""
from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))

import r1_four_uav_coordination as coord
import sim_command_bridge as bridge
import run_offline_regressions as runner

OUT = ROOT / 'final_evidence/task5_coordination_offline_results.json'
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect(fn, reason, exc=Exception):
    try:
        fn()
    except exc as error:
        assert reason in str(error), (reason, str(error))
        return {'rejected': True, 'reason': str(error)}
    raise AssertionError(f'{reason} not rejected')


def fleet():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
                         'telemetry': f'udp:127.0.0.1:{14650 + 10 * i}',
                         'command': f'127.0.0.1:{14651 + 10 * i}',
                         'spawn_enu': (-606.0, -15.0 + 6.0 * i, 0.195),
                         'camera_topic': f'/uav{i}/camera'})
    return {'runtime_manifest': True, 'vehicles': vehicles, 'gcs_pose_enu': (-615.0, 0.0)}


def fresh():
    return coord.FleetCoordinator(fleet())


def enu_to_ned(xyz):
    return (xyz[1], xyz[0], -xyz[2])


def evidence(xyz=(0.0, 0.0, 15.0), *, age=1.0, verified=True, armed=True,
             guided=True, battery=0.8, types=None):
    return {'position_ned': enu_to_ned(xyz), 'telemetry_age_s': age,
            'battery_ratio': battery, 'message_types': list(
                types or coord.REQUIRED_TYPES),
            'verified_climb': verified,
            'heartbeat': {'armed': armed, 'guided': guided, 'age_s': age}}


def takeoff(c, sid, xyz, **kwargs):
    return c.authorize_takeoff(sid, evidence(xyz, **kwargs),
                               airborne_positions={1: (0.0, 0.0, 15.0)} if sid != 1 else None)


# --- tests -------------------------------------------------------------------
def t_four_unique_identities():
    verdict = coord.validate_manifest_fleet(fleet())
    assert verdict['vehicles'] == 4 and verdict['sysids'] == [1, 2, 3, 4]
    assert verdict['unique_spawn_pads'] == 4
    return verdict


def t_duplicate_sysid_rejected():
    bad = fleet(); bad['vehicles'][2]['sysid'] = 1
    return expect(lambda: coord.validate_manifest_fleet(bad), 'duplicate')


def t_duplicate_endpoint_rejected():
    bad = fleet(); bad['vehicles'][2]['telemetry'] = bad['vehicles'][1]['telemetry']
    return expect(lambda: coord.validate_manifest_fleet(bad), 'duplicate')


def t_duplicate_spawn_rejected():
    bad = fleet(); bad['vehicles'][2]['spawn_enu'] = list(bad['vehicles'][1]['spawn_enu'])
    return expect(lambda: coord.validate_manifest_fleet(bad), 'duplicate spawn pad')


def t_missing_vehicle_rejected():
    bad = fleet(); bad['vehicles'] = bad['vehicles'][:3]
    return expect(lambda: coord.validate_manifest_fleet(bad), 'four manifest vehicles')


def t_staggered_takeoff_order():
    c = fresh()
    first = takeoff(c, 1, (0.0, 0.0, 15.0))
    assert c.states[1].state == 'AIRBORNE'
    assert first['detail']['ack_alone'] is False
    second = c.authorize_takeoff(2, evidence((30.0, 0.0, 15.0)),
                                 airborne_positions={1: (0.0, 0.0, 15.0)})
    assert c.states[2].state == 'AIRBORNE'
    assert c.states[3].state == 'NEW' and c.states[4].state == 'NEW'
    return {'order': [1, 2], 'pending': [3, 4]}


def t_ack_without_climb_rejected():
    c = fresh()
    return expect(lambda: c.authorize_takeoff(
        1, evidence(verified=False), airborne_positions=None),
        'ACK without verified climb')


def t_stale_before_next_takeoff():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0))
    return expect(lambda: c.authorize_takeoff(
        2, evidence((30.0, 0.0, 15.0), age=6.0),
        airborne_positions={1: (0.0, 0.0, 15.0)}), 'stale')


def t_separation_19_99_rejected():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0))
    return expect(lambda: c.authorize_takeoff(
        2, evidence((19.99, 0.0, 15.0)),
        airborne_positions={1: (0.0, 0.0, 15.0)}), '3-D separation')


def t_separation_20_boundary():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0))
    result = c.authorize_takeoff(2, evidence((20.0, 0.0, 15.0)),
                                 airborne_positions={1: (0.0, 0.0, 15.0)})
    assert result['detail']['verified_climb'] is True
    return {'boundary': 20.0, 'accepted': True}


def t_vertical_only_violation():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0))
    return expect(lambda: c.authorize_takeoff(
        2, evidence((0.0, 0.0, 34.99)),
        airborne_positions={1: (0.0, 0.0, 15.0)}), '3-D separation')


def t_speed_above_10_rejected():
    return expect(lambda: coord.validate_waypoint((1.0, 2.0), 15.0, 10.1),
                  'speed above 10 m/s')


def t_altitude_above_100_rejected():
    return expect(lambda: coord.validate_waypoint((1.0, 2.0), 101.0, 10.0),
                  'altitude outside')


def t_enu_ned_conversion():
    enu = coord.ned_to_enu_checked((100.0, 200.0, -15.0))
    assert enu == (200.0, 100.0, 15.0)
    return expect(lambda: coord.ned_to_enu_checked((1.0, 2.0)), 'NED position missing')


def t_nan_coordinates_rejected():
    return expect(lambda: coord.strict_separation({1: (0.0, 0.0, 15.0),
                                                   2: (float('nan'), 1.0, 15.0)}),
                  'NaN or infinity')


def t_telemetry_loss_during_flight():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0))
    takeoff(c, 2, (30.0, 0.0, 15.0))
    verdict = c.check_continuous({1: enu_to_ned((0.0, 0.0, 15.0))})
    assert 'telemetry loss' in verdict['detail']['reason']
    assert c.abort_reason and all(s.state in ('ABORTED', 'NEW') for s in c.states.values())
    return {'abort': c.abort_reason}


def t_simultaneous_navigation_conflict():
    c = fresh()
    c.states[1].state = 'AIRBORNE'; c.states[2].state = 'AIRBORNE'
    first = c.authorize_navigation(1, (10.0, 0.0), 15.0, 5.0,
                                   own_position_ned=enu_to_ned((0.0, 0.0, 15.0)),
                                   others={2: (30.0, 0.0, 15.0)},
                                   telemetry_age_s=1.0, battery_ratio=0.8)
    assert first['detail']['waypoint']['target_enu'] == (10.0, 0.0)
    return expect(lambda: c.authorize_navigation(
        2, (40.0, 0.0), 15.0, 5.0,
        own_position_ned=enu_to_ned((30.0, 0.0, 15.0)),
        others={1: (10.0, 0.0, 15.0)},
        telemetry_age_s=1.0, battery_ratio=0.8), 'conflicting simultaneous navigation')


def t_recovery_correct_spawn():
    c = fresh()
    result = c.recovery_target(3)
    expected = tuple(float(v) for v in fleet()['vehicles'][2]['spawn_enu'])
    assert result['detail']['target_enu'] == expected
    assert result['detail']['rtl_used'] is False
    return {'target': expected, 'rtl': False}


def t_landing_evidence_required():
    c = fresh()
    bad = c.confirm_landing(1, {'source': 'SIMULATION', 'at_pad': True, 'age_s': 1.0})
    assert bad['detail']['reason'] == 'NO_INDEPENDENT_LANDING_EVIDENCE'
    good = c.confirm_landing(1, {'source': 'INDEPENDENT', 'at_pad': True,
                                 'age_s': 1.0, 'rtl_used': False})
    assert good['event'] == 'LANDING_VERIFIED' and c.states[1].state == 'LANDED'
    return {'independent_required': True}


def t_out_of_order_sequence():
    assert coord.accepted_sequence(None, 5) is True
    assert coord.accepted_sequence(5, 4) is False
    assert coord.accepted_sequence(5, 5) is False
    assert coord.accepted_sequence(5, 6) is True
    return {'ordering': 'fail-closed'}


def t_continuous_separation_violation_abort():
    c = fresh(); takeoff(c, 1, (0.0, 0.0, 15.0)); takeoff(c, 2, (30.0, 0.0, 15.0))
    verdict = c.check_continuous({1: enu_to_ned((0.0, 0.0, 15.0)),
                                  2: enu_to_ned((1.0, 1.0, 15.0))})
    assert '3-D separation' in verdict['detail']['reason']
    return {'abort': c.abort_reason}


def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


def t_official_files_unchanged():
    world = hashlib.sha256((ROOT / 'uavsim/build/worlds/rescue.sdf').read_bytes()).hexdigest()
    scenario = hashlib.sha256((ROOT / 'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world == '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world': world, 'scenario': scenario}


def t_thresholds_unchanged():
    assert coord.MIN_SEPARATION_M == 20.0 and coord.MAX_SPEED_MS == 10.0
    assert coord.MAX_ALTITUDE_M == 100.0
    return {'separation': 20.0, 'speed': 10.0, 'altitude': 100.0}


def t_default_disabled():
    assert coord.ENABLED is False
    assert coord.coordination_requested() is False
    return {'default': 'disabled'}


def t_runner_includes_suite():
    names = [n for n, _ in runner.TESTS]
    assert 'r1_task5_coordination' in names
    assert runner.EXPECTED_CHECKS['r1_task5_coordination'] == 26
    return {'suite_count': len(names)}


CASES = [
 ('four_unique_identities', t_four_unique_identities),
 ('duplicate_sysid_rejected', t_duplicate_sysid_rejected),
 ('duplicate_endpoint_rejected', t_duplicate_endpoint_rejected),
 ('duplicate_spawn_rejected', t_duplicate_spawn_rejected),
 ('missing_vehicle_rejected', t_missing_vehicle_rejected),
 ('staggered_takeoff_order', t_staggered_takeoff_order),
 ('ack_without_climb_rejected', t_ack_without_climb_rejected),
 ('stale_before_next_takeoff', t_stale_before_next_takeoff),
 ('separation_19_99_rejected', t_separation_19_99_rejected),
 ('separation_20_boundary', t_separation_20_boundary),
 ('vertical_only_violation', t_vertical_only_violation),
 ('speed_above_10_rejected', t_speed_above_10_rejected),
 ('altitude_above_100_rejected', t_altitude_above_100_rejected),
 ('enu_ned_conversion', t_enu_ned_conversion),
 ('nan_coordinates_rejected', t_nan_coordinates_rejected),
 ('telemetry_loss_during_flight', t_telemetry_loss_during_flight),
 ('simultaneous_navigation_conflict', t_simultaneous_navigation_conflict),
 ('recovery_correct_spawn', t_recovery_correct_spawn),
 ('landing_evidence_required', t_landing_evidence_required),
 ('out_of_order_sequence', t_out_of_order_sequence),
 ('continuous_separation_violation_abort', t_continuous_separation_violation_abort),
 ('physical_safety_unchanged', t_physical_safety_unchanged),
 ('official_files_unchanged', t_official_files_unchanged),
 ('thresholds_unchanged', t_thresholds_unchanged),
 ('default_disabled', t_default_disabled),
 ('runner_includes_suite', t_runner_includes_suite),
]

for name, fn in CASES:
    check(name, fn)
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS),
                                       'passed': sum(1 for r in RESULTS if r['status'] == 'PASS'),
                                       'failed': sum(1 for r in RESULTS if r['status'] == 'FAIL')}},
                          indent=2, sort_keys=True))
for item in RESULTS:
    print(item['status'], item['name'], str(item['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', sum(1 for r in RESULTS if r['status'] == 'PASS'),
      'FAIL', sum(1 for r in RESULTS if r['status'] == 'FAIL'))
if any(item['status'] != 'PASS' for item in RESULTS):
    raise SystemExit(1)
