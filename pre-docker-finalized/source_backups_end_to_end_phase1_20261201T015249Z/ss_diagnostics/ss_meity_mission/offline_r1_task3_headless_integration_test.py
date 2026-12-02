#!/usr/bin/env python3
"""TEST ONLY: participant headless execution and optional viewer integration."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(ROOT / 'uavsim'))

import r1_participant_gazebo_launch as launch
import run_offline_regressions as runner
import sim_command_bridge as bridge
from uavsim.supervisor import Supervisor
from uavsim.spawner import Spawner

WORLD = '/home/surya/pushpak_native/uavsim/build/worlds/rescue.sdf'
RESULTS = []
OUT = ROOT / 'final_evidence/task3_headless_integration_offline_results.json'
HEADLESS_ARGV = ['gz', 'sim', '-v3', '-r', '-s', '--headless-rendering', WORLD]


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


def clear():
    for key in (launch.MODE_ENV, launch.HEADLESS_ENV, launch.GUI_CONFIG_ENV):
        os.environ.pop(key, None)


def spec(cmd=None, name='gazebo'):
    class S:
        def __init__(self):
            self.name = name
            self.cmd = list(cmd or ['gz', 'sim', '-v3', '-r', WORLD])
            self.env = {}
    return S()


def t_headless_argv_exact():
    clear()
    os.environ[launch.MODE_ENV] = 'headless'
    argv = launch.gazebo_argv(3, WORLD)
    assert argv == HEADLESS_ARGV, argv
    return {'argv': argv}


def t_default_mode_headless():
    clear()
    assert launch.resolve_mode() == 'headless'
    return {'default': 'headless'}


def t_explicit_gui_argv():
    clear()
    os.environ[launch.MODE_ENV] = 'gui'
    argv = launch.gazebo_argv(3, WORLD, gui_config='/c.config')
    assert argv == ['gz', 'sim', '-v3', '-r', '--gui-config', '/c.config', WORLD], argv
    assert '-s' not in argv and launch.HEADLESS_FLAG not in argv
    return {'argv': argv}


def t_headless_spec_injection_exact():
    clear()
    os.environ[launch.MODE_ENV] = 'headless'
    s = spec()
    launch.inject_server_only(s)
    launch.inject_headless_rendering(s)
    assert s.cmd == HEADLESS_ARGV, s.cmd
    assert s.cmd.count('-s') == 1
    return {'argv': s.cmd}


def t_gui_wait_bypass_headless_only():
    clear()
    original_run, original_wait = Supervisor.run, Spawner.wait_for_gui
    try:
        os.environ[launch.MODE_ENV] = 'headless'
        assert launch.install() is True
        assert Spawner.wait_for_gui(None) is True
        assert Spawner.wait_for_gui is not original_wait
        launch.uninstall()
        assert Spawner.wait_for_gui is original_wait
        clear()
        os.environ[launch.MODE_ENV] = 'gui'
        assert launch.install() is True
        assert Spawner.wait_for_gui is original_wait
        launch.uninstall()
        assert Supervisor.run is original_run
    finally:
        clear()
        launch.uninstall()
        Supervisor.run, Spawner.wait_for_gui = original_run, original_wait
    return {'headless_wait_bypassed': True, 'gui_wait_preserved': True}


def t_legacy_headless_has_no_server_flag():
    clear()
    os.environ[launch.HEADLESS_ENV] = '1'
    argv = launch.gazebo_argv(3, WORLD)
    assert '-s' not in argv and launch.HEADLESS_FLAG in argv
    return {'legacy_argv': argv}


def t_official_hashes_preserved():
    world = hashlib.sha256(Path(WORLD).read_bytes()).hexdigest()
    scenario = hashlib.sha256((ROOT / 'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world == '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world': world, 'scenario': scenario}


def t_scene_broadcaster_preserved():
    text = Path(WORLD).read_text(errors='replace')
    assert 'gz-sim-scene-broadcaster-system' in text
    assert 'gz-sim-user-commands-system' in text
    return {'scene_broadcaster': True, 'user_commands': True}


def t_recorder_independent_of_gui():
    orchestrator = (ROOT / 'uavsim/uavsim/orchestrator.py').read_text()
    for marker in ('recorder_process', 'wait_recording', 'stop_recorder', 'runlog.finish'):
        assert marker in orchestrator, marker
    launcher = (BASE / 'r1_participant_gazebo_launch.py').read_text()
    assert 'recorder_process' not in launcher
    return {'recorder_start_stop_preserved': True}


def t_viewer_argv_exact():
    clear()
    argv = launch.viewer_argv('PART2_VIEW', '/c.config')
    assert argv == ['gz', 'sim', '-g', '--gui-config', '/c.config'], argv
    return {'argv': argv}


def t_viewer_no_second_server():
    argv = launch.viewer_argv('PART2_VIEW')
    assert '-s' not in argv and '-r' not in argv and WORLD not in argv
    return {'second_server': False}


def t_viewer_partition_mismatch_rejected():
    return expect(lambda: launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='B', world_path=WORLD,
        expected_world=WORLD), 'partition mismatch')


def t_viewer_world_mismatch_rejected():
    return expect(lambda: launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='A', world_path=WORLD,
        expected_world='/other.sdf'), 'world mismatch')


def t_viewer_server_flag_rejected():
    return expect(lambda: launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='A', world_path=WORLD,
        expected_world=WORLD,
        viewer_cmd=['gz', 'sim', '-g', '-s']), 'must use -g only')


def t_viewer_world_load_rejected():
    return expect(lambda: launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='A', world_path=WORLD,
        expected_world=WORLD,
        viewer_cmd=['gz', 'sim', '-g', WORLD]), 'must not load a second world')


def t_viewer_server_not_headless_rejected():
    return expect(lambda: launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='A', world_path=WORLD,
        expected_world=WORLD,
        server_argv=['gz', 'sim', '-v3', '-r', WORLD]), 'not in server-only mode')


def t_viewer_allowed():
    verdict = launch.validate_viewer_attachment(
        server_partition='A', viewer_partition='A', world_path=WORLD,
        expected_world=WORLD, server_argv=HEADLESS_ARGV)
    assert verdict['status'] == 'VIEWER_ATTACHMENT_ALLOWED'
    assert verdict['second_server'] is False
    return verdict


def t_invalid_mode_rejected():
    clear()
    os.environ[launch.MODE_ENV] = 'unknown'
    return expect(lambda: launch.mode_value(), 'unsupported participant Gazebo mode')


def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


def t_default_disabled_preserved():
    clear()
    original = Supervisor.run
    assert launch.install() is False
    assert Supervisor.run is original
    return {'install_default': False}


def t_no_ground_truth_literal():
    src = (BASE / 'r1_participant_gazebo_launch.py').read_text()
    assert 'ground_truth' + '.json' not in src
    return {'ground_truth_read': False}


def t_runner_includes_suite():
    names = [n for n, _ in runner.TESTS]
    assert 'r1_task3_headless' in names
    assert runner.EXPECTED_CHECKS['r1_task3_headless'] == 22
    return {'suite_count': len(names)}


CASES = [
 ('headless_argv_exact', t_headless_argv_exact),
 ('default_mode_headless', t_default_mode_headless),
 ('explicit_gui_argv', t_explicit_gui_argv),
 ('headless_spec_injection_exact', t_headless_spec_injection_exact),
 ('gui_wait_bypass_headless_only', t_gui_wait_bypass_headless_only),
 ('legacy_headless_has_no_server_flag', t_legacy_headless_has_no_server_flag),
 ('official_hashes_preserved', t_official_hashes_preserved),
 ('scene_broadcaster_preserved', t_scene_broadcaster_preserved),
 ('recorder_independent_of_gui', t_recorder_independent_of_gui),
 ('viewer_argv_exact', t_viewer_argv_exact),
 ('viewer_no_second_server', t_viewer_no_second_server),
 ('viewer_partition_mismatch_rejected', t_viewer_partition_mismatch_rejected),
 ('viewer_world_mismatch_rejected', t_viewer_world_mismatch_rejected),
 ('viewer_server_flag_rejected', t_viewer_server_flag_rejected),
 ('viewer_world_load_rejected', t_viewer_world_load_rejected),
 ('viewer_server_not_headless_rejected', t_viewer_server_not_headless_rejected),
 ('viewer_allowed', t_viewer_allowed),
 ('invalid_mode_rejected', t_invalid_mode_rejected),
 ('physical_safety_unchanged', t_physical_safety_unchanged),
 ('default_disabled_preserved', t_default_disabled_preserved),
 ('no_ground_truth_literal', t_no_ground_truth_literal),
 ('runner_includes_suite', t_runner_includes_suite),
]

for name, fn in CASES:
    check(name, fn)
clear()
launch.uninstall()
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
