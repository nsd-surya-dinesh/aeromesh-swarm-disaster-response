#!/usr/bin/env python3
"""READ-ONLY preflight for the bounded four-UAV rehearsal.

This tool never launches Gazebo/SITL/UAVSim, sends MAVLink commands, or changes
configuration. It validates local prerequisites, regenerates the official world
deterministically with seed 17 (no simulation), and prints the exact command to
use only after a separate written runtime GO and all gates are verified.
"""
from __future__ import annotations

import hashlib, importlib.util, json, os, shutil, sys
from pathlib import Path

ROOT = Path('/home/surya/pushpak_native')
UAVSIM = ROOT / 'uavsim'
SCENARIO = UAVSIM / 'scenarios/forest_rescue.yaml'
WORLD = UAVSIM / 'build/worlds/rescue.sdf'
MANIFEST = Path('/tmp/uavsim/rescue/manifest.json')
WORLD_SHA = '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
SCENARIO_SHA = '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
EXPECTED_PORTS = {1: 14650, 2: 14660, 3: 14670, 4: 14680}

REHEARSAL_CMD = (
    'cd /home/surya/pushpak_native && source /opt/ros/humble/setup.bash && '
    'python3 ss_diagnostics/ss_meity_mission/r1_participant_gazebo_launch.py '
    '--enable-participant-headless-rendering up uavsim/scenarios/forest_rescue.yaml '
    '--team SS_REHEARSAL --seed 17')
SHUTDOWN_CMD = (
    'cd /home/surya/pushpak_native && source /opt/ros/humble/setup.bash && '
    './uavsim/bin/uavsim down uavsim/scenarios/forest_rescue.yaml')


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main() -> int:
    result = {'classification': 'SS_READONLY_REHEARSAL_PREFLIGHT', 'launched': False,
              'checks': {}, 'missing': [], 'gated': True}
    result['checks']['world_sha256'] = sha(WORLD)
    result['checks']['scenario_sha256'] = sha(SCENARIO)
    if result['checks']['world_sha256'] != WORLD_SHA:
        result['missing'].append('official world hash mismatch')
    if result['checks']['scenario_sha256'] != SCENARIO_SHA:
        result['missing'].append('official scenario hash mismatch')
    result['checks']['ros_setup'] = Path('/opt/ros/humble/setup.bash').is_file()
    result['checks']['rosbag2_py'] = importlib.util.find_spec('rosbag2_py') is not None
    result['checks']['pymavlink'] = importlib.util.find_spec('pymavlink') is not None
    result['checks']['cv2'] = importlib.util.find_spec('cv2') is not None
    result['checks']['numpy'] = importlib.util.find_spec('numpy') is not None
    result['checks']['sim_vehicle'] = shutil.which('sim_vehicle.py')
    result['checks']['mavproxy'] = shutil.which('mavproxy.py')
    for key in ('rosbag2_py', 'pymavlink', 'cv2', 'numpy', 'sim_vehicle', 'mavproxy'):
        if not result['checks'][key]:
            result['missing'].append(key + ' unavailable')
    try:
        sys.path.insert(0, str(UAVSIM))
        from uavsim import scenario, orchestrator
        scn = scenario.load(str(SCENARIO))
        plan = orchestrator.plan(scn, check_environment=False, roi_seed=17)
        instances = plan.instances
        sysids = sorted(int(i.sysid) for i in instances)
        ports = sorted(int(i.endpoint.split(':')[-1]) for i in instances
                       if hasattr(i, 'endpoint') and ':' in str(i.endpoint))
        result['checks']['fleet_count'] = len(instances)
        result['checks']['sysids'] = sysids
        result['checks']['observed_ports'] = ports
        result['checks']['world_hash_after_seeded_plan'] = sha(WORLD)
        if sysids != [1, 2, 3, 4] or len(instances) != 4:
            result['missing'].append('four-UAV fleet identity invalid')
        if sha(WORLD) != WORLD_SHA:
            result['missing'].append('seeded plan changed official world')
    except Exception as exc:
        result['missing'].append('seeded plan failed: ' + type(exc).__name__)
    try:
        sys.path.insert(0, str(ROOT / 'ss_diagnostics/ss_meity_mission'))
        import r1_gemini_credentials as gc
        result['checks']['gemini_credential_source'] = gc.source()
    except Exception:
        result['checks']['gemini_credential_source'] = 'UNAVAILABLE'
    result['checks']['terrain_reference_env'] = (
        'PRESENT' if (os.environ.get('SS_TERRAIN_REFERENCE_FILE')
                      or os.environ.get('SS_TERRAIN_REFERENCE_JSON')) else 'MISSING')
    result['checks']['runtime_manifest'] = 'PRESENT' if MANIFEST.exists() else 'ABSENT'
    result['commands'] = {'rehearsal': REHEARSAL_CMD, 'shutdown': SHUTDOWN_CMD}
    result['gates'] = {
        'runtime_go': 'MISSING', 'signed_approvals': 'MISSING',
        'approved_calibration': 'MISSING', 'approved_terrain_reference': 'MISSING',
        'external_gcs_trust': 'MISSING', 'genuine_camera_frames': 'MISSING',
    }
    result['status'] = 'LOCAL_PREREQUISITES_PASS' if not result['missing'] else 'LOCAL_PREREQUISITES_FAIL'
    result['ready_to_launch'] = False
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if not result['missing'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
