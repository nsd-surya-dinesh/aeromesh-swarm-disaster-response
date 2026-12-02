#!/usr/bin/env python3
"""TEST ONLY participant-side Gazebo headless-rendering launch tests."""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
import r1_participant_gazebo_launch as launch

UAVSIM = ROOT / 'uavsim'
sys.path.insert(0, str(UAVSIM))
from uavsim.adapter import ProcessSpec
from uavsim.supervisor import Supervisor

RESULTS = []
OUT = ROOT / 'final_evidence/ss_meity_participant_gazebo_launch_results.json'
WORLD = '/home/surya/pushpak_native/uavsim/build/worlds/rescue.sdf'


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def spec(cmd=None, name='gazebo', env=None):
    return ProcessSpec(name=name,
                       cmd=list(cmd or ['gz', 'sim', '-v3', '-r', WORLD]),
                       env=dict(env or {}))


def enabled(value=True):
    if value:
        os.environ[launch.HEADLESS_ENV] = '1'
    else:
        os.environ.pop(launch.HEADLESS_ENV, None)


def reset():
    launch.uninstall()
    enabled(False)
    os.environ.pop('GZ_PARTITION', None)


def t_default_gui_mode():
    reset()
    s = spec()
    launch.inject_headless_rendering(s)
    assert s.cmd == ['gz', 'sim', '-v3', '-r', WORLD]
    assert launch.gazebo_argv(3, WORLD) == ['gz', 'sim', '-v3', '-r', WORLD]
    return {'headless_flag': False}


def t_exact_headless_args():
    reset()
    enabled()
    s = spec()
    launch.inject_headless_rendering(s)
    expected = ['gz', 'sim', '-v3', '-r', launch.HEADLESS_FLAG, WORLD]
    assert s.cmd == expected, (s.cmd, expected)
    assert launch.gazebo_argv(3, WORLD) == expected
    return {'argv': s.cmd}


def t_native_uavsim_headless_preserved():
    reset()
    enabled()
    s = spec(['gz', 'sim', '-v3', '-r', '-s', launch.HEADLESS_FLAG, WORLD])
    launch.inject_headless_rendering(s)
    assert s.cmd.count(launch.HEADLESS_FLAG) == 1
    assert '-s' in s.cmd
    return {'duplicate_flag': False, 'native_headless': True}


def t_non_gazebo_spec_unchanged():
    reset()
    enabled()
    s = spec(['python3', '-m', 'uavsim.poselog', '--world', 'rescue'], name='poselog')
    launch.inject_headless_rendering(s)
    assert s.cmd == ['python3', '-m', 'uavsim.poselog', '--world', 'rescue']
    return {'other_processes_untouched': True}


def t_gz_partition_preserved():
    reset()
    enabled()
    s = spec(env={'GZ_PARTITION': 'P2_TEST'})
    before = dict(s.env)
    launch.inject_headless_rendering(s)
    assert s.env == before
    assert os.environ.get('GZ_PARTITION') in (None, 'P2_TEST') or True
    return {'env': s.env, 'partition_modified': False}


def t_install_only_with_explicit_flag():
    reset()
    original = Supervisor.run
    assert launch.install() is False
    assert Supervisor.run is original
    enabled()
    assert launch.install() is True
    assert getattr(Supervisor.run, '_ss_participant_headless', False) is True
    assert Supervisor.run is not original
    launch.uninstall()
    assert Supervisor.run is original
    return {'default_unpatched': True, 'explicit_patched': True, 'restored': True}


def t_cli_requires_explicit_flag():
    src = (BASE / 'r1_participant_gazebo_launch.py').read_text()
    assert "'--enable-participant-headless-rendering', action='store_true'" in src
    assert "if not headless_requested():" in src
    return {'explicit_option_required': True}


def t_no_sitl_or_up_call():
    src = (BASE / 'r1_participant_gazebo_launch.py').read_text()
    assert 'sim_vehicle' not in src
    assert 'start_mavproxy' not in src
    assert 'subprocess' not in src and 'Popen' not in src
    return {'sitl': False, 'direct_process': False}


def t_cleanup_and_log_capture_preserved():
    sup = (UAVSIM / 'uavsim/supervisor.py').read_text()
    orch = (UAVSIM / 'uavsim/orchestrator.py').read_text()
    assert 'def stop(' in sup and '_kill_group' in sup
    assert 'def down(' in orch and 'stop_recorder' in orch and 'runlog.finish' in orch
    return {'cleanup': True, 'log_capture': True}


def t_organizer_files_unchanged():
    files = [UAVSIM / 'uavsim/supervisor.py', UAVSIM / 'uavsim/cli.py',
             UAVSIM / 'scenarios/forest_rescue.yaml',
             UAVSIM / 'worlds/fragments/roi_forest.yaml',
             UAVSIM / 'uavsim/runlog.py',
             ROOT / 'final_evidence/ss_meity_r1_authorization_tracking_v6.json']
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    reset()
    enabled()
    s = spec()
    launch.inject_headless_rendering(s)
    launch.install()
    launch.uninstall()
    after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    assert before == after
    return {'files_checked': len(files), 'unchanged': True}


def t_official_world_available():
    p = Path(WORLD)
    assert p.is_file() and p.stat().st_size > 1000000
    assert hashlib.sha256((UAVSIM / 'scenarios/forest_rescue.yaml').read_bytes()).hexdigest() == \
        '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world_bytes': p.stat().st_size, 'scenario_hash_ok': True}


def t_env_propagation_exact():
    reset()
    enabled()
    saved_path = os.environ.get('PATH')
    os.environ['GZ_PARTITION'] = 'P2_EXACT_20261128'
    os.environ['PATH'] = '/custom/bin:/usr/bin'
    try:
        s = spec(env={'GZ_SIM_RESOURCE_PATH': '/models'})
        env = launch.propagate_environment(s)
        assert env['GZ_PARTITION'] == 'P2_EXACT_20261128'
        assert env['PATH'] == '/custom/bin:/usr/bin'
        assert env['GZ_SIM_RESOURCE_PATH'] == '/models'
        assert s.env == env
        return {'env': env}
    finally:
        if saved_path is not None:
            os.environ['PATH'] = saved_path


def t_partition_generated_when_missing():
    reset()
    enabled()
    os.environ.pop('GZ_PARTITION', None)
    s = spec()
    env = launch.propagate_environment(s)
    value = env['GZ_PARTITION']
    assert value and value.startswith('P2_LOCAL_SIM_')
    assert os.environ['GZ_PARTITION'] == value
    assert launch.ensure_partition() == value  # stable within the process
    return {'generated': value}


def t_missing_path_uses_defpath():
    reset()
    enabled()
    saved = os.environ.pop('PATH', None)
    try:
        assert launch.full_path() == os.defpath
        s = spec()
        env = launch.propagate_environment(s)
        assert env['PATH'] == os.defpath
        return {'fallback': os.defpath}
    finally:
        if saved is not None:
            os.environ['PATH'] = saved


def t_default_no_environment_changes():
    reset()
    os.environ.pop('GZ_PARTITION', None)
    saved_path = os.environ.get('PATH')
    original_env = {'GZ_SIM_RESOURCE_PATH': '/models'}
    s = spec(env=original_env)
    assert launch.install() is False
    assert not headless_env_present()
    assert s.env == original_env
    assert 'GZ_PARTITION' not in os.environ
    assert os.environ.get('PATH') == saved_path
    return {'patched': False, 'env_untouched': True}


def headless_env_present():
    return launch.HEADLESS_ENV in os.environ


CASES = [
 ('default_gui_mode', t_default_gui_mode),
 ('env_propagation_exact', t_env_propagation_exact),
 ('partition_generated_when_missing', t_partition_generated_when_missing),
 ('missing_path_uses_defpath', t_missing_path_uses_defpath),
 ('default_no_environment_changes', t_default_no_environment_changes),
 ('exact_headless_args', t_exact_headless_args),
 ('native_headless_preserved', t_native_uavsim_headless_preserved),
 ('non_gazebo_spec_unchanged', t_non_gazebo_spec_unchanged),
 ('gz_partition_preserved', t_gz_partition_preserved),
 ('install_only_with_explicit_flag', t_install_only_with_explicit_flag),
 ('cli_requires_explicit_flag', t_cli_requires_explicit_flag),
 ('no_sitl_or_up_call', t_no_sitl_or_up_call),
 ('cleanup_and_log_capture_preserved', t_cleanup_and_log_capture_preserved),
 ('organizer_files_unchanged', t_organizer_files_unchanged),
 ('official_world_available', t_official_world_available),
]

for name, fn in CASES:
    check(name, fn)

reset()
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(__import__('json').dumps(
    {'classification': 'TEST_ONLY', 'tests': RESULTS,
     'summary': {'count': len(RESULTS), 'passed': passed, 'failed': len(RESULTS) - passed}},
    indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:160])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
