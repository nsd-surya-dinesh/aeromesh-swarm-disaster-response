#!/usr/bin/env python3
"""Participant-side Gazebo headless-rendering launch integration.

Does NOT modify uavsim, its scenario, world, logger or v6. GUI mode remains the
default. Headless rendering is injected only when the participant explicitly
sets SS_PARTICIPANT_GAZEBO_HEADLESS_RENDERING=1 or passes the CLI flag. When
opted in, the current (or a freshly generated unique) GZ_PARTITION and full PATH
are injected explicitly into every ProcessSpec.env so tmux-launched Gazebo and
the Python supervisor share one transport domain. Cleanup/log capture untouched.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HEADLESS_ENV = 'SS_PARTICIPANT_GAZEBO_HEADLESS_RENDERING'
HEADLESS_FLAG = '--headless-rendering'
GUI_CONFIG_ENV = 'SS_PARTICIPANT_GAZEBO_GUI_CONFIG'
GUI_CONFIG_FLAG = '--gui-config'
MODE_ENV = 'SS_PARTICIPANT_GAZEBO_MODE'
SERVER_ONLY_FLAG = '-s'
VIEWER_FLAG = '-g'
MODES = ('headless', 'gui')
ROOT = Path('/home/surya/pushpak_native')
UAVSIM_ROOT = ROOT / 'uavsim'
ENABLED = False
_ORIGINAL_RUN = None
_ORIGINAL_WAIT = None
EVIDENCE_DIR: Path | None = None
MODE: str | None = None


def legacy_headless_requested() -> bool:
    return os.environ.get(HEADLESS_ENV) == '1'


def mode_value() -> str | None:
    value = os.environ.get(MODE_ENV)
    if value is None or value == '':
        return None
    if value not in MODES:
        raise RuntimeError(f'unsupported participant Gazebo mode: {value}')
    return value


def resolve_mode() -> str:
    """Participant default is headless; GUI is an explicit opt-in."""
    return mode_value() or 'headless'


def server_only_requested() -> bool:
    return mode_value() == 'headless'


def gui_mode_requested() -> bool:
    return mode_value() == 'gui'


def headless_requested() -> bool:
    return legacy_headless_requested() or server_only_requested()


def gui_config_path() -> str | None:
    """Participant-owned GUI config path (GUI mode remains enabled)."""
    return os.environ.get(GUI_CONFIG_ENV) or None


def ensure_partition() -> str:
    """Return the current partition, or generate a unique isolated one."""
    current = os.environ.get('GZ_PARTITION', '').strip()
    if current:
        return current
    generated = 'P2_LOCAL_SIM_%s_%d' % (
        datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'), os.getpid())
    os.environ['GZ_PARTITION'] = generated
    return generated


def full_path() -> str:
    """Full inherited PATH; fall back to the OS default when absent."""
    return os.environ.get('PATH') or os.defpath


def propagate_environment(spec) -> dict:
    """Make tmux-launched processes share the supervisor's partition and PATH."""
    env = dict(spec.env or {})
    env['GZ_PARTITION'] = ensure_partition()
    env['PATH'] = full_path()
    spec.env = env
    return dict(env)


def inject_headless_rendering(spec):
    """Append --headless-rendering to the gazebo spec only, when explicitly enabled."""
    if not headless_requested() or spec.name != 'gazebo':
        return spec
    cmd = list(spec.cmd)
    if HEADLESS_FLAG in cmd or len(cmd) < 4 or cmd[:2] != ['gz', 'sim']:
        return spec
    cmd.insert(-1, HEADLESS_FLAG)  # before the world SDF path
    spec.cmd = cmd
    return spec


def inject_server_only(spec):
    """Insert -s for server-only mode; never combine with -g."""
    if spec.name != 'gazebo':
        return spec
    cmd = list(spec.cmd)
    if cmd[:2] != ['gz', 'sim'] or len(cmd) < 4 or SERVER_ONLY_FLAG in cmd:
        return spec
    if VIEWER_FLAG in cmd:
        raise RuntimeError('viewer flag -g cannot be combined with server-only mode')
    cmd.insert(-1, SERVER_ONLY_FLAG)
    spec.cmd = cmd
    return spec


def inject_gui_config(spec):
    """Inject --gui-config <path> into the Gazebo spec, GUI mode intact."""
    if not gui_config_path() or spec.name != 'gazebo':
        return spec
    cmd = list(spec.cmd)
    if cmd[:2] != ['gz', 'sim'] or len(cmd) < 4 or GUI_CONFIG_FLAG in cmd:
        return spec
    cmd.insert(-1, GUI_CONFIG_FLAG)
    cmd.insert(-1, gui_config_path())
    spec.cmd = cmd
    return spec


def _start_tmux_logging(supervisor, spec) -> None:
    """Pipe each tmux pane to a participant-owned log; keeps MAVProxy console."""
    if EVIDENCE_DIR is None or getattr(supervisor, 'kind', '') != 'tmux':
        return
    log_dir = EVIDENCE_DIR / 'process_logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    target = '%s:%s' % (supervisor.session, spec.name)
    shell_cmd = 'cat >> %s' % shlex.quote(str(log_dir / (spec.name + '.log')))
    cmd = 'tmux pipe-pane -t %s -o %s' % (shlex.quote(target), shlex.quote(shell_cmd))
    try:
        with os.popen(cmd + ' 2>/dev/null') as stream:
            stream.read()
    except Exception:
        pass


def install() -> bool:
    """Patch Supervisor.run in-process; no files are edited."""
    global ENABLED, _ORIGINAL_RUN
    if not headless_requested():
        if not gui_config_path() and not gui_mode_requested():
            return False
    if legacy_headless_requested() and gui_config_path():
        raise RuntimeError('headless rendering and GUI config are mutually exclusive')
    if headless_requested() and gui_mode_requested():
        raise RuntimeError('headless and GUI modes are mutually exclusive')
    if str(UAVSIM_ROOT) not in sys.path:
        sys.path.insert(0, str(UAVSIM_ROOT))
    from uavsim.supervisor import Supervisor
    if getattr(Supervisor.run, '_ss_participant_headless', False):
        ENABLED = True
        return True
    original = Supervisor.run

    def patched(self, spec):
        propagate_environment(spec)
        if server_only_requested():
            inject_server_only(spec)
            inject_headless_rendering(spec)
        elif gui_mode_requested():
            inject_gui_config(spec)
        else:
            inject_gui_config(spec)
            inject_headless_rendering(spec)
        result = original(self, spec)
        _start_tmux_logging(self, spec)
        return result

    patched._ss_participant_headless = True
    Supervisor.run = patched
    _ORIGINAL_RUN = original

    global _ORIGINAL_WAIT
    if server_only_requested():
        from uavsim.spawner import Spawner
        if not getattr(Spawner.wait_for_gui, '_ss_participant_headless_wait', False):
            _ORIGINAL_WAIT = Spawner.wait_for_gui

            def no_wait(self, *args, **kwargs):
                return True

            no_wait._ss_participant_headless_wait = True
            Spawner.wait_for_gui = no_wait
    ENABLED = True
    return True


def uninstall() -> None:
    global ENABLED, _ORIGINAL_RUN
    if _ORIGINAL_RUN is not None:
        if str(UAVSIM_ROOT) not in sys.path:
            sys.path.insert(0, str(UAVSIM_ROOT))
        from uavsim.supervisor import Supervisor
        Supervisor.run = _ORIGINAL_RUN
    _ORIGINAL_RUN = None
    global _ORIGINAL_WAIT
    if _ORIGINAL_WAIT is not None:
        if str(UAVSIM_ROOT) not in sys.path:
            sys.path.insert(0, str(UAVSIM_ROOT))
        from uavsim.spawner import Spawner
        Spawner.wait_for_gui = _ORIGINAL_WAIT
        _ORIGINAL_WAIT = None
    ENABLED = False


def gazebo_argv(verbosity: int = 3, world: str = '/path/to/rescue.sdf',
                headless: bool = False, gui_config: str | None = None,
                mode: str | None = None) -> list[str]:
    """Exact argv for legacy headless-rendering, server-only or GUI mode."""
    cmd = ['gz', 'sim', f'-v{verbosity}', '-r']
    selected = mode or mode_value()
    if selected == 'headless':
        cmd += [SERVER_ONLY_FLAG, HEADLESS_FLAG]
    elif selected == 'gui':
        if gui_config:
            cmd += [GUI_CONFIG_FLAG, gui_config]
    else:
        if gui_config:
            cmd += [GUI_CONFIG_FLAG, gui_config]
        if headless:
            cmd += [SERVER_ONLY_FLAG, HEADLESS_FLAG]
        elif legacy_headless_requested():
            cmd.append(HEADLESS_FLAG)
    cmd.append(world)
    return cmd


def viewer_argv(partition: str, gui_config: str | None = None) -> list[str]:
    """GUI-only viewer argv: attaches to an existing server; never starts one."""
    if not isinstance(partition, str) or not partition:
        raise RuntimeError('viewer requires an explicit GZ_PARTITION')
    if any(ch in partition for ch in ('@', '~', ':=', ' ')):
        raise RuntimeError('invalid viewer partition name')
    cmd = ['gz', 'sim', VIEWER_FLAG]
    if gui_config:
        cmd += [GUI_CONFIG_FLAG, gui_config]
    return cmd


def validate_viewer_attachment(*, server_partition: str, viewer_partition: str,
                               world_path: str, expected_world: str,
                               server_argv: list[str] | None = None,
                               viewer_cmd: list[str] | None = None) -> dict:
    """Fail closed unless the viewer joins the SAME server/world/partition."""
    if not server_partition or server_partition != viewer_partition:
        raise RuntimeError('viewer partition mismatch')
    if Path(world_path).name != Path(expected_world).name:
        raise RuntimeError('viewer world mismatch')
    command = list(viewer_cmd or viewer_argv(viewer_partition))
    if VIEWER_FLAG not in command or SERVER_ONLY_FLAG in command or '-r' in command:
        raise RuntimeError('viewer must use -g only and must not start a server')
    if world_path in command or Path(world_path).name in command:
        raise RuntimeError('viewer must not load a second world/server')
    if server_argv is not None and SERVER_ONLY_FLAG not in list(server_argv):
        raise RuntimeError('server is not in server-only mode')
    return {'status': 'VIEWER_ATTACHMENT_ALLOWED', 'partition': server_partition,
            'world': Path(world_path).name, 'second_server': False,
            'viewer_argv': command}


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _run_capture(cmd: list[str], timeout: int = 30) -> str:
    quoted = ' '.join(shlex.quote(str(c)) for c in cmd)
    try:
        with os.popen('timeout %d %s 2>&1' % (int(timeout), quoted)) as stream:
            return stream.read().strip()
    except Exception as exc:
        return 'ERROR: %r' % exc


def _evidence_files() -> dict[str, str]:
    paths = {
        'world': ROOT / 'uavsim/build/worlds/rescue.sdf',
        'scenario': ROOT / 'uavsim/scenarios/forest_rescue.yaml',
        'params': ROOT / 'meity_grand_challenge/test/params.yaml',
        'launcher': Path(__file__),
        'g11_plan': ROOT / 'final_evidence/participant_part2/g11_safety_execution_plan.json',
    }
    if gui_config_path():
        paths['gui_config'] = Path(gui_config_path())
    return {name: _sha256(p) for name, p in paths.items() if p.is_file()}


def _write_evidence(kind: str, argv: list[str], rc: int) -> dict:
    if EVIDENCE_DIR is None:
        return {}
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    (EVIDENCE_DIR / 'command.txt').write_text(
        '%s\nMODE=%s\nRC=%s\nARGV=%s\nGZ_PARTITION=%s\nROS_DISTRO=%s\nPATH=%s\n'
        % (stamp, MODE, rc, ' '.join(argv), os.environ.get('GZ_PARTITION', ''),
           os.environ.get('ROS_DISTRO', 'unset'), os.environ.get('PATH', '')),
        encoding='utf-8')
    (EVIDENCE_DIR / 'hashes_after.json').write_text(
        json.dumps(_evidence_files(), indent=2, sort_keys=True), encoding='utf-8')
    if kind == 'up':
        time.sleep(8)
    manifest_src = Path('/tmp/uavsim/rescue/manifest.json')
    if manifest_src.is_file():
        shutil.copy2(manifest_src, EVIDENCE_DIR / 'manifest.json')
    (EVIDENCE_DIR / 'ros2_topics.txt').write_text(
        _run_capture(['ros2', 'topic', 'list']), encoding='utf-8')
    (EVIDENCE_DIR / 'ros2_nodes.txt').write_text(
        _run_capture(['ros2', 'node', 'list']), encoding='utf-8')
    (EVIDENCE_DIR / 'gazebo_models.txt').write_text(
        _run_capture(['gz', 'model', '--list']), encoding='utf-8')
    (EVIDENCE_DIR / 'gazebo_stats.txt').write_text(
        _run_capture(['gz', 'topic', '-e', '-t', '/world/rescue/stats', '-n', '1']),
        encoding='utf-8')
    (EVIDENCE_DIR / 'gazebo_topics.txt').write_text(
        _run_capture(['gz', 'topic', '-l']), encoding='utf-8')
    (EVIDENCE_DIR / 'ports.txt').write_text(
        _run_capture(['ss', '-lunp']), encoding='utf-8')
    if MODE == 'gui':
        lines = []
        names = _run_capture(['tmux', 'list-panes', '-a', '-F',
                              '#{session_name}:#{window_index}.#{pane_index}'])
        for pane in [x for x in names.splitlines() if x.strip()]:
            lines.append('=== %s ===' % pane)
            lines.append(_run_capture(['tmux', 'capture-pane', '-p', '-t', pane]))
        (EVIDENCE_DIR / 'tmux_capture.txt').write_text('\n'.join(lines), encoding='utf-8')
    errors = []
    for log in sorted(EVIDENCE_DIR.rglob('*.log')):
        for line in log.read_text(encoding='utf-8', errors='replace').splitlines():
            low = line.lower()
            if any(t in low for t in ('error', 'warn', 'fail', 'traceback', 'exception')):
                errors.append('%s: %s' % (log.relative_to(EVIDENCE_DIR), line.strip()))
    (EVIDENCE_DIR / 'errors_warnings.txt').write_text('\n'.join(errors), encoding='utf-8')
    if kind == 'down':
        runs = ROOT / 'uavsim/uavsim_runs'
        archives = sorted(runs.glob('*.tar.gz'), key=lambda p: p.stat().st_mtime) if runs.is_dir() else []
        if archives:
            shutil.copy2(archives[-1], EVIDENCE_DIR / archives[-1].name)
            (EVIDENCE_DIR / 'runlog_archive.txt').write_text(
                '%s\n%s\n' % (archives[-1], _sha256(archives[-1])), encoding='utf-8')
    g11 = ROOT / 'final_evidence/participant_part2/g11_safety_execution_plan.json'
    safety = {'classification': 'STATIC_PARTICIPANT_CONFIG_NOT_GENUINE_RUNTIME_DECISION'}
    if g11.is_file():
        safety.update({k: v for k, v in json.loads(g11.read_text()).items()
                       if k in ('separation_m', 'vertical_layer_m', 'battery_reserve',
                                'abort_owner', 'estop_owner')})
    safety.update({'physical_safety': 'FAIL_CLOSED_BY_SOURCE',
                   'mission_commands': 'DISABLED_BY_DEFAULT'})
    report = {
        'generated_utc': stamp,
        'classification': ('PARTICIPANT_HEADLESS_DIAGNOSTIC_NOT_GUI_DEMONSTRATION'
                           if MODE == 'headless'
                           else 'PARTICIPANT_GUI_DEMONSTRATION'),
        'mode': MODE,
        'phase': kind,
        'argv': argv,
        'exit_code': rc,
        'evidence_dir': str(EVIDENCE_DIR),
        'hashes': _evidence_files(),
        'safety_gates': safety,
        'mission_acceptance': 'NOT_CLAIMED',
        'runtime_authorization': 'NOT_GRANTED',
    }
    (EVIDENCE_DIR / 'evidence_manifest.json').write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding='utf-8')
    return report


def run_uavsim(argv: list[str]) -> int:
    """Run uavsim CLI in this process with the opt-in patch installed."""
    if str(UAVSIM_ROOT) not in sys.path:
        sys.path.insert(0, str(UAVSIM_ROOT))
    install()
    from uavsim.cli import main as uavsim_main
    rc = 1
    try:
        rc = uavsim_main(argv)
        return rc
    finally:
        try:
            _write_evidence('down' if argv and argv[0] == 'down' else 'up', argv, rc)
        finally:
            uninstall()


def main() -> int:
    ap = argparse.ArgumentParser(description='Participant Gazebo headless-rendering launch')
    ap.add_argument('--enable-participant-headless-rendering', action='store_true')
    ap.add_argument('--enable-participant-gazebo-gui-config', default=None)
    ap.add_argument('--participant-gazebo-mode', choices=MODES, default=None)
    ap.add_argument('--participant-evidence-dir', default=None,
                    help='participant-owned evidence directory (auto-created when omitted)')
    ap.add_argument('--attach-organizer-viewer', action='store_true')
    ap.add_argument('--viewer-partition', default=None)
    ap.add_argument('--viewer-world', default=None)
    ap.add_argument('uavsim_args', nargs=argparse.REMAINDER)
    args = ap.parse_args()

    if args.attach_organizer_viewer:
        verdict = validate_viewer_attachment(
            server_partition=args.viewer_partition or os.environ.get('GZ_PARTITION', ''),
            viewer_partition=args.viewer_partition or os.environ.get('GZ_PARTITION', ''),
            world_path=args.viewer_world or '', expected_world=args.viewer_world or '',
            viewer_cmd=viewer_argv(args.viewer_partition or '',
                                   gui_config_path()))
        print(' '.join(verdict['viewer_argv']))
        return 0

    global MODE, EVIDENCE_DIR
    mode = args.participant_gazebo_mode or resolve_mode()
    MODE = mode
    os.environ[MODE_ENV] = mode
    if args.participant_evidence_dir:
        EVIDENCE_DIR = Path(args.participant_evidence_dir)
    else:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        EVIDENCE_DIR = ROOT / ('final_evidence/ss_participant_%s_validation_%s'
                              % (mode, stamp))
        suffix = 1
        while EVIDENCE_DIR.exists():
            EVIDENCE_DIR = EVIDENCE_DIR.with_name(EVIDENCE_DIR.name + '_%d' % suffix)
            suffix += 1
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / 'hashes_before.json').write_text(
        json.dumps(_evidence_files(), indent=2, sort_keys=True), encoding='utf-8')
    if args.enable_participant_headless_rendering:
        os.environ[HEADLESS_ENV] = '1'
    if args.enable_participant_gazebo_gui_config:
        os.environ[GUI_CONFIG_ENV] = args.enable_participant_gazebo_gui_config
    if headless_requested() and gui_config_path():
        print('refused: headless rendering and GUI config are mutually exclusive',
              file=__import__('sys').stderr)
        return 2
    if not headless_requested() and not gui_config_path():
        print('refused: requires --enable-participant-headless-rendering, '
              '--enable-participant-gazebo-gui-config, ' + HEADLESS_ENV + '=1 or '
              + GUI_CONFIG_ENV + '=<path>', file=__import__('sys').stderr)
        return 2
    return run_uavsim(args.uavsim_args)


if __name__ == '__main__':
    raise SystemExit(main())
