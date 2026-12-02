#!/usr/bin/env python3
"""SS-owned relay topology adapter for genuine RelayNode processes.

Uses manifest `extra_out` endpoints as the relay source/next-hop ports. It never
starts a process, opens a socket or modifies organizer files. All outgoing hops
are validated against the 100 m limit. The static base port is an offline
fallback only and is never used when manifest endpoints are present.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

OFFLINE_RELAY_BASE_PORT = 49300   # regression fixture fallback only
MAX_HOP_M = 100.0
JOURNAL_ROOT = Path('/home/surya/pushpak_native/final_evidence/relay_journals')
ENDPOINT_RE = re.compile(r'^(?:udp:)?(127\.0\.0\.1):(\d+)$')


class RelayIntegrationError(ValueError):
    pass


def parse_endpoint(value: Any, label: str) -> tuple[str, int]:
    if not isinstance(value, str):
        raise RelayIntegrationError(f'{label} missing')
    match = ENDPOINT_RE.match(value)
    if not match:
        raise RelayIntegrationError(f'{label} is not a localhost endpoint')
    return match.group(1), int(match.group(2))


def build_relay_topology(manifest: dict, positions: dict[str, tuple[float, float]],
                        *, gcs_name: str = 'GCS',
                        gcs_pose: tuple[float, float] | None = None) -> dict:
    """Prepare RelayNode configs with manifest-derived endpoints and <=100 m hops."""
    vehicles = manifest.get('vehicles', [])
    if not vehicles:
        raise RelayIntegrationError('manifest vehicles missing')
    gcs = tuple(float(v) for v in (gcs_pose or manifest.get('gcs_pose_enu') or ())) if (
        gcs_pose is not None or manifest.get('gcs_pose_enu')) else None
    if gcs is None and gcs_name not in positions:
        raise RelayIntegrationError('GCS position missing')
    gcs_xy = gcs if gcs is not None else tuple(float(v) for v in positions[gcs_name][:2])
    endpoints = []
    for index, vehicle in enumerate(vehicles):
        extra = vehicle.get('extra_out') or []
        source = extra[0] if extra else vehicle.get('command')
        if source is None:
            source = f'127.0.0.1:{OFFLINE_RELAY_BASE_PORT + index}'
        endpoints.append(parse_endpoint(source, f'relay endpoint for {vehicle.get("name")}'))
    topology: list[dict] = []
    violations = []
    for index, vehicle in enumerate(vehicles):
        name = str(vehicle['name'])
        pose = positions.get(name)
        if pose is None or len(pose) < 2:
            raise RelayIntegrationError(f'position missing for {name}')
        node_pose = (float(pose[0]), float(pose[1]))
        hop_m = math.hypot(node_pose[0] - gcs_xy[0], node_pose[1] - gcs_xy[1])
        if not math.isfinite(hop_m) or hop_m > MAX_HOP_M:
            violations.append({'node': name, 'hop_m': round(hop_m, 3),
                               'next_node': gcs_name})
        next_index = (index + 1) % len(endpoints)
        host, port = endpoints[index]
        next_host, next_port = endpoints[next_index]
        topology.append({
            'node_id': name, 'host': host, 'port': port,
            'next_host': next_host, 'next_port': next_port,
            'next_node': gcs_name,
            'positions': {name: node_pose, gcs_name: gcs_xy},
            'journal': str(JOURNAL_ROOT / f'relay_{name}.jsonl'),
            'hop_distance_m': round(hop_m, 3),
            'endpoint_source': 'manifest extra_out' if vehicle.get('extra_out') else 'offline_fallback',
        })
    return {'nodes': topology, 'violations': violations,
            'max_hop_m': MAX_HOP_M, 'processes_started': False,
            'sockets_opened': False, 'gcs_pose': gcs_xy,
            'claim': 'CONFIGURATION_ONLY'}


def build_verified_pipeline_nodes(manifest: dict, positions: dict[int, tuple[float, float]],
                                 gcs_pose: tuple[float, float] | None = None) -> tuple[dict, dict]:
    """Route production topology through the verified adapter and preserve uav1.. keys."""
    if not isinstance(manifest, dict) or not manifest.get('runtime_manifest'):
        raise RelayIntegrationError('validated runtime manifest required')
    vehicles = manifest.get('vehicles')
    if not isinstance(vehicles, list) or not vehicles:
        raise RelayIntegrationError('manifest vehicles missing')
    name_to_uid = {}
    positions_by_name = {}
    for vehicle in vehicles:
        if not isinstance(vehicle, dict):
            raise RelayIntegrationError('invalid manifest vehicle')
        name = vehicle.get('name')
        try:
            uid = int(vehicle.get('sysid'))
        except (TypeError, ValueError) as exc:
            raise RelayIntegrationError('invalid manifest SYSID') from exc
        if not isinstance(name, str) or not name or uid in name_to_uid.values():
            raise RelayIntegrationError('duplicate or invalid manifest identity')
        name_to_uid[name] = uid
        position = positions.get(uid)
        if not isinstance(position, (list, tuple)) or len(position) < 2:
            raise RelayIntegrationError('position missing for ' + name)
        positions_by_name[name] = (float(position[0]), float(position[1]))
    gcs = tuple(float(v) for v in (gcs_pose or manifest.get('gcs_pose_enu') or ()))
    if gcs is None or len(gcs) < 2:
        raise RelayIntegrationError('GCS position missing')
    topology = build_relay_topology(manifest, positions_by_name, gcs_pose=gcs)
    if topology['violations']:
        raise RelayIntegrationError('relay hop limit violated')
    nodes = {}
    for item in topology['nodes']:
        uid = name_to_uid.get(item['node_id'])
        if uid is None:
            raise RelayIntegrationError('relay identity mismatch')
        nodes['uav%d' % uid] = positions_by_name[item['node_id']]
    nodes['GCS'] = (float(gcs[0]), float(gcs[1]))
    if len(nodes) < 2:
        raise RelayIntegrationError('relay topology unavailable')
    return nodes, topology
