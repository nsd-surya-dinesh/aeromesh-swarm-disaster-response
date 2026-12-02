#!/usr/bin/env python3
"""SS-owned organizer §7 mission logging implementation.

Writes JSON Lines records in a separate mission_log folder and references the
unmodified organizer uavsim archive by SHA256. No pipeline call sites are added.

TEST ONLY compatibility fixes in this revision:
  1. clock-domain transition: a per-record clock_domain may be supplied and
     CAMERA_HEADER_FALLBACK is canonicalized to CAMERA_HEADER; wall time stays
     unsupported.
  2. terminal-event lifecycle: end and abort are independent, so a legitimate
     end->abort or abort->end sequence is representable while duplicate
     terminal events and start-after-terminal remain rejected.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any

APPROVED_RETENTION_ROOT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_runs/')
MISSION_EVENTS = frozenset({'start', 'end', 'abort'})
SUPPORTED_CLOCKS = frozenset({'ROS_CLOCK', 'CAMERA_HEADER'})
CLOCK_DOMAIN_ALIASES = {
    'ROS_CLOCK': 'ROS_CLOCK',
    'CAMERA_HEADER': 'CAMERA_HEADER',
    'CAMERA_HEADER_FALLBACK': 'CAMERA_HEADER',
}


class MissionLoggerError(ValueError):
    pass


def canonical_clock_domain(value: Any) -> str:
    """Resolve a pipeline clock-domain label to a logger-supported domain.

    The live pipeline emits CAMERA_HEADER_FALLBACK before ROS /clock becomes
    authoritative. The alias is canonicalized to CAMERA_HEADER; WALL_TIME and
    unknown labels remain rejected. This is a TEST ONLY compatibility fix; no
    pipeline or runtime behavior is changed.
    """
    if not isinstance(value, str):
        raise MissionLoggerError('unsupported clock domain')
    domain = CLOCK_DOMAIN_ALIASES.get(value)
    if domain is None or domain not in SUPPORTED_CLOCKS:
        raise MissionLoggerError('unsupported clock domain')
    return domain


def canonical_json(value: Any) -> bytes:
    normalized = json.loads(json.dumps(value, separators=(',', ':')))
    return json.dumps(normalized, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sha256_file(path: str | Path) -> str:
    target = Path(path)
    if not target.is_file():
        raise MissionLoggerError(f'file unavailable: {target}')
    digest = hashlib.sha256()
    with target.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def sim_time(value: Any, clock_domain: str) -> float:
    """Accept only finite, non-negative simulation time from an approved clock."""
    canonical_clock_domain(clock_domain)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise MissionLoggerError('sim_time must be numeric') from exc
    if not math.isfinite(result) or result < 0:
        raise MissionLoggerError('sim_time must be finite and non-negative')
    return result


def resolve_vehicle(manifest: dict, uav_id: int) -> dict:
    """Resolve name/SYSID from the organizer manifest, never from a hardcoded list."""
    vehicles = manifest.get('vehicles') if isinstance(manifest, dict) else None
    if not isinstance(vehicles, list) or not vehicles:
        raise MissionLoggerError('manifest vehicles missing')
    matches = [v for v in vehicles if isinstance(v, dict)
               and int(v.get('sysid', -1)) == int(uav_id)]
    if len(matches) != 1:
        raise MissionLoggerError('manifest SYSID missing or ambiguous')
    name = matches[0].get('name')
    if not isinstance(name, str) or not name:
        raise MissionLoggerError('manifest vehicle name missing')
    return {'name': name, 'sysid': int(uav_id)}


class MissionLogger:
    """Append-only JSONL logger with atomic rewrite and integrity manifest."""

    def __init__(self, run_dir: str | Path, *, clock_domain: str = 'ROS_CLOCK',
                 manifest: dict | None = None, rehydrate: bool = False) -> None:
        if canonical_clock_domain(clock_domain) not in SUPPORTED_CLOCKS:
            raise MissionLoggerError('unsupported clock domain')
        self.root = Path(run_dir)
        if not self.root.is_relative_to(APPROVED_RETENTION_ROOT.resolve()):
            raise MissionLoggerError('run directory outside approved retention root')
        self.root.mkdir(parents=True, exist_ok=True)
        self.log_dir = self.root / 'mission_log'
        self.archive_dir = self.root / 'archive_reference'
        self.log_dir.mkdir(exist_ok=True)
        self.archive_dir.mkdir(exist_ok=True)
        self.clock_domain = canonical_clock_domain(clock_domain)
        self.clock_domains_used: set[str] = set()
        self.manifest = manifest
        self.files = {
            'mission': self.log_dir / 'mission.jsonl',
            'report': self.log_dir / 'report.jsonl',
            'comms': self.log_dir / 'comms.jsonl',
            'command': self.log_dir / 'command.jsonl',
        }
        self.started = False
        self.ended = False
        self.aborted = False
        self.reported_markers: set[str] = set()
        if rehydrate:
            self._rehydrate()

    def _rehydrate(self) -> None:
        """Opt-in recovery of guards from retained JSONL for resumed runs.

        Default-off so existing append-only test dirs remain repeatable; a
        production/resumed instance should request rehydrate=True so a second
        start/end/abort or duplicate marker is rejected across instances.
        """
        mission_path = self.files['mission']
        if mission_path.is_file():
            events = [json.loads(line).get('event')
                      for line in mission_path.read_text(encoding='utf-8').splitlines() if line]
            self.started = 'start' in events
            self.ended = 'end' in events
            self.aborted = 'abort' in events
        report_path = self.files['report']
        if report_path.is_file():
            for line in report_path.read_text(encoding='utf-8').splitlines():
                if not line:
                    continue
                marker = json.loads(line).get('marker_id')
                if marker is not None:
                    self.reported_markers.add(str(int(marker)))
        for path in self.files.values():
            if not path.is_file():
                continue
            for line in path.read_text(encoding='utf-8').splitlines():
                if not line:
                    continue
                label = json.loads(line).get('clock_domain')
                if isinstance(label, str):
                    try:
                        self.clock_domains_used.add(canonical_clock_domain(label))
                    except MissionLoggerError:
                        pass

    def _append(self, kind: str, record: dict) -> dict:
        if kind not in self.files:
            raise MissionLoggerError('unknown log kind')
        domain = canonical_clock_domain(record.get('clock_domain', self.clock_domain))
        stamped = sim_time(record.get('sim_time'), domain)
        complete = dict(record)
        complete['kind'] = kind
        complete['sim_time'] = stamped
        complete['clock_domain'] = domain
        complete['wall_time'] = time.time()
        self.clock_domains_used.add(domain)
        target = self.files[kind]
        lines = []
        if target.exists():
            lines = [json.loads(line) for line in target.read_text(encoding='utf-8').splitlines() if line]
        lines.append(complete)
        tmp = target.with_suffix(target.suffix + '.tmp')
        tmp.write_text('\n'.join(json.dumps(line, sort_keys=True, separators=(',', ':'))
                                 for line in lines) + '\n', encoding='utf-8')
        os.replace(tmp, target)
        return complete

    def mission_event(self, event: str, *, time_value: Any, note: str,
                      vehicle: str | None = None,
                      clock_domain: str | None = None) -> dict:
        if event not in MISSION_EVENTS:
            raise MissionLoggerError('unknown mission event')
        if event == 'start':
            if self.started:
                raise MissionLoggerError('duplicate mission start')
        elif event == 'end':
            if not self.started:
                raise MissionLoggerError('mission end/abort before start or after completion')
            if self.ended:
                raise MissionLoggerError('duplicate mission end')
        else:  # abort
            if not self.started:
                raise MissionLoggerError('mission end/abort before start or after completion')
            if self.aborted:
                raise MissionLoggerError('duplicate mission abort')
        record = {'event': event, 'sim_time': time_value, 'note': note}
        if vehicle is not None:
            record['vehicle'] = vehicle
        if clock_domain is not None:
            record['clock_domain'] = clock_domain
        result = self._append('mission', record)
        # Latch only after validation and a successful write; a rejected event
        # must never consume the one permitted start/end/abort slot.
        if event == 'start':
            self.started = True
        elif event == 'end':
            self.ended = True
        else:
            self.aborted = True
        return result

    def site_report(self, *, marker_id: int, image_path: str,
                    image_sha256: str, observation_event_id: str,
                    time_value: Any, vehicle: str,
                    relay_vehicles: list[str] | None = None,
                    clock_domain: str | None = None) -> dict:
        key = str(int(marker_id))
        if key in self.reported_markers:
            raise MissionLoggerError('duplicate site report for marker')
        if not isinstance(image_sha256, str) or len(image_sha256) != 64:
            raise MissionLoggerError('invalid image sha256')
        if not isinstance(observation_event_id, str) or not observation_event_id:
            raise MissionLoggerError('observation event id missing')
        relays = relay_vehicles or []
        if not isinstance(relays, list) or not all(isinstance(v, str) and v for v in relays):
            raise MissionLoggerError('invalid relay vehicle order')
        record = {
            'marker_id': int(marker_id),
            'image': {'path': image_path, 'sha256': image_sha256},
            'observation_event_id': observation_event_id,
            'vehicles': list(relays),
            'sim_time': time_value, 'vehicle': vehicle,
        }
        if clock_domain is not None:
            record['clock_domain'] = clock_domain
        result = self._append('report', record)
        # Latch only after validation and a successful write.
        self.reported_markers.add(key)
        return result

    def comms_event(self, *, from_vehicle: str, to_vehicle: str,
                    msg_type: str, summary: str, time_value: Any,
                    clock_domain: str | None = None,
                    source: str | None = None,
                    measurement_class: str | None = None) -> dict:
        for key, value in (('from', from_vehicle), ('to', to_vehicle),
                           ('type', msg_type), ('summary', summary)):
            if not isinstance(value, str) or not value:
                raise MissionLoggerError(f'comms {key} missing')
        record = {
            'from': from_vehicle, 'to': to_vehicle, 'type': msg_type,
            'summary': summary, 'sim_time': time_value,
        }
        if clock_domain is not None:
            record['clock_domain'] = clock_domain
        if source is not None:
            record['source'] = source
        if measurement_class is not None:
            record['measurement_class'] = measurement_class
        return self._append('comms', record)

    def command_event(self, *, vehicle: str, msg: str, fields: dict,
                      time_value: Any, clock_domain: str | None = None) -> dict:
        if not isinstance(vehicle, str) or not vehicle or not isinstance(msg, str) or not msg:
            raise MissionLoggerError('command record missing vehicle or msg')
        record = {
            'vehicle': vehicle, 'msg': msg, 'fields': dict(fields),
            'sim_time': time_value,
        }
        if clock_domain is not None:
            record['clock_domain'] = clock_domain
        return self._append('command', record)

    def reference_organizer_archive(self, archive_path: str | Path) -> dict:
        """Record the unmodified organizer archive; never copy or alter it."""
        target = Path(archive_path)
        digest = sha256_file(target)
        record = {'path': str(target), 'sha256': digest, 'size': target.stat().st_size,
                  'modified': False}
        path = self.archive_dir / 'organizer_archive_reference.json'
        path.write_text(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n',
                        encoding='utf-8')
        return record

    def finalize(self) -> dict:
        entries = []
        for path in sorted(self.root.rglob('*')):
            if (path.is_file() and path.suffix != '.tmp'
                    and path.name not in ('MANIFEST.json', 'SHA256SUMS.txt')):
                entries.append({'path': str(path.relative_to(self.root)),
                                'role': path.parent.name or 'root',
                                'sha256': sha256_file(path),
                                'size': path.stat().st_size})
        # Derive lifecycle and domains from retained records so a resumed
        # logger instance emits a manifest consistent with the files on disk.
        domains = set(self.clock_domains_used)
        lifecycle = {'started': self.started, 'ended': self.ended, 'aborted': self.aborted}
        for path in sorted(self.files.values()):
            if not path.is_file():
                continue
            on_disk = [json.loads(line)
                       for line in path.read_text(encoding='utf-8').splitlines() if line]
            for rec in on_disk:
                label = rec.get('clock_domain')
                if isinstance(label, str):
                    try:
                        domains.add(canonical_clock_domain(label))
                    except MissionLoggerError:
                        pass
            if path == self.files['mission']:
                events = [rec.get('event') for rec in on_disk]
                lifecycle = {'started': 'start' in events, 'ended': 'end' in events,
                             'aborted': 'abort' in events}
        manifest = {'schema': 'SS_MEITY_R1_MISSION_LOG_V1',
                    'format': 'JSONL', 'clock_domain': self.clock_domain,
                    'clock_domains_used': sorted(domains),
                    'mission_lifecycle': lifecycle,
                    'files': entries, 'record_count': {
                        kind: sum(1 for line in path.read_text(encoding='utf-8').splitlines() if line)
                        for kind, path in self.files.items() if path.exists()}}
        tmp = self.root / 'MANIFEST.json.tmp'
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.replace(tmp, self.root / 'MANIFEST.json')
        sums = self.root / 'SHA256SUMS.txt'
        sums.write_text('\n'.join(f"{e['sha256']}  {e['path']}" for e in entries) + '\n',
                        encoding='utf-8')
        return manifest

    @staticmethod
    def reading_guide() -> str:
        return ('mission.jsonl/report.jsonl/comms.jsonl/command.jsonl are one JSON object per line; '
                'every record has kind, sim_time and clock_domain; vehicle names come from the '
                'organizer manifest; report.image carries original image path and SHA256; '
                'report.vehicles preserves relay order; organizer .tar.gz is read with uavsim review.')
