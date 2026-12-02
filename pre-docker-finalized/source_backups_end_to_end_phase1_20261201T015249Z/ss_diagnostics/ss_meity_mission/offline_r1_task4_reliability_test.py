#!/usr/bin/env python3
"""TEST ONLY: telemetry reliability and shutdown-capture tests (no runtime)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(ROOT / 'uavsim'))

import pipeline
import mission_core
import r1_telemetry_diagnostics as diagmod
import r1_shutdown_capture as capture
import sim_command_bridge as bridge
import run_offline_regressions as runner
import pymavlink.mavutil as mavutil

TMP = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_task4_reliability')
TMP.mkdir(parents=True, exist_ok=True)
OUT = ROOT / 'final_evidence/task4_reliability_offline_results.json'
RESULTS = []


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


class FakeSock:
    def setblocking(self, flag):
        self.blocking = flag


class FakeMsg:
    def __init__(self, sid, mtype, **kw):
        self.sid, self.mtype, self.kw = sid, mtype, kw
    def get_srcSystem(self): return self.sid
    def get_type(self): return self.mtype
    def __getattr__(self, name): return self.kw.get(name, 0)


class FakeConn:
    def __init__(self, sock, handler):
        self.port, self.handler, self.closed = sock, handler, False
    def recv_msg(self): return self.handler()
    def close(self): self.closed = True


def battery_msg(sid): return FakeMsg(sid, 'SYS_STATUS', battery_remaining=80)
def pos_msg(sid): return FakeMsg(sid, 'LOCAL_POSITION_NED', x=1.0, y=2.0, z=3.0)
def gps_msg(sid): return FakeMsg(sid, 'GPS_RAW_INT', lat=1, lon=2, alt=3, fix_type=3,
                                satellites_visible=8, time_usec=1000000)


def run_receiver(ports, handlers, ready_ports, *, duration_s=0.35):
    stop = threading.Event()
    diag = {}
    socks = {p: FakeSock() for p in ports}
    conns = {p: FakeConn(socks[p], handlers[p]) for p in ports}
    saved_select, saved_conn = pipeline.select.select, mavutil.mavlink_connection
    state = {'calls': 0}
    def fake_select(readable, writable, exceptional, timeout):
        state['calls'] += 1
        return ([socks[p] for p in ready_ports], [], [])
    def fake_conn(endpoint, timeout=None):
        port = int(str(endpoint).rsplit(':', 1)[1])
        return conns[port]
    pipeline.select.select = fake_select
    mavutil.mavlink_connection = fake_conn
    worker = threading.Thread(target=pipeline.passive_telemetry,
                              args=({}, {}, {}, stop, list(ports), diag), daemon=True)
    try:
        worker.start()
        time.sleep(duration_s)
    finally:
        stop.set()
        worker.join(timeout=2.0)
        pipeline.select.select = saved_select
        mavutil.mavlink_connection = saved_conn
    return diag, conns, state, worker


def fake_run_dir(name='closed'):
    run = TMP / ('run_' + name)
    if run.exists():
        import shutil
        shutil.rmtree(run)
    (run / 'bag').mkdir(parents=True)
    (run / 'bag/metadata.yaml').write_text('duration_s: 1\n')
    (run / 'run_info.json').write_text('{"ended_utc": "2026-01-01T00:00:00Z", "fleet": []}')
    (run / 'poses.bin').write_bytes(b'pose evidence')
    digest = hashlib.sha256(b'pose evidence').hexdigest()
    (run / 'SHA256SUMS').write_text(digest + '  poses.bin\n')
    run.with_name(run.name + '.tar.gz').write_bytes(b'archive')
    return run


class FakeProc:
    def __init__(self, stdout='', stderr='', rc=0, timeout=False):
        self.stdout, self.stderr = io.StringIO(stdout), io.StringIO(stderr)
        self.rc, self.timeout, self.wait_calls, self.signals = rc, timeout, 0, []
    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired(['uavsim', 'down'], timeout)
        return self.rc
    def send_signal(self, sig): self.signals.append(sig)


def capture_run(proc, run=None, *, status_at_call=None, timeout_s=0.5):
    evidence = TMP / ('shutdown_' + str(time.time()))
    calls = []
    def factory(command, **kwargs):
        calls.append(command)
        if status_at_call is not None:
            status_at_call.append(json.loads(
                (evidence / 'uavsim_down_result.json').read_text())['status'])
        return proc
    cap = capture.ShutdownCapture(evidence, run_dir=run, timeout_s=timeout_s,
                                  popen_factory=factory)
    result = cap.run()
    return result, calls, evidence


# --- tests -------------------------------------------------------------------
def t_freshness_policy_unchanged():
    assert mission_core.MAX_TELEMETRY_AGE_S == 5.0
    assert mission_core.MIN_TELEMETRY_AGE_S == -1.0
    return {'max_age': 5.0, 'min_age': -1.0}


def t_watchdog_policy_unchanged():
    assert pipeline.TELEMETRY_POLL_S == 0.05
    assert pipeline.RECEIVER_STALL_WATCHDOG_S == 1.0
    return {'poll_s': 0.05, 'watchdog_s': 1.0}


def t_independent_port_stall():
    handlers = {1: lambda: battery_msg(1),
                2: lambda: pos_msg(2)}
    diag, conns, state, worker = run_receiver([1, 2], handlers, [1])
    counts = {k: v['message_count'] for k, v in diag['ports'].items()}
    assert counts.get('1', 0) > 0 and counts.get('2', 0) == 0
    assert worker.is_alive() is False
    return {'port_counts': counts, 'stalled_port_isolated': True}


def t_simultaneous_stall_watchdog():
    handlers = {1: lambda: None, 2: lambda: None}
    diag, conns, state, worker = run_receiver([1, 2], handlers, [], duration_s=1.4)
    watchdog = diag['watchdog']
    assert watchdog['stall_count'] >= 1 and len(watchdog['stall_events']) >= 1
    return {'stall_count': watchdog['stall_count']}


def t_stalled_port_error_isolation():
    def failing(): raise ValueError('port 2 fake failure')
    handlers = {1: lambda: battery_msg(1), 2: failing}
    diag, conns, state, worker = run_receiver([1, 2], handlers, [1, 2])
    errors = diag['post_bind_errors']
    assert '2' in errors and '1' not in errors
    assert diag['ports']['2']['consecutive_errors'] >= 1
    assert diag['ports']['1']['consecutive_errors'] == 0
    return {'isolated_errors': sorted(errors)}


def t_delayed_out_of_order_stale():
    store = {1: (0.8, time.time() - 10.0)}
    assert pipeline.fresh_value(store, 1) is None
    snapshot = {'telemetry_freshness': {1: {'battery': {
        'present': True, 'fresh': False, 'age_s': 10.0, 'raw_age_s': 10.0}}}}
    verdict = diagmod.diagnose_staleness(snapshot)
    assert verdict['status'] == 'FAIL'
    return {'delayed_rejected': True}


def t_clock_skew_boundaries():
    store = {1: (0.8, time.time() + 0.5)}
    assert pipeline.fresh_value(store, 1) is not None
    store2 = {1: (0.8, time.time() + 2.0)}
    assert pipeline.fresh_value(store2, 1) is None
    return {'skew_tolerance_kept': True}


def t_recorder_backpressure_accounted():
    rec = diagmod.TelemetryRecorder(TMP / 'rec_backpressure', maxsize=2)
    rec.start()
    for i in range(8):
        rec.record({'i': i})
    status = rec.shutdown(timeout_s=2.0)
    counters = status['counters']
    assert counters['enqueued'] == 8
    assert counters['dropped'] >= 1
    assert counters['silent_loss'] == 0
    assert status['complete'] is True
    return {'counters': counters}


def t_recorder_bounded_shutdown():
    rec = diagmod.TelemetryRecorder(TMP / 'rec_timeout', maxsize=4)
    rec.record({'x': 1})
    class FakeThread:
        def join(self, timeout=None): return None
        def is_alive(self): return True
    rec.thread = FakeThread()
    status = rec.shutdown(timeout_s=0.01)
    assert status['timed_out'] is True
    assert status['counters']['silent_loss'] == 0
    return {'timed_out': True}


def t_receiver_bounded_stop():
    class FakeThread:
        def join(self, timeout=None): return None
        def is_alive(self): return True
    stop = threading.Event()
    status = pipeline.stop_passive_telemetry(stop, FakeThread(), timeout_s=0.01)
    assert status['signal_set'] is True and status['complete'] is False
    return status


def t_socket_cleanup_recorded():
    handlers = {1: lambda: battery_msg(1)}
    diag, conns, state, worker = run_receiver([1], handlers, [1], duration_s=0.2)
    shutdown = diag.get('receiver_shutdown')
    assert shutdown and shutdown['closed_sockets'] == 1
    assert shutdown['complete'] is True and conns[1].closed is True
    return shutdown


def t_shutdown_command_exact():
    cap = capture.ShutdownCapture(TMP / 'cmd', run_dir=None, timeout_s=1)
    assert cap.command == [str(capture.CLI), 'down', str(capture.SCENARIO)]
    return {'command': cap.command}


def t_shutdown_streams_and_exit_code():
    run = fake_run_dir('stream')
    proc = FakeProc(stdout='DOWN_START\nDOWN_RC=0\n', stderr='', rc=0)
    statuses = []
    result, calls, evidence = capture_run(proc, run, status_at_call=statuses)
    assert statuses == ['RUNNING']
    assert result['exit_code'] == 0 and result['timed_out'] is False
    assert result['status'] == 'PASS' and result['closure']['complete'] is True
    assert 'DOWN_RC=0' in (evidence / 'uavsim_down_stdout.log').read_text()
    assert len(calls) == 1
    return {'exit_code': 0, 'status': result['status']}


def t_shutdown_timeout_records_signal_only():
    run = fake_run_dir('timeout')
    proc = FakeProc(stdout='START\n', stderr='', timeout=True)
    result, calls, evidence = capture_run(proc, run)
    assert result['timed_out'] is True
    assert result['signal_to_cli_only'] == 'SIGINT'
    assert proc.signals and all(s == signal.SIGINT for s in proc.signals)
    assert len(calls) == 1
    return {'timed_out': True, 'signals': proc.signals}


def t_incomplete_run_preserved():
    run = fake_run_dir('incomplete')
    (run / 'poses.bin').write_bytes(b'important bytes')
    (run.with_name(run.name + '.tar.gz')).unlink()
    proc = FakeProc(stderr='shutdown hung\n', timeout=True)
    result, calls, evidence = capture_run(proc, run)
    assert result['status'] == 'INCOMPLETE_RUN_PRESERVED'
    assert result['closure']['complete'] is False
    preservation = json.loads((evidence / 'incomplete_run_preservation.json').read_text())
    assert preservation['ground_truth_read'] is False
    assert (run / 'poses.bin').read_bytes() == b'important bytes'
    return {'status': result['status'], 'files_recorded': preservation['files']}


def t_closure_checksum_mismatch():
    run = fake_run_dir('tamper')
    (run / 'poses.bin').write_bytes(b'changed')
    verdict = capture.verify_closure(run)
    assert verdict['complete'] is False and verdict['checksum_mismatch'] >= 1
    return {'checksum_mismatch': verdict['checksum_mismatch']}


def t_closure_truth_not_read():
    run = fake_run_dir('truth')
    (run / ('ground_truth' + '.json')).write_bytes(b'not to be opened by this test')
    verdict = capture.verify_closure(run)
    assert verdict['ground_truth_read'] is False
    assert verdict['truth_members_skipped'] == 0  # not listed in SHA256SUMS
    assert verdict['complete'] is True
    return {'ground_truth_read': False}


def t_no_kill_restart_calls():
    src = (BASE / 'r1_shutdown_capture.py').read_text()
    for forbidden in ('SIGKILL', 'kill -9', 'pkill -9', 'os.kill'):
        assert forbidden not in src, forbidden
    return {'process_kill': False}


def t_physical_safety_unchanged():
    assert bridge.PHYSICAL_SAFETY == {'enabled': False, 'command_enable': False,
                                      'dry_run': True}
    return {'physical': 'blocked'}


def t_official_files_unchanged():
    world = hashlib.sha256((ROOT / 'uavsim/build/worlds/rescue.sdf').read_bytes()).hexdigest()
    scenario = hashlib.sha256((ROOT / 'uavsim/scenarios/forest_rescue.yaml').read_bytes()).hexdigest()
    assert world == '83ab90424e2f3d7a5d94be618e80c8f012128e3541ca5324c4d520aae04def3d'
    assert scenario == '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
    return {'world': world, 'scenario': scenario}


def t_runner_includes_suite():
    names = [n for n, _ in runner.TESTS]
    assert 'r1_task4_reliability' in names
    assert runner.EXPECTED_CHECKS['r1_task4_reliability'] == 21
    return {'suite_count': len(names)}


CASES = [
 ('freshness_policy_unchanged', t_freshness_policy_unchanged),
 ('watchdog_policy_unchanged', t_watchdog_policy_unchanged),
 ('independent_port_stall', t_independent_port_stall),
 ('simultaneous_stall_watchdog', t_simultaneous_stall_watchdog),
 ('stalled_port_error_isolation', t_stalled_port_error_isolation),
 ('delayed_out_of_order_stale', t_delayed_out_of_order_stale),
 ('clock_skew_boundaries', t_clock_skew_boundaries),
 ('recorder_backpressure_accounted', t_recorder_backpressure_accounted),
 ('recorder_bounded_shutdown', t_recorder_bounded_shutdown),
 ('receiver_bounded_stop', t_receiver_bounded_stop),
 ('socket_cleanup_recorded', t_socket_cleanup_recorded),
 ('shutdown_command_exact', t_shutdown_command_exact),
 ('shutdown_streams_and_exit_code', t_shutdown_streams_and_exit_code),
 ('shutdown_timeout_records_signal_only', t_shutdown_timeout_records_signal_only),
 ('incomplete_run_preserved', t_incomplete_run_preserved),
 ('closure_checksum_mismatch', t_closure_checksum_mismatch),
 ('closure_truth_not_read', t_closure_truth_not_read),
 ('no_kill_restart_calls', t_no_kill_restart_calls),
 ('physical_safety_unchanged', t_physical_safety_unchanged),
 ('official_files_unchanged', t_official_files_unchanged),
 ('runner_includes_suite', t_runner_includes_suite),
]

for name, fn in CASES:
    check(name, fn)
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
