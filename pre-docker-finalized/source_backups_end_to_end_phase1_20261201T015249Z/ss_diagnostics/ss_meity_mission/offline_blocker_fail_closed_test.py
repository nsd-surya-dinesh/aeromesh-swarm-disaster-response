#!/usr/bin/env python3
"""Fail-closed bridge/source checks retained inside the SS package."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import pipeline
import sim_command_bridge as bridge

results = []
GT = Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_detect2_20261125T113827Z/ground_truth.json')
before = GT.read_bytes()


def check(name, fn):
    try:
        fn()
        results.append((name, 'PASS', ''))
    except Exception as exc:
        results.append((name, 'FAIL', repr(exc)))


def t_gt_file_path():
    gt = pipeline.load_ground_truth(GT)
    assert gt['activation'] and gt['aruco_to_roi'] and GT.read_bytes() == before


def t_gt_dir_path():
    assert pipeline.load_ground_truth(GT.parent)['activation']


def t_relative_path():
    cwd = Path.cwd()
    os.chdir(str(GT.parent))
    try:
        assert pipeline.load_ground_truth(Path('ground_truth.json'))['activation']
    finally:
        os.chdir(str(cwd))


def t_no_simulate():
    args = SimpleNamespace(simulate=False, sysid=1, aruco=3, duration=1,
                           ground_truth=str(GT), evidence_dir='/tmp/ss_offline_never')
    try:
        bridge.run(args)
    except RuntimeError as exc:
        assert '--simulate' in str(exc)
        return
    raise AssertionError('no-simulate path did not fail closed')


def t_physical_flags():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}


def t_port_range():
    args = SimpleNamespace(simulate=True, sysid=5, aruco=3, duration=1,
                           ground_truth=str(GT), evidence_dir='/tmp/ss_offline_never')
    try:
        bridge.run(args)
    except RuntimeError as exc:
        assert 'invalid simulation SYSID/port' in str(exc)
        return
    raise AssertionError('invalid sysid did not fail closed')


def t_loopback_only_source():
    text = (BASE / 'sim_command_bridge.py').read_text()
    assert 'udpin:127.0.0.1:%d' in text and '0.0.0.0' not in text


for name, fn in [
    ('gt_file_path', t_gt_file_path), ('gt_dir_path', t_gt_dir_path),
    ('relative_path', t_relative_path), ('no_simulate_fail_closed', t_no_simulate),
    ('physical_flags_fail_closed', t_physical_flags),
    ('invalid_sysid_fail_closed', t_port_range),
    ('loopback_only_bind_source', t_loopback_only_source),
]:
    check(name, fn)
for name, status, err in results:
    print(status, name, err)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
