#!/usr/bin/env python3
"""SS-owned PRE-RUN manifest template generator — fail closed, no runtime claim.

This module produces a deterministic *template* from genuine static sources:
organizer DRONES names, G4-approved localhost endpoints, official spawn pads,
camera topic pattern and official scenario/world hashes. Runtime-only fields
are explicitly PENDING and MUST NOT be treated as genuine runtime evidence.
No simulation is launched; no physical endpoint is opened.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path('/home/surya/pushpak_native')
SCENARIO = ROOT / 'uavsim/scenarios/forest_rescue.yaml'
WORLD = ROOT / 'uavsim/build/worlds/rescue.sdf'
CLASSIFICATION = 'PRE_RUN_TEMPLATE_NOT_RUNTIME_EVIDENCE'
PENDING = 'PENDING_RUNTIME_CONFIRMATION'
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')


class PreRunManifestError(RuntimeError):
    pass


def _sha(path: Path) -> str:
    if not path.is_file():
        raise PreRunManifestError('manifest source unavailable: ' + path.name)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PreRunManifestError('run_id missing')
    if any(p in value.upper() for p in PLACEHOLDERS):
        raise PreRunManifestError('run_id is a placeholder')
    return value


def build_template(run_id: str) -> dict:
    """Build a deterministic pre-run manifest template from genuine sources."""
    run = _run_id(run_id)
    import r1_manifest_adapter as adapter
    import r1_local_sitl_activation as activation

    static = adapter.build_manifest()
    vehicles: list[dict[str, Any]] = []
    for entry in static['vehicles']:
        sysid = int(entry['sysid'])
        spawn = activation.EXPECTED_PADS[sysid - 1]
        vehicles.append({
            'name': entry['name'], 'sysid': sysid,
            'endpoints': {
                'mavlink': entry['telemetry'],
                'extra_out': [entry['command']],
            },
            'spawn': {'enu': [float(v) for v in spawn]},
            'capabilities': {
                'sensors': [
                    {'kind': 'camera.rgb', 'id': 'gimbal_cam',
                     'ros': {'topic': '/%s/gimbal_cam/image_raw' % entry['name']}},
                    {'kind': 'gps', 'id': 'mavlink_gps_raw_int',
                     'ros': {'topic': None}},
                ]
            },
            'heartbeat_confirmed': PENDING,
            'camera_published': PENDING,
        })
    doc = {
        'classification': CLASSIFICATION,
        'run_id': run,
        'runtime_manifest': False,
        'manifest_class': 'PRE_RUN_TEMPLATE',
        'scenario': {'path': str(SCENARIO), 'sha256': _sha(SCENARIO)},
        'world': {'path': str(WORLD), 'sha256': _sha(WORLD)},
        'gcs': {'pose_enu': [-615.0, 0.0], 'endpoint': '127.0.0.1:15000'},
        'vehicles': vehicles,
        'source_hashes': {
            'r1_manifest_adapter.py': _sha(
                Path(__file__).resolve().parent / 'r1_manifest_adapter.py'),
            'r1_local_sitl_activation.py': _sha(
                Path(__file__).resolve().parent / 'r1_local_sitl_activation.py'),
        },
        'pending_runtime_fields': [
            'heartbeat_confirmed', 'camera_published', 'gcs_receipt',
            'ended_utc', 'archive_sha256',
        ],
        'ground_truth_read': False,
        'physical_mavlink': {'enabled': False, 'command_enable': False,
                             'dry_run': True},
    }
    return doc


def validate_template(doc: dict) -> dict:
    """Validate template structure and guarantee no runtime claim is made."""
    if not isinstance(doc, dict) or doc.get('classification') != CLASSIFICATION:
        raise PreRunManifestError('not a pre-run template')
    if doc.get('runtime_manifest') is not False:
        raise PreRunManifestError('template must not claim runtime manifest')
    vehicles = doc.get('vehicles')
    if not isinstance(vehicles, list) or len(vehicles) != 4:
        raise PreRunManifestError('template requires four vehicles')
    sysids = sorted(int(v['sysid']) for v in vehicles)
    if sysids != [1, 2, 3, 4]:
        raise PreRunManifestError('template SYSIDs must be 1-4')
    for v in vehicles:
        if v.get('heartbeat_confirmed') != PENDING or v.get('camera_published') != PENDING:
            raise PreRunManifestError('runtime fields must remain pending')
        endpoints = (v.get('endpoints') or {}).get('extra_out') or []
        for value in [(v.get('endpoints') or {}).get('mavlink')] + endpoints:
            if not re.fullmatch(r'127\.0\.0\.1:\d+', str(value)):
                raise PreRunManifestError('non-loopback endpoint in template')
    if doc.get('ground_truth_read') is not False:
        raise PreRunManifestError('ground truth isolation violated')
    return {'status': 'PRE_RUN_TEMPLATE_VALID', 'vehicles': 4,
            'runtime_claim': False, 'ground_truth_read': False}


FINAL_CLASSIFICATION = 'FINALIZED_FROM_GENUINE_RUNTIME_MANIFEST'


def finalize_from_runtime(template: dict, runtime_manifest_path: str | Path) -> dict:
    """Finalize a template ONLY from a genuine verified runtime manifest.

    No runtime timestamp, heartbeat, mission result or archive hash is invented.
    Missing genuine fields remain PENDING. This is a contract/finalization path,
    not a claim that a mission has run.
    """
    if not isinstance(template, dict) or template.get('classification') != CLASSIFICATION:
        raise PreRunManifestError('finalization requires a pre-run template')
    import r1_runtime_manifest as rm
    target = Path(runtime_manifest_path)
    if not target.is_file():
        raise PreRunManifestError('genuine runtime manifest unavailable')
    source_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    fleet = rm.load_runtime_manifest(target)
    if not fleet.get('runtime_manifest') or len(fleet.get('vehicles', [])) != 4:
        raise PreRunManifestError('runtime manifest contract invalid')
    result = dict(template)
    result['classification'] = FINAL_CLASSIFICATION
    result['manifest_class'] = 'FINALIZED_RUNTIME_MANIFEST'
    result['runtime_manifest'] = True
    result['runtime_source'] = str(target)
    result['runtime_source_sha256'] = source_sha
    result['vehicles'] = [
        {'name': v['name'], 'sysid': v['sysid'], 'telemetry': v['telemetry'],
         'command': v['command'], 'extra_out': v['extra_out'],
         'spawn_enu': list(v['spawn_enu']), 'camera_topic': v['camera_topic'],
         'gps_interface': v['gps_interface'], 'gimbal_interface': v['gimbal_interface'],
         'heartbeat_confirmed': 'VERIFIED_FROM_MANIFEST'}
        for v in fleet['vehicles']
    ]
    result['gcs_pose_enu'] = list(fleet['gcs_pose_enu'])
    result['mission_completed'] = PENDING
    result['archive_sha256'] = PENDING
    result['ended_utc'] = PENDING
    return result


def validate_finalized(doc: dict) -> dict:
    if doc.get('classification') != FINAL_CLASSIFICATION:
        raise PreRunManifestError('not a finalized runtime manifest')
    if not isinstance(doc.get('runtime_source_sha256'), str) or len(
            doc['runtime_source_sha256']) != 64:
        raise PreRunManifestError('runtime source hash invalid')
    if doc.get('mission_completed') != PENDING or doc.get('ended_utc') != PENDING:
        raise PreRunManifestError('mission outcome must remain pending')
    if len(doc.get('vehicles', [])) != 4:
        raise PreRunManifestError('finalized manifest requires four vehicles')
    return {'status': 'FINALIZED_MANIFEST_CONTRACT_VALID',
            'mission_completed': PENDING, 'runtime_claim': 'MANIFEST_ONLY'}


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--output')
    args = ap.parse_args()
    template = build_template(args.run_id)
    validate_template(template)
    payload = json.dumps(template, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(payload + '\n', encoding='utf-8')
    else:
        print(payload)
