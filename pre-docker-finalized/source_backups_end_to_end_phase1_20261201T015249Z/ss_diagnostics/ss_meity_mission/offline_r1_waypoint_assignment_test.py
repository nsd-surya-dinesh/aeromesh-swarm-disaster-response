#!/usr/bin/env python3
"""TEST ONLY planner-waypoint assignment contract tests."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_planner_waypoint_assignment as wpa
import r1_execution_evidence as ee
import ss_world_geometry as wg

OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_waypoint_assignment_results.json')
SOURCE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=wpa.WaypointAssignmentError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def fixture(waypoints=None, **overrides):
    geometry = wg.WorldGeometry()
    snap = wg.make_immutable_snapshot(
        geometry, mission_id='wp-mission', attempt=1, source_hash='a' * 64).record()
    points = waypoints if waypoints is not None else [(0.0, 0.0), (0.0, 20.0)]
    params = {
        'mission_id': 'wp-mission', 'task_id': 'roi_8', 'uav_id': 1, 'attempt': 1,
        'roi_id': 'roi_8', 'waypoints': points, 'altitude_m': 15.0,
        'route_m': math.hypot(615.0, 0.0) + 20.0,
        'duration_s': (math.hypot(615.0, 0.0) + 20.0) / 10.0,
        'return_m': math.hypot(points[-1][0] + 615.0, points[-1][1]),
        'gcs_pose_enu': (-615.0, 0.0),
        'geometry_snapshot_sha256': snap['snapshot_sha256'],
    }
    params.update(overrides)
    return wpa.build(**params), snap


def validate(record, snap, **expected):
    opts = {'mission_id': 'wp-mission', 'task_id': 'roi_8',
            'uav_id': 1, 'attempt': 1, 'geometry_snapshot': snap,
            'gcs_pose_enu': (-615.0, 0.0)}
    opts.update(expected)
    return wpa.validate(record, **opts)


def t_valid_waypoint_assignment():
    record, snap = fixture()
    result = validate(record, snap)
    assert result['status'] == 'PASS' and result['waypoint_count'] == 2
    return result


def t_malformed_schema_and_fields():
    record, snap = fixture()
    bad = dict(record, schema='SS_R1_PLANNER_WAYPOINTS_V9')
    a = expect_error(lambda: validate(bad, snap), 'unsupported waypoint assignment schema')
    bad2 = dict(record)
    del bad2['route_m']
    b = expect_error(lambda: validate(bad2, snap), 'missing waypoint field: route_m')
    bad3 = dict(record, unexpected='TEST_ONLY')
    c = expect_error(lambda: validate(bad3, snap), 'unknown waypoint field')
    return {'bad_schema': a, 'missing_field': b, 'unknown_field': c}


def t_oversized_waypoints():
    points = [(float(x), 0.0) for x in range(-100, 250)]
    record, snap = fixture(points)
    return expect_error(lambda: validate(record, snap), 'waypoint count invalid or oversized')


def t_reordered_waypoints():
    record, snap = fixture()
    reordered = dict(record, waypoints=list(reversed(record['waypoints'])))
    return expect_error(lambda: validate(reordered, snap), 'waypoint ordering or bytes altered')


def t_duplicate_waypoints():
    record, snap = fixture(waypoints=[(0.0, 0.0), (0.0, 0.0)])
    return expect_error(lambda: validate(record, snap), 'duplicate waypoint')


def t_unauthorized_identity():
    record, snap = fixture()
    checks = []
    for key, value, reason in [
        ('mission_id', 'other', 'mission_id mismatch'),
        ('task_id', 'other', 'task_id mismatch'),
        ('uav_id', 2, 'uav_id mismatch'),
        ('attempt', 2, 'attempt mismatch'),
    ]:
        bad = dict(record, **{key: value})
        core = {k: v for k, v in bad.items() if k != 'assignment_sha256'}
        import hashlib
        bad['assignment_sha256'] = hashlib.sha256(
            json.dumps(core, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        checks.append(expect_error(lambda r=bad: validate(r, snap), reason))
    return {'identity_rejections': checks}


def t_stale_and_reassignment():
    record, snap = fixture()
    stale = expect_error(lambda: validate(record, snap, attempt=2), 'attempt mismatch')
    reassigned = wpa.build(
        mission_id='wp-mission', task_id='roi_8', uav_id=2, attempt=2, roi_id='roi_8',
        waypoints=[(0.0, 0.0)], altitude_m=15.0, route_m=635.0, duration_s=63.5,
        return_m=615.0, gcs_pose_enu=(-615.0, 0.0),
        geometry_snapshot_sha256=snap['snapshot_sha256'])
    other = expect_error(lambda: wpa.validate(
        reassigned, mission_id='wp-mission', task_id='roi_8', uav_id=1,
        attempt=1, geometry_snapshot=snap, gcs_pose_enu=(-615.0, 0.0)), 'uav_id mismatch')
    return {'stale': stale, 'reassignment_requires_new_owner_attempt': other}


def t_enu_to_ned():
    assert wpa.enu_to_ned((10.0, 20.0), 15.0) == (20.0, 10.0, -15.0)
    a = expect_error(lambda: wpa.enu_to_ned((0.0, 0.0), 9.0),
                     'altitude below 10 m')
    return {'north_y_east_x_down_neg_z': True, 'low_altitude_rejected': a}


def t_altitude_and_endurance():
    record, snap = fixture()
    low = dict(record, altitude_m=9.0)
    a = expect_error(lambda: validate(low, snap), 'altitude outside 10..120 m envelope')
    long = dict(record, duration_s=900.0)
    b = expect_error(lambda: validate(long, snap), 'endurance infeasible')
    return {'low_altitude_rejected': a, 'endurance_rejected': b}


def t_geometry_binding_and_return():
    record, snap = fixture()
    other = wg.make_immutable_snapshot(
        wg.WorldGeometry(world_width_m=500.0, world_height_m=500.0),
        mission_id='wp-mission', attempt=1, source_hash='b' * 64).record()
    a = expect_error(lambda: validate(record, other), 'geometry snapshot binding mismatch')
    bad_return = dict(record, return_m=1.0)
    b = expect_error(lambda: validate(bad_return, snap), 'return distance mismatch')
    return {'geometry_binding': a, 'return_distance': b}


def t_partial_mission_no_completion():
    record, snap = fixture()
    result = validate(record, snap)
    assert 'claimed_complete_coverage' not in result
    assert record['feasible'] is True
    return {'no_completion_claim_in_representation': True}


def t_adapter_allowlists_and_pipeline():
    assert len(ee.V1_ALLOWED_FIELDS) == 15
    assert len(ee.V2_ALLOWED_FIELDS) == 35
    assert wpa.SCHEMA not in ee.V2_ALLOWED_FIELDS  # carried via extensions
    pipeline = (SOURCE / 'pipeline.py').read_text()
    for marker in ('r1_planner_waypoint_assignment', 'r1_survey_executor',
                   'complete_task_with_evidence'):
        assert marker not in pipeline
    return {'allowlists_preserved': True, 'pipeline_unwired': True}


import json  # noqa: E402

for name, fn in [
    ('valid_waypoint_assignment', t_valid_waypoint_assignment),
    ('malformed_schema_and_fields', t_malformed_schema_and_fields),
    ('oversized_waypoints', t_oversized_waypoints),
    ('reordered_waypoints', t_reordered_waypoints),
    ('duplicate_waypoints', t_duplicate_waypoints),
    ('unauthorized_identity', t_unauthorized_identity),
    ('stale_and_reassignment', t_stale_and_reassignment),
    ('enu_to_ned', t_enu_to_ned),
    ('altitude_and_endurance', t_altitude_and_endurance),
    ('geometry_binding_and_return', t_geometry_binding_and_return),
    ('partial_mission_no_completion', t_partial_mission_no_completion),
    ('adapter_allowlists_and_pipeline', t_adapter_allowlists_and_pipeline),
]:
    check(name, fn)

passed = sum(1 for item in results if item['status'] == 'PASS')
OUT.write_text(json.dumps({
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
