#!/usr/bin/env python3
"""SS-owned runtime manifest reader for the official uavsim workflow.

Read-only. Uses `/tmp/uavsim/rescue/manifest.json` when present; otherwise
falls back to the offline approved-static fleet used by regression tests.
No connection, command, network or organizer modification occurs here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

RUNTIME_MANIFEST_PATH = Path('/tmp/uavsim/rescue/manifest.json')
LOCALHOST = re.compile(r'^(?:udp:)?127\.0\.0\.1:(\d+)$')


class RuntimeManifestError(ValueError):
    pass


def _endpoint(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise RuntimeManifestError(f'{label} missing')
    match = LOCALHOST.match(value)
    if not match or not (1024 < int(match.group(1)) < 65536):
        raise RuntimeManifestError(f'{label} is not a valid localhost endpoint')
    return f'127.0.0.1:{match.group(1)}'


def _enu(value: Any, label: str) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise RuntimeManifestError(f'{label} missing')
    try:
        return float(value[0]), float(value[1]), float(value[2])
    except (TypeError, ValueError) as exc:
        raise RuntimeManifestError(f'{label} invalid') from exc


def load_runtime_manifest(path: str | Path = RUNTIME_MANIFEST_PATH) -> dict:
    """Parse the official manifest into SS-owned fleet configuration."""
    target = Path(path)
    if not target.is_file():
        raise RuntimeManifestError('runtime manifest unavailable')
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except Exception as exc:
        raise RuntimeManifestError('runtime manifest JSON invalid') from exc
    vehicles_raw = data.get('vehicles')
    if not isinstance(vehicles_raw, list) or len(vehicles_raw) != 4:
        raise RuntimeManifestError('runtime manifest must contain four vehicles')
    gcs_raw = (data.get('gcs') or {}).get('pose_enu')
    gcs_pose = (float(gcs_raw[0]), float(gcs_raw[1])) if isinstance(gcs_raw, list) and len(gcs_raw) >= 2 else (None, None)
    vehicles = []
    seen_sysids: set[int] = set()
    seen_names: set[str] = set()
    seen_endpoints: set[str] = set()
    for raw in vehicles_raw:
        name = raw.get('name')
        sysid = int(raw.get('sysid', -1))
        if not isinstance(name, str) or not name or name in seen_names:
            raise RuntimeManifestError('manifest vehicle name missing or duplicate')
        if sysid in seen_sysids or not 1 <= sysid <= 4:
            raise RuntimeManifestError('manifest SYSID missing or duplicate')
        seen_names.add(name); seen_sysids.add(sysid)
        endpoints = raw.get('endpoints') or {}
        telemetry = _endpoint(endpoints.get('mavlink'), 'manifest mavlink endpoint')
        extra = endpoints.get('extra_out')
        if not isinstance(extra, list) or not extra:
            raise RuntimeManifestError('manifest extra_out missing')
        extra_out = [_endpoint(value, 'manifest extra_out') for value in extra]
        command = extra_out[0]
        for endpoint in [telemetry] + extra_out:
            if endpoint in seen_endpoints:
                raise RuntimeManifestError('manifest endpoint collision')
            seen_endpoints.add(endpoint)
        spawn = _enu((raw.get('spawn') or {}).get('enu'), 'manifest spawn ENU')
        camera_topic = None
        gps_interface = 'MAVLINK_GPS_RAW_INT'
        gimbal_interface = None
        for sensor in (raw.get('capabilities') or {}).get('sensors', []) or []:
            kind = str(sensor.get('kind', ''))
            ros = sensor.get('ros') or {}
            topic = ros.get('topic') if isinstance(ros, dict) else None
            if 'camera' in kind.lower() and isinstance(topic, str) and topic:
                camera_topic = topic
            elif 'gps' in kind.lower() and isinstance(topic, str) and topic:
                gps_interface = topic
            elif 'gimbal' in kind.lower():
                gimbal_interface = str(sensor.get('id') or kind)
        if camera_topic is None:
            raise RuntimeManifestError('manifest camera capability missing')
        vehicles.append({'name': name, 'sysid': sysid, 'telemetry': telemetry,
                         'command': command, 'extra_out': extra_out,
                         'spawn_enu': spawn, 'camera_topic': camera_topic,
                         'gps_interface': gps_interface,
                         'gimbal_interface': gimbal_interface,
                         'type': raw.get('type')})
    if gcs_pose[0] is None:
        raise RuntimeManifestError('manifest GCS pose_enu missing')
    return {'vehicles': vehicles, 'gcs_pose_enu': gcs_pose,
            'source': str(target), 'mission_extent_enu': (data.get('roi') or {}).get('mission_extent_enu'),
            'runtime_manifest': True}


def available(path: str | Path = RUNTIME_MANIFEST_PATH) -> bool:
    return Path(path).is_file()


def load_fleet(path: str | Path = RUNTIME_MANIFEST_PATH) -> dict:
    """Use the runtime manifest when present; otherwise offline approved fleet."""
    if available(path):
        return load_runtime_manifest(path)
    import r1_manifest_adapter as adapter
    fleet = adapter.build_manifest()
    fleet['runtime_manifest'] = False
    fleet['gcs_pose_enu'] = (0.0, 0.0)
    for vehicle in fleet['vehicles']:
        vehicle['spawn_enu'] = (0.0, 0.0, 0.0)
        vehicle['extra_out'] = [vehicle['command']]
        vehicle['camera_topic'] = None
        vehicle['gps_interface'] = 'MAVLINK_GPS_RAW_INT'
        vehicle['gimbal_interface'] = None
    return fleet
