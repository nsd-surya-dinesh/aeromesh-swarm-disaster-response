#!/usr/bin/env python3
"""TEST ONLY full-forest coverage, revisit, endurance and return-path tests."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_forest_coverage_planner as cp
import ss_world_geometry as wg

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_forest_planner')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_forest_coverage_results.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=cp.ForestPlanningError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def geometry():
    return wg.WorldGeometry()


def t_full_forest_grid():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=20.0)
    xmin, xmax, ymin, ymax = geometry().effective_mission_boundary()
    assert len(grid) > 20
    assert all(xmin <= x <= xmax and ymin <= y <= ymax for x, y in grid)
    return {'waypoints': len(grid), 'boundary': [xmin, xmax, ymin, ymax]}


def t_multi_uav_allocation():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=100.0)
    result = cp.allocate_forest([1, 2, 3, 4], grid, (-615.0, 0.0))
    assert result['unassigned_waypoints'] == 0
    assert len(result['allocations']) == 4
    assert all(a.feasible for a in result['allocations'])
    assert all(a.duration_s <= result['budget_s'] + 1e-9 for a in result['allocations'])
    assert result['claimed_complete_coverage'] is False
    return {'uavs': len(result['allocations']),
            'max_duration_s': max(a.duration_s for a in result['allocations']),
            'budget_s': result['budget_s']}


def t_strict_endurance_cap():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=40.0)
    rejected = expect_error(
        lambda: cp.allocate_forest([1], grid, (-615.0, 0.0), endurance_s=1200.0),
        'endurance must be <= 1080.0 s')
    return {'endurance_1200_rejected': True, 'detail': rejected}


def t_revisit_early_site():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=100.0)
    alloc = cp.allocate_forest([1, 2, 3, 4], grid, (-615.0, 0.0))
    site = {'site_id': 'site_0', 'appear_s': 30.0, 'enu': (0.0, 0.0)}
    schedule = cp.plan_revisits([site], alloc, (-615.0, 0.0))
    entry = schedule['entries'][0]
    assert entry.feasible and entry.visit_s is not None
    assert entry.visit_s >= 30.0
    return {'site': entry.summary()}


def t_revisit_late_site_multi_sortie():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=100.0)
    alloc = cp.allocate_forest([1, 2, 3, 4], grid, (-615.0, 0.0))
    site = {'site_id': 'site_9', 'appear_s': 1800.0, 'enu': (0.0, 0.0)}
    schedule = cp.plan_revisits([site], alloc, (-615.0, 0.0))
    entry = schedule['entries'][0]
    assert entry.feasible and entry.sortie_index >= 1
    assert entry.visit_s >= 1800.0
    return {'site': entry.summary()}


def t_revisit_infeasible_site():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=100.0)
    alloc = cp.allocate_forest([1], grid, (-615.0, 0.0))
    site = {'site_id': 'remote', 'appear_s': 100.0, 'enu': (900.0, 900.0)}
    schedule = cp.plan_revisits([site], alloc, (-615.0, 0.0))
    entry = schedule['entries'][0]
    assert not entry.feasible and entry.reason == 'NO_UAV_ALLOCATION_FOR_SITE'
    assert schedule['unvisited_sites'] == ['remote']
    assert schedule['claimed_complete_coverage'] is False
    return {'site': entry.summary()}


def t_dense_full_forest_capacity_report():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=20.0)
    result = cp.allocate_forest([1, 2, 3, 4], grid, (-615.0, 0.0))
    assert any(not a.feasible and a.reason == 'ENDURANCE_INFEASIBLE'
               for a in result['allocations'])
    assert result['claimed_complete_coverage'] is False
    return {'waypoints': len(grid), 'budget_s': result['budget_s'],
            'infeasible_uavs': [a.uav_id for a in result['allocations'] if not a.feasible],
            'complete_coverage_claimed': False}


def t_appearance_bounds():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=40.0)
    alloc = cp.allocate_forest([1], grid, (-615.0, 0.0))
    bad = expect_error(
        lambda: cp.plan_revisits([{'site_id': 'bad', 'appear_s': 1801.0,
                                   'enu': (0.0, 0.0)}], alloc, (-615.0, 0.0)),
        'appear_s outside 30..1800 s')
    return {'late_appearance_rejected': True, 'detail': bad}


def t_return_path_manifest_no_rtl():
    manifest = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0, 0.0, 0.0, 0.0]}}
    path = cp.build_return_path(manifest, altitude_m=15.0)
    assert path.gcs_pose_enu == (-615.0, 0.0)
    assert path.rtl_used is False and path.landing_verification_required is True
    ned = path.ned_targets(15.0)
    assert ned['final_ned'] == (0.0, -615.0, -15.0)
    assert ned['rtl_used'] is False
    return {'gcs_enu': path.gcs_pose_enu, 'final_ned': ned['final_ned'],
            'rtl_used': False}


def t_altitude_minimum():
    manifest = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0]}}
    rejected = expect_error(
        lambda: cp.build_return_path(manifest, altitude_m=9.0),
        'minimum forest cruise altitude is 10 m')
    return {'below_10m_rejected': True, 'detail': rejected}


def t_landing_verification():
    ack_only = cp.verify_landing({'command_ack': 0})
    assert ack_only['landing_verified'] is False
    verified = cp.verify_landing({'landing_verified': True,
                                  'source': 'TEST_ONLY_LANDING_EVIDENCE'})
    assert verified['landing_verified'] is True
    return {'ack_not_landing': True, 'verified_source': verified['source']}


def t_coverage_accounting_partial():
    grid = cp.full_forest_grid(geometry(), lane_spacing_m=20.0)
    result = cp.coverage_accounting(grid, grid[:5], tolerance_m=5.0)
    assert result['covered_cells'] == 5
    assert result['unvisited_cells'] > 0
    assert result['claimed_complete_coverage'] is False
    return result


def t_no_pipeline_wiring():
    pipeline = (SOURCE / 'pipeline.py').read_text()
    for marker in ('r1_forest_coverage_planner', 'r1_survey_executor',
                   'complete_task_with_evidence'):
        assert marker not in pipeline
    core = (SOURCE / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    return {'pipeline_wired': False, 'complete_task_disabled': True}


for name, fn in [
    ('full_forest_grid', t_full_forest_grid),
    ('multi_uav_allocation', t_multi_uav_allocation),
    ('strict_endurance_cap', t_strict_endurance_cap),
    ('dense_full_forest_capacity_report', t_dense_full_forest_capacity_report),
    ('revisit_early_site', t_revisit_early_site),
    ('revisit_late_site_multi_sortie', t_revisit_late_site_multi_sortie),
    ('revisit_infeasible_site', t_revisit_infeasible_site),
    ('appearance_bounds', t_appearance_bounds),
    ('return_path_manifest_no_rtl', t_return_path_manifest_no_rtl),
    ('altitude_minimum', t_altitude_minimum),
    ('landing_verification', t_landing_verification),
    ('coverage_accounting_partial', t_coverage_accounting_partial),
    ('no_pipeline_wiring', t_no_pipeline_wiring),
]:
    check(name, fn)

passed = sum(1 for item in results if item['status'] == 'PASS')
OUT.write_text(__import__('json').dumps({
    'classification': 'TEST_ONLY',
    'tests': results,
    'summary': {'count': len(results), 'passed': passed,
                'failed': len(results) - passed},
}, indent=2, sort_keys=True))
for item in results:
    print(item['status'], item['name'], item['detail'])
print('TOTAL', len(results), 'PASS', passed, 'FAIL', len(results) - passed)
if passed != len(results):
    raise SystemExit(1)
