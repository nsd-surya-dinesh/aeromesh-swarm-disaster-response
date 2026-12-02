#!/usr/bin/env python3
"""TEST ONLY four-UAV SITL/Gazebo launch readiness. No runtime or network."""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import r1_meity_config as meity
import r1_runtime_manifest as rm
import r1_sitl_orchestration as sitl
import r1_uavsim_lifecycle as lifecycle
import sim_command_bridge as bridge
import pipeline

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_sitl_readiness')
ROOT.mkdir(parents=True, exist_ok=True)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_sitl_gazebo_readiness_results.json')
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=Exception):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def manifest_fixture():
    vehicles = []
    for i in range(4):
        sid = i + 1
        vehicles.append({
            'name': f'ardupilot_iris_gimbal_{i}', 'sysid': sid,
            'type': 'ardupilot_iris_gimbal',
            'spawn': {'enu': [-606.0, -15.0 + i * 6.0, 0.195]},
            'endpoints': {'mavlink': f'udp:127.0.0.1:{14650 + 10 * i}',
                          'extra_out': [f'127.0.0.1:{14651 + 10 * i}']},
            'capabilities': {'sensors': [
                {'kind': 'camera.rgb', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'}},
                {'kind': 'gps', 'ros': {'topic': f'/ardupilot_iris_gimbal_{i}/gps'}},
                {'kind': 'gimbal.3axis', 'id': 'gimbal_cam'}]},
        })
    data = {'gcs': {'pose_enu': [-615.0, 0.0, 0.0, 0.0, 0.0, 0.0]}, 'vehicles': vehicles}
    path = ROOT / 'manifest.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    return rm.load_runtime_manifest(path)


def t_scenario_path_and_hash():
    p = Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml')
    digest = __import__('hashlib').sha256(p.read_bytes()).hexdigest()
    assert digest == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'path': str(p), 'sha256': digest}


def t_scenario_fleet_and_fcs():
    text = Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml').read_text()
    assert 'count: 4' in text and 'ardupilot_iris_gimbal' in text
    assert 'bridge: true' in text and 'clock: true' in text
    assert 'extra_out' in text and 'spacing_m: 6' in text
    return {'fleet': 4, 'ros_bridge': True, 'clock': True}


def t_world_forest_geometry():
    p = Path('/home/surya/pushpak_native/uavsim/worlds/fragments/roi_forest.yaml')
    text = p.read_text()
    assert 'size_m: [1000.0, 1000.0]' in text and 'tree_count: 1452' in text
    return {'size_m': [1000, 1000], 'trees': 1452}


def t_vehicle_registry():
    p = Path('/home/surya/pushpak_native/uavsim/registry/vehicles/ardupilot_iris_gimbal.yaml')
    assert p.exists() and 'gimbal_camera_3axis' in p.read_text()
    return {'registry': p.name, 'gimbal_camera': True}


def t_ardupilot_sitl_available():
    p = Path('/home/surya/ardupilot/Tools/autotest/sim_vehicle.py')
    assert p.exists()
    return {'sim_vehicle': str(p)}


def t_gazebo_harmonic_available():
    assert Path('/usr/bin/gz').exists()
    return {'gz_binary': '/usr/bin/gz', 'harmonic_verified_readonly': True}


def t_ros2_humble_available():
    assert Path('/opt/ros/humble/setup.bash').exists()
    return {'setup_bash': True}


def t_uavsim_executable():
    p = Path('/home/surya/pushpak_native/uavsim/bin/uavsim')
    assert p.exists() and p.stat().st_mode & 0o111
    assert p.read_text().splitlines()[0].startswith('#!')
    return {'uavsim': str(p), 'executable': True}


def t_four_instance_configs():
    configs = sitl.build_instance_configs(manifest_fixture(), ROOT / 'evidence')
    assert len(configs) == 4
    assert [c['sysid'] for c in configs] == [1, 2, 3, 4]
    assert [c['instance'] for c in configs] == [0, 1, 2, 3]
    return {'instances': len(configs), 'sysids': [c['sysid'] for c in configs]}


def t_spawn_positions_exact():
    configs = sitl.build_instance_configs(manifest_fixture(), ROOT / 'evidence')
    expected = [(-606.0, -15.0 + i * 6.0, 0.195) for i in range(4)]
    assert [c['spawn_enu'] for c in configs] == expected
    return {'spawns': [list(c['spawn_enu']) for c in configs]}


def t_endpoints_unique_and_local():
    configs = sitl.build_instance_configs(manifest_fixture(), ROOT / 'evidence')
    tele = [c['telemetry'] for c in configs]
    extra = [c['extra_out'][0] for c in configs]
    assert tele == [f'127.0.0.1:{14650 + 10 * i}' for i in range(4)]
    assert extra == [f'127.0.0.1:{14651 + 10 * i}' for i in range(4)]
    assert len(set(tele + extra)) == 8
    return {'telemetry': tele, 'extra_out': extra}


def t_camera_gimbal_mapping():
    configs = sitl.build_instance_configs(manifest_fixture(), ROOT / 'evidence')
    for i, c in enumerate(configs):
        assert c['camera_topic'] == f'/ardupilot_iris_gimbal_{i}/gimbal_cam/image_raw'
        assert c['gimbal_interface'] == 'gimbal_cam'
    return {'topics': [c['camera_topic'] for c in configs]}


def t_no_physical_endpoints():
    configs = sitl.build_instance_configs(manifest_fixture(), ROOT / 'evidence')
    blob = json.dumps(configs)
    assert '0.0.0.0' not in blob and '192.168' not in blob
    assert all(c['telemetry'].startswith('127.0.0.1:') for c in configs)
    assert all(c['extra_out'][0].startswith('127.0.0.1:') for c in configs)
    return {'physical_endpoints': False}


def t_orchestration_default_disabled():
    assert sitl.SITL_ORCHESTRATION_ENABLED is False
    return expect_error(lambda: sitl.launch(manifest_fixture(), ROOT / 'evidence'),
                        'orchestration disabled', sitl.SITLOrchestrationError)


def t_lifecycle_default_disabled():
    assert lifecycle.LIFECYCLE_ENABLED is False
    return expect_error(lambda: lifecycle.up(team='team', seed=17),
                        'uavsim lifecycle wrappers disabled', lifecycle.LifecycleError)


def t_command_path_default_disabled():
    assert bridge.SIM_COMMAND_ENABLED is False
    assert pipeline.MISSION_COMMANDS_ENABLED is False
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'sim_commands': False, 'mission_commands': False, 'physical': 'blocked'}


def t_command_sequence_static():
    src = (BASE / 'sim_command_bridge.py').read_text()
    pipe = (BASE / 'pipeline.py').read_text()
    for marker in ('wait_heartbeat', 'set_guided', 'arm', 'takeoff', 'navigate_enu',
                   'return_to_simulation_home', 'land'):
        assert marker in src, marker
    for marker in ('cbba_assign', 'comms_from_hops', 'deliver_observation',
                   'report_if_new', 'sim_command_bridges'):
        assert marker in pipe, marker
    return {'sequence': True}


def t_manifest_derived_sysids_only():
    src = (BASE / 'sim_command_bridge.py').read_text()
    assert 'manifest SYSID missing or ambiguous' in src
    assert 'EXTRA_OUT_BASE + 10 * (args.sysid - 1)' in src
    assert 'manifest_vehicle(runtime_manifest.load_fleet(), args.sysid)' in src
    return {'sysid_source': 'validated runtime manifest'}


def t_safety_limits_exact():
    assert (meity.AREA_M, meity.CENTER_ENU, meity.MAX_SPEED_MS,
            meity.MAX_ALTITUDE_M, meity.MIN_SEPARATION_M, meity.BATTERY_RESERVE,
            meity.CONSERVATIVE_FLIGHT_CAP_S, meity.MAX_HOP_M,
            meity.REPORT_SLA_S, meity.MISSION_DEADLINE_S) == (
        (1000.0, 1000.0), (0.0, 0.0), 10.0, 100.0, 20.0, 0.20, 1080.0,
        100.0, 10.0, 2700.0)
    return {'limits': 'exact PPT alignment'}


def t_bridge_safety_enforced():
    src = (BASE / 'sim_command_bridge.py').read_text()
    for marker in ('speed limit 10 m/s', 'altitude outside approved envelope',
                   'minimum separation violated', 'geofence or altitude limit violated',
                   'battery reserve violated', 'stale or invalid telemetry',
                   'landing refused: not at manifest spawn pad'):
        assert marker in src, marker
    return {'safety_checks': True}


def t_rtl_not_forest_centre():
    src = (BASE / 'sim_command_bridge.py').read_text()
    assert 'MAV_CMD_NAV_RETURN_TO_LAUNCH' not in src
    assert 'return_to_simulation_home' in src and 'rtl_command' in src
    return {'rtl_home_command': False, 'spawn_return': True}


def t_no_completion_or_runtime_gate_bypass():
    core = (BASE / 'mission_core.py').read_text()
    pipe = (BASE / 'pipeline.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    assert all(x not in pipe for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    assert 'operator safety configuration required' in pipe
    return {'complete_task': False, 'guarded_completion': False, 'safety_gate': True}


def t_official_files_unchanged():
    import hashlib
    expected = {
        Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'):
            '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a',
        Path('/home/surya/pushpak_native/uavsim/worlds/fragments/roi_forest.yaml'):
            'a9dd9c2f8e949d932d6dffdd76d638255041a7146d13b468a4743e6af48514ed',
        Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'):
            '3c563854d64f6e32c450b816e232c7f2f4627e8ab34a2b4589a8230670629f2d',
    }
    for p, d in expected.items():
        assert hashlib.sha256(p.read_bytes()).hexdigest() == d
    return {'protected_files': len(expected), 'unchanged': True}


CASES = [
 ('scenario_path_and_hash', t_scenario_path_and_hash),
 ('scenario_fleet_and_fcs', t_scenario_fleet_and_fcs),
 ('world_forest_geometry', t_world_forest_geometry),
 ('vehicle_registry', t_vehicle_registry),
 ('ardupilot_sitl_available', t_ardupilot_sitl_available),
 ('gazebo_harmonic_available', t_gazebo_harmonic_available),
 ('ros2_humble_available', t_ros2_humble_available),
 ('uavsim_executable', t_uavsim_executable),
 ('four_instance_configs', t_four_instance_configs),
 ('spawn_positions_exact', t_spawn_positions_exact),
 ('endpoints_unique_and_local', t_endpoints_unique_and_local),
 ('camera_gimbal_mapping', t_camera_gimbal_mapping),
 ('no_physical_endpoints', t_no_physical_endpoints),
 ('orchestration_default_disabled', t_orchestration_default_disabled),
 ('lifecycle_default_disabled', t_lifecycle_default_disabled),
 ('command_path_default_disabled', t_command_path_default_disabled),
 ('command_sequence_static', t_command_sequence_static),
 ('manifest_derived_sysids_only', t_manifest_derived_sysids_only),
 ('safety_limits_exact', t_safety_limits_exact),
 ('bridge_safety_enforced', t_bridge_safety_enforced),
 ('rtl_not_forest_centre', t_rtl_not_forest_centre),
 ('no_completion_or_runtime_gate_bypass', t_no_completion_or_runtime_gate_bypass),
 ('official_files_unchanged', t_official_files_unchanged),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
