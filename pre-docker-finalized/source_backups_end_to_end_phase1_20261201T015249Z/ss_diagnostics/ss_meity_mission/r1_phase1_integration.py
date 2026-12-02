#!/usr/bin/env python3
"""SS-owned Phase 1 bridge connecting the seven §7 interfaces.

G10 wiring permission is recorded in register v6; guarded completion remains
blocked pending its separate approval. No runtime action occurs at import.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import r1_manifest_adapter as manifest_adapter
import r1_mission_logger as mission_logger
import r1_safety_gates as safety

APPROVED_RETENTION_ROOT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_r1_runs/')
PHASE1_INTEGRATION_ENABLED = True   # v6 G10 permission recorded
GUARDED_COMPLETION_ENABLED = False  # separate approval required


class Phase1BridgeError(ValueError):
    pass


def guarded_completion_blocked() -> dict:
    """Explicit fence: Phase 1 logging never completes a task."""
    return {'guarded_completion': False, 'complete_task_enabled': False,
            'reason': 'separate authorization required; mission_core.complete_task stays disabled'}


class Phase1Bridge:
    """Owns the approved-root run folder and §7 records for one session."""

    def __init__(self, *, manifest: dict | None = None,
                 clock_domain: str = 'CAMERA_HEADER', run_id: str | None = None,
                 enforce_ros_clock: bool = False) -> None:
        if not PHASE1_INTEGRATION_ENABLED:
            raise Phase1BridgeError('Phase 1 integration disabled')
        self.manifest = manifest or manifest_adapter.build_manifest()
        stamp = run_id or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        self.run_dir = APPROVED_RETENTION_ROOT / f'SS_MEITY_R1_{stamp}'
        self.active_clock_domain = mission_logger.canonical_clock_domain(clock_domain)
        self.enforce_ros_clock = bool(enforce_ros_clock)
        self.logger = mission_logger.MissionLogger(
            self.run_dir, clock_domain=self.active_clock_domain,
            manifest=self.manifest, rehydrate=True)
        self.reported: set[str] = set()
        self.relay_order: list[str] = []

    def _clock_check(self) -> None:
        if self.enforce_ros_clock and self.active_clock_domain != 'ROS_CLOCK':
            raise Phase1BridgeError('production §7 record requires authoritative ROS_CLOCK')

    # Interface 1 — mission lifecycle -----------------------------------------
    def mission_start(self, *, sim_time: float, note: str = 'TEST_ONLY phase1 start',
                      sysid: int = 1) -> dict:
        self._clock_check()
        vehicle = manifest_adapter.resolve(self.manifest, sysid)['name']
        return self.logger.mission_event('start', time_value=sim_time, note=note,
                                         vehicle=vehicle,
                                         clock_domain=self.active_clock_domain)

    def mission_terminal(self, event: str, *, sim_time: float, note: str) -> dict:
        self._clock_check()
        return self.logger.mission_event(event, time_value=sim_time, note=note,
                                         clock_domain=self.active_clock_domain)

    # Interface 2 — manifest-derived identity ---------------------------------
    def vehicle_name(self, sysid: int) -> str:
        return manifest_adapter.resolve(self.manifest, sysid)['name']

    # Interface 3 — marker report and original image provenance ---------------
    def report_if_new(self, event: dict, *, sim_time: float) -> dict | None:
        """Idempotent call-site helper: repeated detections never duplicate records."""
        marker = event.get('aruco_id')
        if marker is not None and str(int(marker)) in self.reported:
            return None
        return self.report(event, sim_time=sim_time)

    def report(self, event: dict, *, sim_time: float,
               relay_vehicles: list[str] | None = None) -> dict:
        marker = int(event.get('aruco_id', -1))
        if marker < 0:
            raise Phase1BridgeError('marker id missing')
        key = str(marker)
        if key in self.reported:
            raise Phase1BridgeError('duplicate marker report')
        image = event.get('original_image') or {}
        raw_sha = event.get('raw_observation_sha256')
        if (not isinstance(raw_sha, str) or len(raw_sha) != 64
                or re.fullmatch(r'[0-9a-fA-F]{64}', raw_sha) is None):
            raise Phase1BridgeError('original image sha256 invalid')
        if image.get('sha256') != raw_sha:
            raise Phase1BridgeError('image provenance mismatch')
        event_id = event.get('event_id')
        if not isinstance(event_id, str) or not event_id:
            raise Phase1BridgeError('observation event id missing')
        sysid = int(event.get('uav_id', 1))
        self._clock_check()
        record = self.logger.site_report(
            marker_id=marker, image_path=str(image.get('path') or raw_sha),
            image_sha256=raw_sha, observation_event_id=event_id,
            time_value=sim_time, vehicle=self.vehicle_name(sysid),
            relay_vehicles=relay_vehicles if relay_vehicles is not None else self.relay_order,
            clock_domain=self.active_clock_domain)
        self.reported.add(key)
        return record

    # Interface 4 — comms records and relay order -----------------------------
    def comms_from_hops(self, hops: list[dict], *, sim_time: float) -> list[dict]:
        records = []
        for hop in hops:
            src = hop.get('from') or hop.get('sender')
            dst = hop.get('to') or hop.get('receiver')
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            src_name = self.vehicle_name(int(src[3:])) if src.startswith('uav') else src
            dst_name = self.vehicle_name(int(dst[3:])) if dst.startswith('uav') else dst
            self._clock_check()
            records.append(self.logger.comms_event(
                from_vehicle=src_name, to_vehicle=dst_name,
                msg_type='MESH_HOP', summary='relay hop', time_value=sim_time,
                clock_domain=self.active_clock_domain,
                source='MESH_SIMULATOR_MODEL', measurement_class='SIMULATION_MODEL'))
            if src_name not in self.relay_order:
                self.relay_order.append(src_name)
        return records

    # Interface 5 — simulation clock domain -----------------------------------
    def clock(self, source: str) -> str:
        """Record the authoritative time source for subsequent §7 records."""
        canonical = mission_logger.canonical_clock_domain(source)
        self.active_clock_domain = canonical
        self.logger.clock_domain = canonical
        return canonical

    # Interface 6 — separate mission_log folder -------------------------------
    @property
    def mission_log_dir(self) -> Path:
        return self.logger.log_dir

    # Interface 7 — SHA256 integrity and archive reference --------------------
    def reference_archive(self, path: str | Path) -> dict:
        return self.logger.reference_organizer_archive(path)

    def finalize(self) -> dict:
        manifest = self.logger.finalize()
        manifest['guarded_completion'] = guarded_completion_blocked()
        manifest['safety_sources'] = safety.SOURCES
        return manifest
