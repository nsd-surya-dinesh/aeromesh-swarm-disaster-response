#!/usr/bin/env python3
"""TEST ONLY MEITY sample-scenario PPT alignment checks. No runtime."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import pipeline
import r1_meity_config as meity
import r1_manifest_adapter as adapter
import r1_survey_integration as survey
import r1_relay_integration as relay

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_ppt_alignment')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_ppt_alignment_results.json')
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def plan():
    gt = pipeline.load_ground_truth(
        Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_roi8live_20261125T175746Z'))
    return survey.build_survey_plan(adapter.build_manifest(), gt, gcs_pose=meity.CENTER_ENU)


def t_config_exact_values():
    expected = {
        'AREA_M': (1000.0, 1000.0), 'CENTER_ENU': (0.0, 0.0),
        'MISSION_DEADLINE_S': 2700.0, 'UAV_COUNT': 4,
        'MAX_SPEED_MS': 10.0, 'MAX_FLIGHT_TIME_S': 1200.0,
        'CONSERVATIVE_FLIGHT_CAP_S': 1080.0,
        'BATTERY_RESERVE': 0.20, 'PLANNING_BUDGET_S': 864.0,
        'MAX_ALTITUDE_M': 100.0, 'MIN_SEPARATION_M': 20.0,
        'MAX_HOP_M': 100.0, 'POI_COUNT': 10, 'REPORT_SLA_S': 10.0,
        'LANE_SPACING_M': 100.0,
    }
    actual = {k: getattr(meity, k) for k in expected}
    assert actual == expected, (actual, expected)
    return {'fields': len(expected), 'values': 'exact'}


def t_ppt_source_hash():
    ppt = Path('/mnt/c/Users/umash/Downloads/sample scenario for GC 1.pptx')
    digest = hashlib.sha256(ppt.read_bytes()).hexdigest()
    assert digest == 'fdae2c88725f13e1d3cba51092093698f02c5347391d7dce46a5e6353cb9aa7b'
    return {'sha256': digest}


def t_planner_uses_operational_center():
    p = plan()
    assert p['return_to_spawn'] is True and p['rtl'] is False
    assert set(p['spawn_points']) == {1, 2, 3, 4}
    assert all(tuple(s)[:2] == p['gcs_pose'] for s in p['spawn_points'].values())
    return {'spawns': len(p['spawn_points']), 'return_to_spawn': True, 'rtl': False}


def t_pipeline_not_using_scenario_gcs():
    text = (BASE / 'pipeline.py').read_text()
    assert "gcs_pose = tuple(float(v) for v in ss_manifest.get('gcs_pose_enu', meity.CENTER_ENU))" in text
    assert 'gcs_pose = survey.scenario_gcs_pose' not in text
    return {'pipeline_uses_manifest_gcs': True}


def t_speed_is_ten_ms():
    p = plan()
    assert p['speed_ms'] == 10.0
    assert all(s['duration_s'] == round(s['route_m'] / 10.0, 3)
               for s in p['allocations']['sorties'])
    return {'speed_ms': 10.0, 'sorties': len(p['allocations']['sorties'])}


def t_sorties_within_conservative_cap():
    p = plan()
    for s in p['allocations']['sorties']:
        assert s['duration_s'] <= 864.0 + 1e-9, s
        assert s['end_s'] <= 2700.0 + 1e-9, s
        assert s['rtl'] is False
        assert s['altitude_m'] <= 100.0
    return {'max_duration_s': max(s['duration_s'] for s in p['allocations']['sorties']),
            'deadline_s': 2700.0}


def t_four_uav_allocations():
    p = plan()
    allocs = p['allocations']['allocations']
    assert len(allocs) == 4 and all(a.feasible for a in allocs)
    return {'uavs': [a.uav_id for a in allocs]}


def t_all_ten_pois_feasible_within_deadline():
    p = plan()
    assert len(p['poi_plan']) == 10
    assert all(item['feasible'] for item in p['poi_plan'])
    assert p['revisits']['unvisited_sites'] == []
    assert all(item['visit_s'] <= 2700.0 for item in p['poi_plan'])
    return {'pois': 10, 'latest_visit_s': max(i['visit_s'] for i in p['poi_plan'])}


def t_late_spawn_revisit_after_appearance():
    p = plan()
    late = [e for e in p['revisits']['entries'] if e['appear_s'] >= 1200.0]
    assert late
    assert all(e['visit_s'] >= e['appear_s'] for e in late)
    assert all(e['visit_s'] <= 2700.0 for e in late)
    return {'late_pois': len(late), 'max_visit_s': max(e['visit_s'] for e in late)}


def t_report_sla_ten_seconds():
    p = plan()
    assert p['report_sla_s'] == 10.0
    assert all(item['report_sla_s'] == 10.0 for item in p['poi_plan'])
    return {'sla_s': 10.0}


def t_battery_reserve_twenty_percent():
    p = plan()
    assert p['reserve_fraction'] == 0.20
    assert p['allocations']['budget_s'] == 864.0
    return {'reserve': 0.20, 'budget_s': 864.0}


def t_relay_hop_limit_100m():
    m = adapter.build_manifest()
    positions = {v['name']: (0.0, 0.0) for v in m['vehicles']}
    result = relay.build_relay_topology(m, positions, gcs_pose=(0.0, 0.0))
    assert result['violations'] == [] and result['max_hop_m'] == 100.0
    return {'max_hop_m': 100.0, 'violations': 0}


def t_coverage_not_claimed():
    p = plan()
    assert p['claimed_complete_coverage'] is False
    assert p['allocations']['claimed_complete_coverage'] is False
    assert p['revisits']['claimed_complete_coverage'] is False
    return {'coverage_claim': False}


def t_organizer_files_unchanged():
    expected = {
        Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'):
            '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a',
        Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'):
            '3c563854d64f6e32c450b816e232c7f2f4627e8ab34a2b4589a8230670629f2d',
    }
    for path, digest in expected.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    return {'protected_files': len(expected), 'unchanged': True}


def t_no_runtime_started():
    core = (BASE / 'mission_core.py').read_text()
    pipe = (BASE / 'pipeline.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    assert all(x not in pipe for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    return {'runtime_started': False, 'completion_disabled': True}


CASES = [
 ('config_exact_values', t_config_exact_values),
 ('ppt_source_hash', t_ppt_source_hash),
 ('planner_uses_operational_center', t_planner_uses_operational_center),
 ('pipeline_not_using_scenario_gcs', t_pipeline_not_using_scenario_gcs),
 ('speed_is_ten_ms', t_speed_is_ten_ms),
 ('sorties_within_conservative_cap', t_sorties_within_conservative_cap),
 ('four_uav_allocations', t_four_uav_allocations),
 ('all_ten_pois_feasible_within_deadline', t_all_ten_pois_feasible_within_deadline),
 ('late_spawn_revisit_after_appearance', t_late_spawn_revisit_after_appearance),
 ('report_sla_ten_seconds', t_report_sla_ten_seconds),
 ('battery_reserve_twenty_percent', t_battery_reserve_twenty_percent),
 ('relay_hop_limit_100m', t_relay_hop_limit_100m),
 ('coverage_not_claimed', t_coverage_not_claimed),
 ('organizer_files_unchanged', t_organizer_files_unchanged),
 ('no_runtime_started', t_no_runtime_started),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(__import__('json').dumps({'classification': 'TEST_ONLY',
                                        'tests': RESULTS,
                                        'summary': {'count': len(RESULTS),
                                                    'passed': passed,
                                                    'failed': len(RESULTS) - passed}},
                                       indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:180])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
