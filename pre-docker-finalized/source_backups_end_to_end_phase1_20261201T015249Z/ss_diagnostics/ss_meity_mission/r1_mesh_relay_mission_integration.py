#!/usr/bin/env python3
"""SS-owned dynamic relay and mesh-to-GCS delivery integration (default-disabled).

Uses the verified relay topology adapter and authoritative mesh/GCS delivery
functions. No process, socket, MAVLink command or runtime network evidence is
created by this module. Missing or stale communication evidence fails closed.
"""
from __future__ import annotations

import math
import os
from typing import Any

import r1_relay_integration as relay_adapter
import r1_mesh_gcs_delivery as delivery
import delivery_metrics as metrics
import r1_meity_config as meity

OPTIN_ENV = 'SS_MESH_RELAY_INTEGRATION_ENABLED'
UNAVAILABLE = 'COMMUNICATION_INPUT_UNAVAILABLE'
CLASSIFICATION = 'SS_DYNAMIC_MESH_RELAY_INTEGRATION'
GT_MARKERS = ('ground_truth', 'groundtruth', 'gt_', 'true_', 'organizer_truth')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
MAX_DROP_RATE = 0.30
MAX_LINK_LATENCY_S = 10.0


class CommunicationError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise CommunicationError('invalid ' + label) from exc
    if not math.isfinite(out):
        raise CommunicationError('invalid ' + label)
    return out


def _reject_gt(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise CommunicationError('communication evidence nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            if any(m in str(key).lower() for m in GT_MARKERS):
                raise CommunicationError('ground-truth input rejected: ' + str(key))
            _reject_gt(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_gt(item, depth + 1)
    elif isinstance(obj, str) and any(m in obj.lower() for m in GT_MARKERS):
        raise CommunicationError('ground-truth input rejected')


class MeshRelayContext:
    """Dynamic relay selection and authoritative mesh/GCS delivery for one run."""

    def __init__(self, *, manifest: dict, positions: dict[int, tuple[float, float]],
                 battery: dict[int, float], availability: dict[int, bool],
                 link_stats: dict[str, dict] | None = None,
                 return_home: dict[int, bool] | None = None,
                 now_wall: float, battery_reserve: float = 0.20):
        if not enabled():
            raise CommunicationError('mesh relay integration disabled')
        if not isinstance(manifest, dict) or not manifest.get('runtime_manifest'):
            raise CommunicationError('validated runtime manifest required')
        for doc in (manifest, positions, battery, availability,
                    link_stats or {}, return_home or {}):
            _reject_gt(doc)
        self.manifest = manifest
        self.positions = {int(k): (float(v[0]), float(v[1])) for k, v in positions.items()}
        self.battery = {int(k): _finite(v, 'battery') for k, v in battery.items()}
        self.availability = {int(k): bool(v) for k, v in availability.items()}
        self.link_stats = link_stats or {}
        self.return_home = {int(k): bool(v) for k, v in (return_home or {}).items()}
        self.now_wall = _finite(now_wall, 'now_wall')
        self.battery_reserve = _finite(battery_reserve, 'battery reserve')
        if not 0 <= self.battery_reserve < 1:
            raise CommunicationError('battery reserve invalid')
        self.name_by_sysid = {int(v['sysid']): str(v['name'])
                              for v in manifest.get('vehicles', [])}
        self.topology = relay_adapter.build_relay_topology(
            manifest, {self.name_by_sysid[s]: p for s, p in self.positions.items()},
            gcs_pose=tuple(float(v) for v in (manifest.get('gcs_pose_enu') or (0.0, 0.0))))
        if self.topology['violations']:
            raise CommunicationError('relay hop limit violated')
        self.failed: set[int] = set()
        self.delivered_packet_ids: set[str] = set()
        self.relay_assignments: list[dict] = []

    def _eligible(self, sysid: int) -> bool:
        if sysid in self.failed:
            return False
        if not self.availability.get(sysid, False):
            return False
        if self.return_home.get(sysid, False):
            return False
        if self.battery.get(sysid, 0.0) <= self.battery_reserve:
            return False
        for key, stats in self.link_stats.items():
            if not str(key).endswith('->GCS') or not str(key).startswith('uav%d' % sysid):
                continue
            drop = _finite(stats.get('dropped_ratio', stats.get('drop_rate', 0.0)), 'drop rate')
            latency = _finite(stats.get('latency_s', 0.0), 'link latency')
            if drop > MAX_DROP_RATE or latency > MAX_LINK_LATENCY_S:
                return False
        return True

    def select_relay(self) -> int | None:
        """Choose an eligible relay from genuine availability/link/battery evidence."""
        candidates = [sid for sid in sorted(self.name_by_sysid) if self._eligible(sid)]
        if not candidates:
            return None
        def score(sid: int) -> float:
            battery = self.battery.get(sid, 0.0)
            drop = 0.0
            for key, stats in self.link_stats.items():
                if str(key).startswith('uav%d' % sid) and str(key).endswith('->GCS'):
                    drop = _finite(stats.get('dropped_ratio', stats.get('drop_rate', 0.0)),
                                   'drop rate')
            return battery - drop
        chosen = max(candidates, key=score)
        self.relay_assignments.append({
            'sysid': chosen, 'name': self.name_by_sysid[chosen],
            'wall_time': self.now_wall, 'reason': 'GENUINE_EVIDENCE_SELECTION',
            'commands_issued': False, 'ground_truth_read': False})
        return chosen

    def mark_failure(self, sysid: int) -> int | None:
        """Handle link/UAV failure by excluding the node and reassigning."""
        self.failed.add(int(sysid))
        return self.select_relay()

    def install_on_mesh(self, mesh: Any, panel: Any = None) -> None:
        """Apply topology and relay role without issuing commands."""
        if mesh is None or not hasattr(mesh, 'update_topology'):
            raise CommunicationError('mesh transport unavailable')
        nodes = {'GCS': (float(self.manifest.get('gcs_pose_enu', [0, 0])[0]),
                         float(self.manifest.get('gcs_pose_enu', [0, 1])[1]))}
        for sid, pose in self.positions.items():
            nodes['uav%d' % sid] = pose
        relay = self.select_relay()
        roles = {'GCS': 'GCS'}
        for sid in self.name_by_sysid:
            roles['uav%d' % sid] = 'RELAY' if sid == relay else 'UAV'
        mesh.update_topology(nodes, roles)
        for sid in self.failed:
            if hasattr(mesh, 'fail_node'):
                mesh.fail_node('uav%d' % sid)
        if panel is not None and relay is not None and hasattr(panel, 'set_relay'):
            panel.set_relay(self.name_by_sysid[relay])

    def deliver(self, *, mesh: Any, observation: dict, image: bytes,
                packet_id: str, detection_wall_time: float,
                created_wall_time: float, now_wall: float | None = None,
                ack: dict | None = None, receipt: dict | None = None) -> dict:
        """Authoritative mesh→GCS delivery using verified r1_mesh_gcs_delivery functions."""
        if packet_id in self.delivered_packet_ids:
            raise CommunicationError('duplicate packet rejected')
        packet = delivery.build_packet(
            observation, image, self.manifest, packet_id=packet_id,
            detection_wall_time=detection_wall_time,
            created_wall_time=created_wall_time, now=now_wall or self.now_wall)
        forwarded = delivery.forward(mesh, packet)
        ack_verdict = delivery.correlate_ack(ack or {}, packet, now=now_wall or self.now_wall) if ack else None
        receipt_verdict = delivery.gcs_receipt(receipt or {}, packet, now=now_wall or self.now_wall) if receipt else None
        sla_verdict = None
        if receipt_verdict is not None:
            sla_verdict = delivery.sla(
                detection_wall_time, receipt or {}, packet,
                ack_wall_time=(ack or {}).get('gcs_received_wall_time'),
                hop_events=forwarded.get('hop_events', []),
                measurement_class='SIMULATOR_MODEL', now=now_wall or self.now_wall)
        result = {'classification': CLASSIFICATION, 'packet': packet,
                  'forward': forwarded, 'ack': ack_verdict,
                  'receipt': receipt_verdict, 'sla': sla_verdict,
                  'commands_issued': False, 'runtime_forwarding_verified': False,
                  'ground_truth_read': False}
        if forwarded.get('status') == 'DELIVERED':
            self.delivered_packet_ids.add(packet_id)
        return result
