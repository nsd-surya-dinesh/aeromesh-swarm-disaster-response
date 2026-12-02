#!/usr/bin/env python3
"""TEST ONLY structured bounded Gazebo verification harness tests."""
from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

BASE = Path('/home/surya/pushpak_native') / 'ss_diagnostics/ss_meity_mission'
ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_bounded_verify')
ROOT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(BASE))
import r1_bounded_gazebo_verification as verify

RESULTS = []
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_bounded_gazebo_verification_results.json')
SERVICE = verify.SERVICE


class Completed:
    def __init__(self, stdout=''):
        self.stdout = stdout
        self.stderr = ''
        self.returncode = 0


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def fake_proc(root, pid, env, cmdline):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / 'environ').write_bytes((''.join(f'{k}={v}\0' for k, v in env.items())).encode())
    (d / 'cmdline').write_bytes(('\0'.join(cmdline) + '\0').encode())


def t_find_pids():
    root = ROOT / 'proc_find'
    fake_proc(root, 101, {'GZ_PARTITION': 'P2'}, ['gz', 'sim', 'server'])
    fake_proc(root, 102, {'GZ_PARTITION': 'P2'}, ['gz', 'sim', 'gui'])
    fake_proc(root, 103, {}, ['python3', 'other'])
    pids = verify.find_gazebo_pids(str(root))
    assert [p['pid'] for p in pids] == [101, 102]
    assert [p['role'] for p in pids] == ['server', 'gui']
    return {'pids': pids}


def t_verify_process_exact():
    root = ROOT / 'proc_exact'
    fake_proc(root, 201, {'GZ_PARTITION': 'P2_EXACT', 'PATH': '/bin:/usr/bin'},
              ['gz', 'sim', 'server', '--headless-rendering'])
    result = verify.verify_process(201, 'P2_EXACT', '/bin:/usr/bin', str(root))
    assert result['partition_ok'] and result['path_ok'] and result['headless_ok']
    return {'result': result}


def t_verify_process_mismatch():
    root = ROOT / 'proc_mismatch'
    fake_proc(root, 202, {'GZ_PARTITION': 'WRONG', 'PATH': '/wrong'}, ['gz', 'sim', 'server'])
    result = verify.verify_process(202, 'P2_EXACT', '/bin', str(root))
    assert not result['partition_ok'] and not result['path_ok'] and not result['headless_ok']
    return {'result': result}


def t_exact_line_match():
    assert verify.exact_line_present('noise\n' + SERVICE + '\nmore') is True
    assert verify.exact_line_present('/prefix' + SERVICE) is False
    assert verify.exact_line_present(SERVICE + '/suffix') is False
    assert verify.exact_line_present('') is False
    return {'exact_only': True}


def t_command_shape_and_timeout():
    seen = {}

    def runner(cmd, **kwargs):
        seen['cmd'] = cmd
        seen['env'] = kwargs.get('env', {})
        return Completed(SERVICE + '\n')

    out = verify.service_query('P2_SHAPE', timeout='6s', runner=runner)
    assert seen['cmd'] == ['timeout', '6s', 'gz', 'service', '-l']
    assert seen['env']['GZ_PARTITION'] == 'P2_SHAPE'
    assert verify.exact_line_present(out)
    return {'cmd': seen['cmd'], 'partition': seen['env']['GZ_PARTITION']}


def t_default_partition_env_removed():
    seen = {}

    def runner(cmd, **kwargs):
        seen['env'] = kwargs.get('env', {})
        return Completed('')

    verify.service_query(None, runner=runner)
    assert 'GZ_PARTITION' not in seen['env']
    return {'default_has_partition': False}


def t_retries_success():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(kwargs['env'].get('GZ_PARTITION'))
        if len(calls) < 3:
            return Completed('/other/service\n')
        return Completed(SERVICE + '\n')

    result = verify.service_query_with_retries('P2_RETRY', retries=3, gap=0, runner=runner)
    assert result['found'] and result['attempts'] == 3
    assert calls.count('P2_RETRY') == 3
    return {'attempts': result['attempts'], 'found': True}


def t_retries_exhausted():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(1)
        return Completed('')

    result = verify.service_query_with_retries('P2_NONE', retries=3, gap=0, runner=runner)
    assert not result['found'] and result['attempts'] == 3 and len(calls) == 3
    return {'attempts': result['attempts'], 'found': False}


def t_timeout_retry():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, 6)
        return Completed(SERVICE + '\n')

    result = verify.service_query_with_retries('P2_TIMEOUT', retries=3, gap=0, runner=runner)
    assert result['found'] and result['attempts'] == 2
    return {'attempts': result['attempts'], 'found': True}


def t_partition_isolation_pass():
    def runner(cmd, **kwargs):
        return Completed(SERVICE + '\n') if kwargs['env'].get('GZ_PARTITION') else Completed('')

    result = verify.verify_partition_isolation('P2_ISO', retries=3, gap=0, runner=runner)
    assert result['requested']['found'] and not result['default']['found']
    assert result['isolation_ok']
    return {'isolation_ok': True}


def t_partition_isolation_fail():
    def runner(cmd, **kwargs):
        return Completed(SERVICE + '\n')

    result = verify.verify_partition_isolation('P2_BAD', retries=3, gap=0, runner=runner)
    assert result['default']['found'] and not result['isolation_ok']
    return {'isolation_ok': False}


def t_no_pane_parsing():
    src = (BASE / 'r1_bounded_gazebo_verification.py').read_text()
    assert 'capture-pane' not in src
    assert "'grep'" not in src and 'grep -' not in src
    assert '/proc' in src and "'gz', 'service', '-l'" in src
    return {'pane_parsing': False, 'grep': False}


def t_log_immediate():
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        verify.log('probe-marker')
    assert 'probe-marker' in buf.getvalue()
    src = (BASE / 'r1_bounded_gazebo_verification.py').read_text()
    assert 'flush=True' in src
    return {'logged': True, 'unbuffered': True}


def t_bounded_phase_timeout():
    try:
        with verify.bounded_phase('test_timeout', 0.2):
            time.sleep(1.0)
    except verify.PhaseTimeout as exc:
        assert 'test_timeout' in str(exc)
        return {'raised': True}
    raise AssertionError('bounded_phase did not raise')


def t_bounded_phase_completes():
    with verify.bounded_phase('test_complete', 2.0):
        pass
    return {'raised': False}


def t_terminate_group_escalation():
    signals = []
    saved_killpg, saved_kill = verify.os.killpg, verify.os.kill
    try:
        verify.os.killpg = lambda pid, sig: signals.append(sig)
        verify.os.kill = lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError())
        verify.terminate_group(999999, 'fake group')
    finally:
        verify.os.killpg, verify.os.kill = saved_killpg, saved_kill
    assert signals[0] == signal.SIGINT
    return {'first_signal': 'SIGINT', 'signals': len(signals)}


def t_headless_on_launcher():
    pids = [
        {'pid': 1, 'cmdline': 'gz sim server', 'role': 'server'},
        {'pid': 2, 'cmdline': 'gz sim -v3 -r --headless-rendering /world.sdf', 'role': 'launcher'},
    ]
    assert verify.headless_confirmed(pids) is True
    assert verify.headless_confirmed([pids[0]]) is False
    return {'server_only': False, 'launcher_present': True}


CASES = [
 ('headless_on_launcher', t_headless_on_launcher),
 ('log_immediate', t_log_immediate),
 ('bounded_phase_timeout', t_bounded_phase_timeout),
 ('bounded_phase_completes', t_bounded_phase_completes),
 ('terminate_group_escalation', t_terminate_group_escalation),
 ('find_pids', t_find_pids),
 ('verify_process_exact', t_verify_process_exact),
 ('verify_process_mismatch', t_verify_process_mismatch),
 ('exact_line_match', t_exact_line_match),
 ('command_shape_and_timeout', t_command_shape_and_timeout),
 ('default_partition_env_removed', t_default_partition_env_removed),
 ('retries_success', t_retries_success),
 ('retries_exhausted', t_retries_exhausted),
 ('timeout_retry', t_timeout_retry),
 ('partition_isolation_pass', t_partition_isolation_pass),
 ('partition_isolation_fail', t_partition_isolation_fail),
 ('no_pane_parsing', t_no_pane_parsing),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(__import__('json').dumps(
    {'classification': 'TEST_ONLY', 'tests': RESULTS,
     'summary': {'count': len(RESULTS), 'passed': passed, 'failed': len(RESULTS) - passed}},
    indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:150])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
