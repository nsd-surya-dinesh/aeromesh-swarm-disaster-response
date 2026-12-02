#!/usr/bin/env python3
"""FOCUSED TEST ONLY — participant-owned 100 m / 10 m/s consistency."""
from __future__ import annotations
import json, sys
from pathlib import Path
BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import r1_meity_config as meity
import r1_participant_simulation_profile as profile
import r1_four_uav_coordination as coord
import sim_command_bridge as bridge
import mesh_transport as mesh
from delivery_metrics import validate_hops
ROOT = BASE.parent.parent
PARAMS = ROOT / 'meity_grand_challenge/test/params.yaml'


def expect_error(fn, needle, exc=Exception):
    try:
        fn()
    except exc as e:
        return needle.lower() in str(e).lower(), str(e)[:140]
    return False, 'no exception'


def t_config_exact_10_and_100():
    ok = (meity.MAX_SPEED_MS == 10.0 and meity.MAX_HOP_M == 100.0
          and profile.SAFETY_LIMITS['max_speed_ms'] == 10.0
          and profile.SAFETY_LIMITS['max_hop_m'] == 100.0)
    return ok, {'speed': meity.MAX_SPEED_MS, 'range': meity.MAX_HOP_M}


def t_participant_params_updated():
    text = PARAMS.read_text(encoding='utf-8')
    lines = [l for l in text.splitlines() if l.strip().startswith('R_COMM:')]
    ok = (len(lines) == 1 and '100' in lines[0] and 'R_COMM: 50' not in text)
    return ok, {'R_COMM': lines[0].strip()[:70] if lines else 'missing'}


def t_coordination_speed_boundary():
    ok10 = coord.validate_waypoint((1.0, 2.0), 15.0, 10.0)['speed_ms'] == 10.0
    rejected, detail = expect_error(
        lambda: coord.validate_waypoint((1.0, 2.0), 15.0, 10.1),
        'speed above 10 m/s', coord.CoordinationError)
    return ok10 and rejected, {'rejected': detail}


def t_command_bridge_speed_boundary():
    src = bridge.__file__ and Path(bridge.__file__).read_text(encoding='utf-8')
    markers_ok = ('speed limit 10 m/s violated' in src
                  and 'velocity exceeds 10 m/s' in src
                  and 'speed limit 5 m/s' not in src
                  and 'velocity exceeds 5 m/s' not in src)
    return markers_ok, {'markers_ok': markers_ok}


def t_mesh_range_boundary():
    at_limit = {'A': (0.0, 0.0), 'B': (100.0, 0.0)}
    beyond_limit = {'A': (0.0, 0.0), 'C': (100.1, 0.0)}
    model = mesh.MeshTransport(at_limit)
    ok_at = model.route('A', 'B') is not None
    ok_over = mesh.MeshTransport(beyond_limit).route('A', 'C') is None
    clamped = mesh.MeshTransport(at_limit, max_hop_m=150.0).max_hop_m == 100.0
    return ok_at and ok_over and clamped, {'max_hop_m': model.max_hop_m}


def t_hop_validator_boundary():
    within = validate_hops([{'hop_distance_m': 100.0, 'sender': 'A', 'receiver': 'B'}])
    beyond = validate_hops([{'hop_distance_m': 100.1, 'sender': 'A', 'receiver': 'B'}])
    over_config, _ = expect_error(
        lambda: validate_hops([], max_hop_m=101.0), 'cannot exceed 100 m', ValueError)
    return (within['all_hops_within_limit'] and not beyond['all_hops_within_limit']
            and over_config), {'within': within['all_hops_within_limit'],
                               'beyond': beyond['all_hops_within_limit']}


def t_no_hidden_5_or_50_active():
    active = [BASE / n for n in [
        'r1_meity_config.py', 'sim_command_bridge.py',
        'r1_complete_mission_lifecycle.py', 'r1_four_uav_coordination.py',
        'r1_participant_simulation_profile.py']]
    blob = '\n'.join(p.read_text(encoding='utf-8') for p in active)
    ok = ('MAX_SPEED_MS = 5.0' not in blob and 'MAX_HOP_M = 50' not in blob
          and 'R_COMM: 50' not in PARAMS.read_text(encoding='utf-8'))
    return ok, {'hidden_conflicts': 0 if ok else 1}


TESTS = [
    ('config_exact', t_config_exact_10_and_100),
    ('participant_params', t_participant_params_updated),
    ('coordination_speed_boundary', t_coordination_speed_boundary),
    ('command_bridge_speed_boundary', t_command_bridge_speed_boundary),
    ('mesh_range_boundary', t_mesh_range_boundary),
    ('hop_validator_boundary', t_hop_validator_boundary),
    ('no_hidden_conflicts', t_no_hidden_5_or_50_active),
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
