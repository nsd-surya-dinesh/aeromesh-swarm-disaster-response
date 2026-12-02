#!/usr/bin/env python3
"""SS-owned nonblocking telemetry diagnostics recorder (TEST ONLY).

Persists receiver diagnostics without ever blocking MAVLink reception. All
records are produced from already-available snapshot dictionaries; no ground
truth, Gazebo truth or command is used here.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from mission_core import MAX_TELEMETRY_AGE_S, MIN_TELEMETRY_AGE_S

REQUIRED_TYPES = ('SYS_STATUS', 'LOCAL_POSITION_NED', 'GPS_RAW_INT')
TYPE_STORE = {'SYS_STATUS': 'battery',
              'LOCAL_POSITION_NED': 'positions',
              'GPS_RAW_INT': 'gps'}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def heartbeat_state(msg) -> dict:
    """Extract armed/GUIDED state from a MAVLink HEARTBEAT without side effects."""
    base = int(msg.base_mode)
    custom = int(msg.custom_mode)
    return {'state': 'HEARTBEAT',
            'sysid': int(msg.get_srcSystem()),
            'base_mode': base,
            'custom_mode': custom,
            'armed': bool(base & 128),
            'guided': custom == 4,
            'time_boot_s': (round(float(msg.time_boot_ms) / 1000.0, 3)
                            if getattr(msg, 'time_boot_ms', None) is not None else None),
            'received_utc': _utc(),
            'received_monotonic': time.monotonic()}


def heartbeat_fresh(state: dict | None, *, max_age_s: float = 12.0) -> dict:
    if not state:
        return {'fresh': False, 'reason': 'HEARTBEAT not observed', 'age_s': None,
                'limit_s': float(max_age_s)}
    age = state.get('age_s')
    fresh = bool(state.get('armed') and state.get('guided')
                 and age is not None and 0 <= float(age) <= float(max_age_s))
    return {'fresh': fresh,
            'reason': None if fresh else 'HEARTBEAT stale or not armed/GUIDED',
            'age_s': age, 'limit_s': float(max_age_s)}


def diagnose_staleness(snapshot: dict, routes: dict | None = None, *,
                       max_age_s: float = MAX_TELEMETRY_AGE_S) -> dict:
    """Attribute stale/missing telemetry to the exact SYSID and kind.

    Never defaults to SYSID 1; returns `UNKNOWN` only when no per-SYSID evidence
    exists at all.
    """
    routes = routes or {}
    freshness = snapshot.get('telemetry_freshness') or {}
    stale = []
    for sid in sorted({int(k) for k in freshness} | {int(k) for k in routes}):
        port = None
        route = routes.get(int(sid)) or routes.get(str(sid))
        if route:
            port = int(route.get('telemetry_port', -1))
        entries = freshness.get(int(sid)) or freshness.get(str(sid)) or {}
        if not entries:
            stale.append({'sysid': int(sid), 'kind': 'UNKNOWN',
                          'reason': 'no per-SYSID freshness evidence',
                          'expected_port': port, 'age_s': None})
            continue
        for kind in ('battery', 'positions', 'gps'):
            entry = entries.get(kind) or {}
            raw_age = entry.get('raw_age_s')
            age = raw_age if raw_age is not None else entry.get('age_s')
            present = bool(entry.get('present'))
            fresh = bool(entry.get('fresh'))
            bad = (not present or not fresh or age is None
                   or float(age) < MIN_TELEMETRY_AGE_S
                   or float(age) > float(max_age_s))
            if bad:
                stale.append({'sysid': int(sid), 'kind': kind,
                              'reason': ('missing' if not present else 'stale'),
                              'expected_port': port, 'age_s': age,
                              'raw_age_s': raw_age,
                              'timestamp_wall_time': entry.get('wall_time')})
    if not freshness and not routes:
        return {'status': 'UNKNOWN', 'stale': [], 'max_age_s': float(max_age_s)}
    return {'status': 'FAIL' if stale else 'PASS', 'stale': stale,
            'max_age_s': float(max_age_s),
            'min_age_s': MIN_TELEMETRY_AGE_S}


def diagnostics_row(snapshot: dict, *, phase: str, routes: dict | None = None,
                    heartbeat: dict | None = None, nav: dict | None = None) -> dict:
    """Build one bounded, JSON-serializable diagnostic record."""
    return {
        'event': 'TELEMETRY_DIAGNOSTICS',
        'phase': phase,
        'utc': _utc(),
        'monotonic': time.monotonic(),
        'expected_ports': {str(int(k)): int(v.get('telemetry_port', -1))
                           for k, v in (routes or {}).items()},
        'bound_ports': snapshot.get('bound_ports', []),
        'bind_errors': snapshot.get('bind_errors', {}),
        'post_bind_errors': snapshot.get('post_bind_errors', {}),
        'receiver_watchdog': snapshot.get('receiver_watchdog', {}),
        'observed_sysids_per_port': snapshot.get('observed_sysids_per_port', {}),
        'observed_types_per_port': snapshot.get('observed_types_per_port', {}),
        'message_counts_per_port': snapshot.get('message_counts_per_port', {}),
        'per_type_counts_per_port': snapshot.get('per_type_counts_per_port', {}),
        'last_received_wall_time_per_port': snapshot.get(
            'last_received_wall_time_per_port', {}),
        'per_sysid_freshness': snapshot.get('telemetry_freshness', {}),
        'freshness_max_age_s': snapshot.get('freshness_max_age_s', MAX_TELEMETRY_AGE_S),
        'stale_diagnosis': diagnose_staleness(snapshot, routes),
        'heartbeat': heartbeat,
        'navigation_event': nav,
    }


class TelemetryRecorder:
    """Bounded queue + writer thread; `record()` never blocks the receiver."""

    def __init__(self, evidence_dir: Path, *, maxsize: int = 512):
        self.path = Path(evidence_dir) / 'telemetry_diagnostics.jsonl'
        self.queue = queue.Queue(maxsize=max(1, int(maxsize)))
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._counters = {'written': 0, 'dropped': 0, 'enqueued': 0,
                          'write_errors': 0, 'shutdown_timeout': False,
                          'residual': 0, 'silent_loss': 0}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self.thread is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stop.clear()
        self.thread = threading.Thread(target=self._writer, daemon=True,
                                       name='ss-telemetry-recorder')
        self.thread.start()

    def _writer(self) -> None:
        while not self.stop.is_set() or not self.queue.empty():
            try:
                row = self.queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                with self.path.open('a') as f:
                    f.write(json.dumps(row, sort_keys=True, default=str) + '\n')
                with self._lock:
                    self._counters['written'] += 1
            except Exception:
                with self._lock:
                    self._counters['dropped'] += 1
                    self._counters['write_errors'] += 1

    def record(self, row: dict) -> None:
        """Nonblocking enqueue; overflow increments `dropped`, never waits."""
        try:
            self.queue.put_nowait(row)
            with self._lock:
                self._counters['enqueued'] += 1
        except queue.Full:
            with self._lock:
                self._counters['enqueued'] += 1
            with self._lock:
                self._counters['dropped'] += 1

    def counters(self) -> dict:
        with self._lock:
            out = dict(self._counters)
        out['queued'] = self.queue.qsize()
        return out

    def shutdown(self, timeout_s: float = 5.0) -> dict:
        """Bounded stop with explicit accounting; no evidence is lost silently."""
        self.stop.set()
        timed_out = False
        if self.thread is not None:
            self.thread.join(timeout=max(0.0, float(timeout_s)))
            timed_out = self.thread.is_alive()
            self.thread = None
        drained = 0
        if not timed_out:
            while True:
                try:
                    row = self.queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    with self.path.open('a') as f:
                        f.write(json.dumps(row, sort_keys=True, default=str) + '\n')
                    with self._lock:
                        self._counters['written'] += 1
                    drained += 1
                except Exception:
                    with self._lock:
                        self._counters['dropped'] += 1
                        self._counters['write_errors'] += 1
        residual = self.queue.qsize()
        if timed_out and residual:
            with self._lock:
                self._counters['dropped'] += residual
                self._counters['write_errors'] += residual
        with self._lock:
            self._counters['shutdown_timeout'] = bool(timed_out)
            self._counters['residual'] = int(residual)
            self._counters['silent_loss'] = max(0, int(self._counters['enqueued'])
                                               - int(self._counters['written'])
                                               - int(self._counters['dropped']))
            out = dict(self._counters)
        return {'complete': not timed_out and out['silent_loss'] == 0,
                'timed_out': bool(timed_out), 'drained': drained,
                'counters': out}
