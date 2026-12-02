#!/usr/bin/env python3
"""Structured bounded Gazebo/tmux verification harness.

Uses /proc process evidence and exact-line service discovery. Never parses
wrapped tmux pane output. Does not run uavsim up, SITL, Docker or SS mission.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path('/home/surya/pushpak_native')
UAVSIM = ROOT / 'uavsim'
SS = ROOT / 'ss_diagnostics/ss_meity_mission'
SERVICE = '/world/rescue/scene/info'
HEADLESS_ENV = 'SS_PARTICIPANT_GAZEBO_HEADLESS_RENDERING'


class PhaseTimeout(Exception):
    pass


def log(message: str) -> None:
    """Immediate unbuffered progress line; survives an outer SIGTERM."""
    print('[%s] %s' % (time.strftime('%H:%M:%S'), message), file=sys.stdout, flush=True)


@contextlib.contextmanager
def bounded_phase(name: str, seconds: float):
    """Bound any phase with SIGALRM so no organizer call can hang forever."""
    log('phase %s start (limit %.1fs)' % (name, seconds))

    def handler(signum, frame):
        raise PhaseTimeout(name)

    previous = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        log('phase %s end' % name)


def terminate_group(pid: int, label: str) -> None:
    """SIGINT, then bounded SIGTERM, then SIGKILL; never wait indefinitely."""
    for sig, name, wait in ((signal.SIGINT, 'SIGINT', 1.0),
                            (signal.SIGTERM, 'SIGTERM', 1.0),
                            (signal.SIGKILL, 'SIGKILL', 1.0)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            log('%s already gone' % label)
            return
        log('%s sent %s' % (label, name))
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                log('%s stopped' % label)
                return
            time.sleep(0.1)


def run_service_command(cmd: list[str], timeout_s: int = 6, env: dict | None = None) -> str:
    """Run a service query with file output and process-group escalation."""
    with tempfile.NamedTemporaryFile(prefix='gz_service_', suffix='.log', delete=False) as handle:
        path = handle.name
    try:
        with open(path, 'wb') as output:
            proc = subprocess.Popen(cmd, stdout=output, stderr=subprocess.STDOUT,
                                    start_new_session=True, env=env)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            log('service query timed out; escalating process group %d' % proc.pid)
            terminate_group(proc.pid, 'service query')
        return Path(path).read_text(errors='replace')
    finally:
        Path(path).unlink(missing_ok=True)


def find_gazebo_pids(proc_root: str = '/proc') -> list[dict]:
    """Return {pid, cmdline, role} for live Gazebo processes."""
    found = []
    for entry in Path(proc_root).iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / 'cmdline').read_bytes().decode('utf-8', 'replace')
            cmd = cmd.replace('\0', ' ').strip()
        except Exception:
            continue
        if cmd.startswith('gz sim'):
            role = 'server' if cmd == 'gz sim server' else (
                'gui' if cmd == 'gz sim gui' else 'launcher')
            found.append({'pid': int(entry.name), 'cmdline': cmd, 'role': role})
    return sorted(found, key=lambda item: item['pid'])


def read_proc_environ(pid: int, proc_root: str = '/proc') -> dict:
    raw = (Path(proc_root) / str(pid) / 'environ').read_bytes().decode('utf-8', 'replace')
    return dict(line.split('=', 1) for line in raw.split('\0') if '=' in line)


def verify_process(pid: int, expected_partition: str, expected_path: str,
                   proc_root: str = '/proc') -> dict:
    env = read_proc_environ(pid, proc_root)
    cmdline = (Path(proc_root) / str(pid) / 'cmdline').read_bytes().decode(
        'utf-8', 'replace').replace('\0', ' ').strip()
    return {'pid': pid, 'cmdline': cmdline,
            'partition': env.get('GZ_PARTITION'), 'path': env.get('PATH'),
            'partition_ok': env.get('GZ_PARTITION') == expected_partition,
            'path_ok': env.get('PATH') == expected_path,
            'headless_ok': '--headless-rendering' in cmdline.split()}


def headless_confirmed(pids: list[dict]) -> bool:
    """The flag is on the Gazebo launcher, never on the child server PID."""
    return any('--headless-rendering' in p['cmdline'].split() for p in pids)


def exact_line_present(output: str, service: str = SERVICE) -> bool:
    """True only when the service appears as a whole line, never a substring."""
    return any(line.strip() == service for line in (output or '').splitlines())


def service_query(partition: str | None, *, timeout: str = '6s', runner=None) -> str:
    """Run `timeout 6s gz service -l` in one exact environment."""
    env = dict(os.environ)
    if partition:
        env['GZ_PARTITION'] = partition
    else:
        env.pop('GZ_PARTITION', None)
    run = runner or run_service_command
    completed = run(['timeout', timeout, 'gz', 'service', '-l'],
                    timeout_s=int(timeout.rstrip('s')), env=env)
    if isinstance(completed, str):
        return completed
    return completed.stdout or ''


def service_query_with_retries(partition: str | None, *, retries: int = 3,
                               timeout: str = '6s', gap: float = 1.0,
                               runner=None) -> dict:
    """Bounded retry loop; exact-line match, never grep or pane parsing."""
    output = ''
    for attempt in range(1, retries + 1):
        log('service query attempt %d/%d partition=%s' %
            (attempt, retries, partition or 'DEFAULT'))
        try:
            output = service_query(partition, timeout=timeout, runner=runner)
        except Exception as exc:
            log('service query error: %s' % exc)
            output = ''
        if exact_line_present(output):
            log('service query found exact line on attempt %d' % attempt)
            return {'found': True, 'attempts': attempt, 'output': output}
        if attempt < retries and gap > 0:
            time.sleep(gap)
    return {'found': False, 'attempts': retries, 'output': output}


def verify_partition_isolation(partition: str, *, retries: int = 3,
                               timeout: str = '6s', gap: float = 1.0,
                               runner=None) -> dict:
    requested = service_query_with_retries(partition, retries=retries,
                                           timeout=timeout, gap=gap, runner=runner)
    default = service_query_with_retries(None, retries=1, timeout=timeout,
                                         gap=0, runner=runner)
    return {'requested': requested, 'default': default,
            'isolation_ok': requested['found'] and not default['found']}


def run_bounded_verification(*, partition: str | None = None,
                             startup_wait: float = 12.0,
                             retries: int = 3, timeout: str = '6s',
                             gap: float = 2.0) -> dict:
    """Launch only Gazebo via the opt-in wrapper, verify, then clean up."""
    log('bounded verification begin')
    sys.path[:0] = [str(SS), str(UAVSIM)]
    os.environ[HEADLESS_ENV] = '1'
    full_path = str(Path.home() / '.local/bin') + os.pathsep + \
        os.environ.get('PATH', '') + os.pathsep + str(ROOT / 'ardupilot/Tools/autotest')
    os.environ['PATH'] = full_path
    partition = partition or ('P2_VERIFY_' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
    os.environ['GZ_PARTITION'] = partition
    log('partition=%s path=%s' % (partition, full_path))

    sup = None
    launch = None
    result = {'partition': partition, 'server_pid': None,
              'checks': {'server_pid_found': False}, 'all_pass': False}
    try:
        with bounded_phase('opt_in_install', 5.0):
            import r1_participant_gazebo_launch as launch
            log('installing opt-in wrapper')
            launch.install()
            from uavsim.supervisor import Supervisor
            sup = Supervisor(session='p2_bounded_verify',
                             log_dir=ROOT / 'final_evidence/p2_bounded_verify_logs',
                             kind='tmux')
        with bounded_phase('gazebo_startup', 15.0):
            log('starting tmux session')
            sup.start_session()
            log('starting Gazebo only')
            sup.start_gazebo(UAVSIM / 'build/worlds/rescue.sdf', headless=False,
                             verbosity=3,
                             env={'GZ_SIM_RESOURCE_PATH':
                                  ':'.join(str(UAVSIM / p) for p in
                                           ('models', 'worlds', 'build/worlds')),
                                  'GZ_SIM_SYSTEM_PLUGIN_PATH': str(UAVSIM / 'build')})
        with bounded_phase('startup_wait', startup_wait + 2.0):
            log('waiting %.1fs for startup' % startup_wait)
            time.sleep(startup_wait)
        with bounded_phase('pid_scan', 5.0):
            log('scanning /proc for Gazebo PIDs')
            pids = find_gazebo_pids()
        server = next((p for p in pids if p['role'] == 'server'), None)
        if server is None:
            log('no Gazebo server PID found')
            return result
        log('server pid=%d cmdline=%s' % (server['pid'], server['cmdline']))
        proc = verify_process(server['pid'], partition, full_path)
        service_deadline = retries * (int(timeout.rstrip('s')) + gap) + 12
        with bounded_phase('service_queries', service_deadline):
            services = verify_partition_isolation(partition, retries=retries,
                                                  timeout=timeout, gap=gap)
        with bounded_phase('liveness_check', 5.0):
            alive_after = any(p['pid'] == server['pid'] for p in find_gazebo_pids())
        checks = {
            'server_pid_found': True,
            'partition_matches': proc['partition_ok'],
            'path_propagated': proc['path_ok'],
            'headless_arg': headless_confirmed(pids),
            'service_within_retries': services['requested']['found'],
            'default_partition_absent': not services['default']['found'],
            'no_segfault': alive_after,
        }
        result = {'partition': partition, 'server_pid': server['pid'],
                  'process': proc, 'services': services, 'checks': checks,
                  'all_pass': all(checks.values())}
        log('checks=%s all_pass=%s' % (checks, result['all_pass']))
        return result
    except PhaseTimeout as exc:
        log('phase timeout: %s' % exc)
        result['phase_timeout'] = str(exc)
        return result
    finally:
        try:
            with bounded_phase('graceful_cleanup', 10.0):
                if sup is not None:
                    log('stopping supervisor (SIGINT path)')
                    try:
                        sup.stop([])
                    except Exception as exc:
                        log('supervisor stop error: %s' % exc)
                    log('killing remaining Gazebo group')
                    sup._kill_group('gz')
                for entry in find_gazebo_pids():
                    log('escalating remaining pid %d' % entry['pid'])
                    try:
                        terminate_group(entry['pid'], 'gz pid %d' % entry['pid'])
                    except Exception as exc:
                        log('escalation error: %s' % exc)
        except PhaseTimeout as exc:
            log('cleanup phase timeout: %s' % exc)
        if launch is not None:
            log('uninstalling opt-in wrapper')
            launch.uninstall()
        log('bounded verification end')


def main() -> int:
    ap = argparse.ArgumentParser(description='Bounded Gazebo/tmux verification')
    ap.add_argument('--partition', default=None)
    ap.add_argument('--startup-wait', type=float, default=12.0)
    ap.add_argument('--retries', type=int, default=3)
    ap.add_argument('--timeout', default='6s')
    ap.add_argument('--gap', type=float, default=2.0,
                    help='seconds between service discovery retries')
    args = ap.parse_args()
    result = run_bounded_verification(partition=args.partition,
                                      startup_wait=args.startup_wait,
                                      retries=args.retries, timeout=args.timeout,
                                      gap=args.gap)
    print(__import__('json').dumps(result, indent=2, sort_keys=True))
    return 0 if result['all_pass'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
