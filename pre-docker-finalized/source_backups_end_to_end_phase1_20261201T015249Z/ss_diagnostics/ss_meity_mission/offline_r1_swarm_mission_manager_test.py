#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 8 unified SwarmMissionManager."""
from __future__ import annotations

import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_swarm_mission_manager as sm
import r1_weighted_evaluation as ev
import r1_participant_mission_runtime as legacy

OLD = os.environ.get(sm.OPTIN_ENV)
os.environ[sm.OPTIN_ENV] = '1'

MANIFEST = {'runtime_manifest': True, 'vehicles': [
    {'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1,
     'telemetry': 'udp:127.0.0.1:%d' % (14650 + 10 * i),
     'command': '127.0.0.1:%d' % (14651 + 10 * i)} for i in range(4)]}


class Detection:
    def __init__(self, fail=False): self.fail = fail
    def identity_for(self, marker, sim):
        if self.fail:
            raise RuntimeError('DETECTION_UNAVAILABLE')
        return 'roi_%d' % marker, 0.0


class Battery:
    def __init__(self, eligible=True): self.eligible = eligible
    def assess(self, sysid, **kwargs):
        return {'eligible': self.eligible, 'remaining_time_s': 600.0}
    def replacement_for(self, failed, tasks):
        return {1: 2}


class Relay:
    def __init__(self): self.relay_assignments = [{'sysid': 1}]
    def mark_failure(self, sysid): return 2


class Gate:
    def __init__(self, fail=False): self.fail = fail; self.calls = []
    def navigate_enu(self, x, y, alt, **kwargs):
        self.calls.append((x, y, alt, kwargs))
        if self.fail:
            raise RuntimeError('geo-fence or collision veto')


class GCS:
    def report(self, delivery): return {'status': 'DELIVERED'}


def components(**overrides):
    base = {'lifecycle': object(), 'detection': Detection(), 'terrain': object(),
            'relay': Relay(), 'battery': Battery(), 'gcs': GCS(),
            'evaluation': ev, 'command_gate': Gate()}
    base.update(overrides)
    return base


def plan():
    return sm.MissionPlan(run_id='SS_TEST_RUN', fleet=MANIFEST, poi_count=4,
                          duration_s=60, scenario_sha256='a' * 64, seed=17)


def tasks():
    return [{'task_id': i, 'uav_id': 1, 'aruco_id': i, 'appear_s': 1.0,
             'enu': [float(i), float(i)], 'elapsed_s': 0.0,
             'route_distance_m': 0.0} for i in range(4)]


def manager(comps=None):
    return sm.SwarmMissionManager(plan=plan(), components=comps or components(),
                                  now_wall=1_700_000_000.0)


def normal_manager():
    m = manager()
    m.preflight(); m.start(); m.allocate(tasks())
    m.authorize_command({'x': 1, 'y': 1, 'altitude_m': 15, 'battery_ratio': 0.8,
                         'telemetry_age_s': 1.0}, object())
    m.report_gcs({'packet_id': 'pkt-1'})
    return m


def t_normal_flow():
    m = normal_manager()
    return m.state == 'RUNNING' and len(m.allocations[-1]['accepted']) == 4, {}


def t_detection_unavailable():
    m = manager(components(detection=Detection(fail=True)))
    m.preflight(); m.start(); out = m.allocate(tasks())
    return len(out['rejected']) == 4 and m.mission_success()['mission_success'] is False, {}


def t_terrain_unavailable():
    m = manager(components(terrain=None))
    out = m.preflight()
    return out['status'] == 'BLOCKED' and 'terrain' in out['missing'], {}


def t_relay_failure_reassignment():
    m = normal_manager()
    out = m.handle_failure('LINK_LOSS', failed_uav=1)
    return out['recovery']['relay_reassigned'] == 2 and m.state == 'RUNNING', {}


def t_low_battery_rth():
    m = manager(components(battery=Battery(eligible=False)))
    m.preflight(); m.start(); out = m.allocate(tasks())
    return len(out['rejected']) == 4 and m.mission_success()['mission_success'] is False, {}


def t_uav_failure_replacement():
    m = normal_manager()
    out = m.handle_failure('UAV_FAILURE', failed_uav=1)
    return out['recovery']['tasks_replaced'] == {1: 2}, {}


def t_geo_collision_veto():
    m = manager(components(command_gate=Gate(fail=True)))
    m.preflight(); m.start()
    out = m.authorize_command({'x': 1, 'y': 1, 'altitude_m': 15}, object())
    return out['status'] == 'BLOCKED' and m.mission_success()['mission_success'] is False, {}


def t_gcs_delivery_failure():
    m = manager(components(gcs=None))
    out = m.report_gcs({'packet_id': 'pkt-1'})
    return out['status'] == sm.UNAVAILABLE, {}


def t_combined_failure():
    comps = components(detection=Detection(fail=True), battery=Battery(eligible=False),
                       command_gate=Gate(fail=True))
    m = manager(comps)
    m.preflight(); m.start(); m.allocate(tasks())
    m.authorize_command({'x': 1, 'y': 1, 'altitude_m': 15}, object())
    verdict = m.mission_success()
    return verdict['mission_success'] is False and m.state == 'RUNNING', {}


def t_weighted_acceptance():
    m = normal_manager()
    verdict = m.mission_success()
    return (verdict['mission_success'] is True and m.state == 'COMPLETE'
            and verdict['evidence']['components']['mission_completion']['score'] == 1.0), {}


def t_compat_entry_no_flag_bypass():
    src = Path(legacy.__file__).read_text(encoding='utf-8')
    marker = src.split('def run_via_swarm_manager', 1)[-1].split('def verify_replay', 1)[0]
    return ('SIM_COMMAND_ENABLED = True' not in marker
            and 'MISSION_COMMANDS_ENABLED = True' not in marker
            and legacy.SWARM_COMPATIBILITY_NO_DIRECT_FLAG_BYPASS is True), {}


TESTS = [
    ('normal_flow', t_normal_flow),
    ('detection_unavailable', t_detection_unavailable),
    ('terrain_unavailable', t_terrain_unavailable),
    ('relay_failure_reassignment', t_relay_failure_reassignment),
    ('low_battery_rth', t_low_battery_rth),
    ('uav_failure_replacement', t_uav_failure_replacement),
    ('geo_collision_veto', t_geo_collision_veto),
    ('gcs_delivery_failure', t_gcs_delivery_failure),
    ('combined_failure', t_combined_failure),
    ('weighted_acceptance', t_weighted_acceptance),
    ('compat_entry_no_flag_bypass', t_compat_entry_no_flag_bypass),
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
        os.environ.pop(sm.OPTIN_ENV, None)
    else:
        os.environ[sm.OPTIN_ENV] = OLD
    sys.exit(0 if all(ok for _, ok in results) else 1)
