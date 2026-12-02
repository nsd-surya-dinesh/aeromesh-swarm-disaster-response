#!/usr/bin/env python3
"""TEST ONLY validation of SS-owned flexible world geometry configuration."""
import hashlib
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ss_world_geometry as wg

SIM = Path('/home/surya/pushpak_native/uavsim')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
FRAGMENT = SIM / 'worlds/fragments/roi_forest.yaml'
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_world_geometry_test_results.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        import traceback
        results.append((name, 'FAIL', traceback.format_exc()))


def expect_error(fn, exc_type, reason):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def t_default_1000x1000():
    config = wg.WorldGeometry()
    assert config.world_width_m == 1000.0 and config.world_height_m == 1000.0
    assert config.baseline_id == wg.BASELINE_ID
    assert config.units == 'metres'
    assert config.geometry_version == wg.DEFAULT_GEOMETRY_VERSION
    assert config.mission_area_m2() == 1_000_000.0
    assert config.world_boundary_m() == (-500.0, 500.0, -500.0, 500.0)
    assert config.gcs_pose_enu() == (-615.0, 0.0)
    validation = wg.validate_before_mission_start(config, organizer_fragment=FRAGMENT)
    assert validation['status'] == 'PASS'
    return {'baseline_id': config.baseline_id, 'area_m2': config.mission_area_m2(),
            'boundary_m': list(config.world_boundary_m()),
            'organizer_match': validation['organizer']['status']}


def t_geometry_500x500():
    config = wg.WorldGeometry(world_width_m=500.0, world_height_m=500.0)
    assert config.mission_area_m2() == 250_000.0
    assert config.world_boundary_m() == (-250.0, 250.0, -250.0, 250.0)
    assert config.gcs_pose_enu() == (-365.0, 0.0)
    assert config.survey_grid(100.0)[-1][0] == 250.0
    return {'area_m2': config.mission_area_m2(),
            'boundary_m': list(config.world_boundary_m())}


def t_larger_rectangular_geometry():
    config = wg.WorldGeometry(world_width_m=2000.0, world_height_m=1000.0)
    assert config.world_boundary_m() == (-1000.0, 1000.0, -500.0, 500.0)
    assert config.mission_area_m2() == 2_000_000.0
    grid = config.survey_grid(250.0)
    assert max(x for x, _ in grid) == 1000.0
    assert max(y for _, y in grid) == 500.0
    return {'boundary_m': list(config.world_boundary_m()),
            'area_m2': config.mission_area_m2(), 'waypoints': len(grid)}


def t_non_square_geometry():
    config = wg.WorldGeometry(world_width_m=1500.0, world_height_m=1000.0)
    assert config.world_width_m != config.world_height_m
    assert config.world_boundary_m() == (-750.0, 750.0, -500.0, 500.0)
    assert config.contains(749.0, 499.0) and not config.contains(751.0, 0.0)
    return {'square_assumption': False, 'boundary_m': list(config.world_boundary_m())}


def t_invalid_dimensions():
    a = expect_error(lambda: wg.WorldGeometry(world_width_m=0), wg.GeometryError,
                     'world dimensions must be positive')
    b = expect_error(lambda: wg.WorldGeometry(world_height_m=-10), wg.GeometryError,
                     'world dimensions must be positive')
    return {'zero_rejected': True, 'negative_rejected': True, 'detail': [a, b]}


def t_missing_coordinate_frame():
    return expect_error(lambda: wg.WorldGeometry(coordinate_frame=''),
                        wg.GeometryError, 'coordinate_frame missing or unsupported')


def t_invalid_origin():
    a = expect_error(lambda: wg.WorldGeometry(origin_x_m=float('nan')),
                     wg.GeometryError, 'origin_x_m must be finite')
    b = expect_error(lambda: wg.WorldGeometry(origin_y_m=float('inf')),
                     wg.GeometryError, 'origin_y_m must be finite')
    return {'nan_rejected': True, 'inf_rejected': True, 'detail': [a, b]}


def t_boundary_overflow():
    return expect_error(
        lambda: wg.WorldGeometry(permitted_subarea=(-600.0, 600.0, -100.0, 100.0)),
        wg.GeometryError, 'permitted_subarea outside world boundary')


def t_boundary_margin():
    config = wg.WorldGeometry(boundary_margin_m=50.0)
    assert config.mission_boundary_m() == (-450.0, 450.0, -450.0, 450.0)
    assert config.mission_area_m2() == 1_000_000.0
    rejected = expect_error(
        lambda: wg.WorldGeometry(boundary_margin_m=500.0).validate(),
        wg.GeometryError, 'boundary_margin_m invalid')
    return {'mission_boundary_m': list(config.mission_boundary_m()),
            'oversize_margin_rejected': True, 'detail': rejected}


def t_mission_subarea():
    config = wg.WorldGeometry(permitted_subarea=(-100.0, 100.0, -50.0, 50.0))
    assert config.effective_mission_boundary() == (-100.0, 100.0, -50.0, 50.0)
    assert config.contains(50.0, 20.0) and not config.contains(200.0, 0.0)
    grid = config.survey_grid(50.0)
    assert all(-100.0 <= x <= 100.0 and -50.0 <= y <= 50.0 for x, y in grid)
    return {'subarea': list(config.effective_mission_boundary()),
            'waypoints': len(grid)}


def t_geometry_version_mismatch():
    config = wg.WorldGeometry()
    return expect_error(lambda: config.validate(expected_version='SS_GEOMETRY_V2'),
                        wg.GeometryMismatchError, 'geometry version mismatch')


def t_dynamic_reconfiguration():
    first = wg.WorldGeometry()
    second = wg.WorldGeometry(world_width_m=500.0, world_height_m=500.0)
    snapshot = first.snapshot('mission-1', 'a' * 64)
    assert snapshot['immutable'] is True
    denied = expect_error(lambda: wg.reconfigure(first, second, snapshot),
                          wg.GeometryReconfigurationError,
                          'explicit safe reconfiguration procedure required')
    changed = wg.reconfigure(first, second, None)
    assert changed.world_width_m == 500.0
    assert wg.verify_evidence_geometry({'geometry_snapshot': snapshot}, snapshot) is True
    assert wg.verify_evidence_geometry({}, snapshot) is False
    return {'active_reconfigure_rejected': True, 'idle_reconfigure_ok': True,
            'evidence_snapshot_correlated': True, 'detail': denied}


def t_route_feasibility_endurance():
    config = wg.WorldGeometry()
    ok = config.feasibility(5000.0, 4, return_distance_m=500.0)
    assert ok['within_20_min_endurance'] and ok['sufficient_coverage_capacity']
    assert ok['claimed_complete_coverage'] is False
    over = config.feasibility(20000.0, 4)
    assert not over['within_20_min_endurance']
    capacity = config.feasibility(50000.0, 4)
    assert capacity['insufficient_coverage_capacity'] is True
    partition = config.partition_targets(
        [(100.0, 100.0), (-100.0, -100.0), (400.0, 400.0)], 2, 300.0)
    assert partition['claimed_complete_coverage'] is False
    assert len(partition['partitions']) == 2
    return {'feasible_route': ok['total_time_s'], 'over_endurance': over['total_time_s'],
            'insufficient_capacity': capacity['insufficient_coverage_capacity'],
            'uncovered_targets': len(partition['uncovered_targets'])}


def t_relay_hop_constraint():
    config = wg.WorldGeometry()
    plan = config.relay_plan((-615.0, 0.0), [(0.0, 0.0)])
    assert plan['feasible'] and all(h <= 100.0 for h in plan['hops_m'])
    rejected = expect_error(
        lambda: config.relay_plan((-615.0, 0.0), [(0.0, 0.0)], max_hop_m=200.0),
        wg.GeometryError, 'max_hop_m must be in (0, 100]')
    outside = config.relay_plan((-615.0, 0.0), [(900.0, 900.0)])
    assert outside['reason'] == 'NO_UAV_IN_BOUNDARY'
    return {'hops_m': plan['hops_m'], 'feasible': plan['feasible'],
            'hop_limit_expansion_rejected': True, 'detail': rejected}


def t_no_hardcoded_1000_assumptions():
    module = (SOURCE / 'ss_world_geometry.py').read_text()
    assert 'world_width_m: float = 1000.0' in module
    assert 'world_height_m: float = 1000.0' in module
    for name in ('mission_core.py', 'pipeline.py', 'control_panel.py',
                 'relay_node.py', 'mesh_transport.py', 'r1_survey_executor.py'):
        path = SOURCE / name
        if not path.exists():
            continue
        text = path.read_text()
        for marker in ('1000.0, 1000.0', '[-500.0, 500.0',
                       'world_width_m = 1000', 'world_height_m = 1000'):
            assert marker not in text, (name, marker)
    default = wg.WorldGeometry()
    larger = wg.WorldGeometry(world_width_m=2000.0)
    assert default.mission_boundary_m() != larger.mission_boundary_m()
    mismatch = expect_error(
        lambda: wg.check_organizer_geometry(
            wg.WorldGeometry(world_width_m=500.0, world_height_m=500.0), FRAGMENT),
        wg.GeometryMismatchError, 'organizer scenario geometry differs')
    match = wg.check_organizer_geometry(default, FRAGMENT)
    return {'dependent_hardcoding': False, 'boundary_derived_from_config': True,
            'organizer_mismatch_fails_closed': True,
            'organizer_fragment_sha256': match['fragment_sha256'], 'detail': mismatch}


for name, fn in [
    ('default_1000x1000_geometry', t_default_1000x1000),
    ('geometry_500x500', t_geometry_500x500),
    ('larger_rectangular_geometry', t_larger_rectangular_geometry),
    ('non_square_geometry', t_non_square_geometry),
    ('invalid_zero_negative_dimensions', t_invalid_dimensions),
    ('missing_coordinate_frame', t_missing_coordinate_frame),
    ('invalid_origin', t_invalid_origin),
    ('boundary_overflow', t_boundary_overflow),
    ('boundary_margin', t_boundary_margin),
    ('mission_subarea_inside_boundary', t_mission_subarea),
    ('geometry_version_mismatch', t_geometry_version_mismatch),
    ('dynamic_reconfiguration', t_dynamic_reconfiguration),
    ('route_feasibility_under_endurance', t_route_feasibility_endurance),
    ('relay_hop_constraint', t_relay_hop_constraint),
    ('no_hardcoded_1000_assumptions', t_no_hardcoded_1000_assumptions),
]:
    check(name, fn)

OUT.write_text(__import__('json').dumps(
    [{'name': n, 'status': s, 'detail': d} for n, s, d in results],
    indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
