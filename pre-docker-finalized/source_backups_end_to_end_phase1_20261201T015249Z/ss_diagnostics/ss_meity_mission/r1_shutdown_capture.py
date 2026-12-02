#!/usr/bin/env python3
"""SS-owned bounded official-shutdown capture and closure verification.

This module NEVER starts a simulation and does not modify uavsim. It invokes the
official CLI once, streams stdout/stderr to flushed evidence files, records exit
code / timeout status, and verifies closure artifacts without reading truth data.
On timeout it signals only the official CLI process (SIGINT); it never kills or
restarts SITL/Gazebo processes, and it never deletes an incomplete run.
"""
from __future__ import annotations

import hashlib
import json
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path('/home/surya/pushpak_native')
CLI = ROOT / 'uavsim/bin/uavsim'
SCENARIO = ROOT / 'uavsim/scenarios/forest_rescue.yaml'
TRUTH_NAME = 'ground_truth' + '.json'


class ShutdownError(RuntimeError):
    pass


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_closure(run_dir: Path, *, include_checksums: bool = True) -> dict:
    """Read-only closure check; truth bytes are never opened."""
    run = Path(run_dir)
    if not run.is_dir():
        raise ShutdownError('run directory unavailable')
    metadata = (run / 'bag/metadata.yaml').is_file()
    sums = (run / 'SHA256SUMS').is_file()
    archive = run.with_name(run.name + '.tar.gz').is_file()
    state_file = run / 'run_state.json'
    if state_file.is_file():
        state = json.loads(state_file.read_text(encoding='utf-8'))
        state_cleared = state.get('log_dir') is None
    else:
        state_cleared = True  # official down removes run_state on full stop
    verified = mismatch = missing = skipped = 0
    if include_checksums and sums:
        for line in (run / 'SHA256SUMS').read_text(errors='replace').splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            expected = parts[0]
            name = parts[-1].lstrip('./')
            if name.endswith(TRUTH_NAME):
                skipped += 1
                continue
            target = run / name
            if not target.is_file():
                missing += 1
                continue
            if _sha(target) != expected:
                mismatch += 1
            else:
                verified += 1
    return {'complete': bool(metadata and sums and archive and state_cleared
                             and mismatch == 0 and missing == 0),
            'metadata_yaml': metadata, 'sha256sums': sums, 'archive': archive,
            'run_state_cleared': state_cleared,
            'checksums_verified': verified, 'checksum_mismatch': mismatch,
            'checksum_missing': missing, 'truth_members_skipped': skipped,
            'ground_truth_read': False}


def preserve_incomplete(run_dir: Path, evidence_dir: Path, reason: str) -> dict:
    """Record exact paths/hashes of an unclosed run; delete nothing."""
    run = Path(run_dir)
    evidence = Path(evidence_dir)
    evidence.mkdir(parents=True, exist_ok=True)
    files = []
    for item in sorted(run.rglob('*')):
        if not item.is_file() or item.name.endswith(TRUTH_NAME):
            continue
        files.append({'path': str(item), 'sha256': _sha(item), 'size': item.stat().st_size})
    out = {'event': 'INCOMPLETE_RUN_PRESERVED', 'utc': _utc(),
           'run_dir': str(run), 'reason': reason,
           'ground_truth_read': False, 'files': files}
    target = evidence / 'incomplete_run_preservation.json'
    target.write_text(json.dumps(out, indent=2, sort_keys=True))
    return {'record': str(target), 'files_recorded': len(files)}


def _stream(pipe, path: Path) -> None:
    with path.open('a', encoding='utf-8', buffering=1) as handle:
        for line in iter(pipe.readline, ''):
            handle.write(line)
            handle.flush()


class ShutdownCapture:
    """One bounded official down invocation with streamed, timestamped logs."""

    def __init__(self, evidence_dir: Path, scenario: Path = SCENARIO, *,
                 run_dir: Path | None = None, timeout_s: float = 180.0,
                 cli: Path = CLI, cwd: Path = ROOT,
                 popen_factory=None, clock=None, sleeper=None):
        self.evidence = Path(evidence_dir)
        self.scenario = Path(scenario)
        self.run_dir = Path(run_dir) if run_dir else None
        self.timeout_s = float(timeout_s)
        self.cli = Path(cli)
        self.cwd = Path(cwd)
        self.popen_factory = popen_factory or subprocess.Popen
        self.clock = clock or time.monotonic
        self.sleeper = sleeper or time.sleep
        self.evidence.mkdir(parents=True, exist_ok=True)
        self.stdout_log = self.evidence / 'uavsim_down_stdout.log'
        self.stderr_log = self.evidence / 'uavsim_down_stderr.log'
        self.result_path = self.evidence / 'uavsim_down_result.json'

    @property
    def command(self) -> list[str]:
        return [str(self.cli), 'down', str(self.scenario)]

    def run(self) -> dict:
        started_wall = _utc()
        started_monotonic = self.clock()
        result = {'event': 'OFFICIAL_UAVSIM_DOWN', 'status': 'RUNNING',
                  'started_utc': started_wall, 'command': self.command,
                  'timeout_s': self.timeout_s, 'attempts': 1,
                  'exit_code': None, 'timed_out': False,
                  'signal_to_cli_only': None, 'stdout_log': str(self.stdout_log),
                  'stderr_log': str(self.stderr_log)}
        self.result_path.write_text(json.dumps(result, indent=2, sort_keys=True))
        proc = None
        threads = []
        try:
            proc = self.popen_factory(
                self.command, cwd=str(self.cwd), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1)
            threads = [threading.Thread(target=_stream, args=(proc.stdout, self.stdout_log),
                                        daemon=True),
                       threading.Thread(target=_stream, args=(proc.stderr, self.stderr_log),
                                        daemon=True)]
            for worker in threads:
                worker.start()
            try:
                result['exit_code'] = int(proc.wait(timeout=self.timeout_s))
            except subprocess.TimeoutExpired:
                result['timed_out'] = True
                result['status'] = 'TIMEOUT'
                try:
                    proc.send_signal(signal.SIGINT)
                    result['signal_to_cli_only'] = 'SIGINT'
                except Exception as exc:
                    result['signal_to_cli_only'] = 'SIGNAL_FAILED: ' + repr(exc)
                try:
                    proc.wait(timeout=5.0)
                except Exception:
                    result['status'] = 'TIMEOUT_CLI_STILL_RUNNING'
            for worker in threads:
                worker.join(timeout=2.0)
            result['elapsed_s'] = round(self.clock() - started_monotonic, 3)
            if self.run_dir is not None:
                result['closure'] = verify_closure(self.run_dir)
                if not result['closure']['complete']:
                    result['preservation'] = preserve_incomplete(
                        self.run_dir, self.evidence,
                        'official down timed out or closure artifacts incomplete')
                    result['status'] = 'INCOMPLETE_RUN_PRESERVED'
                elif not result['timed_out'] and result['exit_code'] == 0:
                    result['status'] = 'PASS'
            else:
                result['closure'] = {'complete': False, 'reason': 'run_dir not supplied'}
                result['status'] = 'CLOSURE_NOT_CHECKED'
        except Exception as exc:
            result['status'] = 'ERROR'
            result['error'] = repr(exc)
        finally:
            result['ended_utc'] = _utc()
            self.result_path.write_text(json.dumps(result, indent=2, sort_keys=True))
        return result
