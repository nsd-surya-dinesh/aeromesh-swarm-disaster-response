#!/usr/bin/env python3
"""SS-owned manifest-to-endpoint adapter (offline, read-only organizer access).

Names and SYSIDs are read from the organizer manifest file without modifying it.
Endpoints come only from the G4-approved localhost map; organizer 0.0.0.0 values
are never consumed. No connection or command is issued by this module.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

MANIFEST_PATH = Path('/home/surya/pushpak_native/meity_grand_challenge/test/test.py')
# G4-approved map, sourced from ss_meity_r1_authorization_tracking_v4.json.
APPROVED_ENDPOINTS = {
    1: ('127.0.0.1:14650', '127.0.0.1:14651'),
    2: ('127.0.0.1:14660', '127.0.0.1:14661'),
    3: ('127.0.0.1:14670', '127.0.0.1:14671'),
    4: ('127.0.0.1:14680', '127.0.0.1:14681'),
}
LOCALHOST = re.compile(r'^127\.0\.0\.1:(\d+)$')


class ManifestAdapterError(ValueError):
    pass


def read_manifest_names(path: str | Path = MANIFEST_PATH) -> dict[int, str]:
    """Read organizer DRONES names/SYSIDs read-only; ignore organizer endpoints."""
    target = Path(path)
    if not target.is_file():
        raise ManifestAdapterError('organizer manifest unavailable')
    names: dict[int, str] = {}
    current: int | None = None
    for line in target.read_text(encoding='utf-8').splitlines():
        head = re.match(r'^\s*(\d+)\s*:\s*\{', line)
        if head:
            current = int(head.group(1))
            continue
        if current is not None:
            found = re.search(r'"name"\s*:\s*"([^"]+)"', line)
            if found:
                names[current] = found.group(1)
                current = None
    return names


def build_manifest(path: str | Path = MANIFEST_PATH) -> dict:
    names = read_manifest_names(path)
    if set(names) != set(APPROVED_ENDPOINTS):
        raise ManifestAdapterError('manifest SYSIDs do not match approved SYSID map')
    vehicles = []
    seen_names: set[str] = set()
    seen_endpoints: set[str] = set()
    for sysid in sorted(APPROVED_ENDPOINTS):
        name = names[sysid]
        if not name or name in seen_names:
            raise ManifestAdapterError('missing or duplicate manifest vehicle name')
        seen_names.add(name)
        telemetry, command = APPROVED_ENDPOINTS[sysid]
        for endpoint in (telemetry, command):
            match = LOCALHOST.match(endpoint)
            if not match or not (1024 < int(match.group(1)) < 65536):
                raise ManifestAdapterError('non-localhost or invalid approved endpoint')
            if endpoint in seen_endpoints:
                raise ManifestAdapterError('approved endpoint collision')
            seen_endpoints.add(endpoint)
        vehicles.append({'name': name, 'sysid': sysid,
                         'telemetry': telemetry, 'command': command})
    return {'vehicles': vehicles,
            'source': 'organizer DRONES names + G4-approved localhost endpoint map',
            'organizer_endpoints_consumed': False}


def resolve(manifest: dict, sysid: int) -> dict:
    matches = [v for v in manifest.get('vehicles', []) if int(v.get('sysid', -1)) == int(sysid)]
    if len(matches) != 1:
        raise ManifestAdapterError('SYSID missing or ambiguous')
    return dict(matches[0])


def validate_connection(entry: dict) -> dict:
    """Fail-closed validation of a proposed connection (no socket is opened)."""
    if not isinstance(entry, dict):
        raise ManifestAdapterError('connection entry missing')
    sysid = int(entry.get('sysid', -1))
    if sysid not in APPROVED_ENDPOINTS:
        raise ManifestAdapterError('SYSID outside approved map')
    expected = APPROVED_ENDPOINTS[sysid]
    proposed = (entry.get('telemetry'), entry.get('command'))
    for endpoint in proposed:
        if not LOCALHOST.match(endpoint or ''):
            raise ManifestAdapterError('wildcard or non-localhost endpoint rejected')
        if not LOCALHOST.match(endpoint).group(1).isdigit():
            raise ManifestAdapterError('invalid approved endpoint')
    if proposed != expected:
        raise ManifestAdapterError('endpoint pair differs from approved map')
    return {'sysid': sysid, 'telemetry': proposed[0], 'command': proposed[1],
            'validated': True, 'connection_opened': False}
