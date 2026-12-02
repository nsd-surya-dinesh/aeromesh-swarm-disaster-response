#!/usr/bin/env python3
"""SS-owned observation -> ``r1_plan['detections']`` bridge.

DEFAULT DISABLED and FAIL CLOSED. This module never invents coordinates.

It only translates observation records that ALREADY carry genuine ENU
coordinates from a trusted producer (``enu`` + ``enu_source``). It rejects:
missing/duplicate/malformed observations, replayed journals (session/run id
mismatch or capture wall time outside the current run window), records without
verified ENU, and any count that does not match the plan's POI count.

It is a verifier/translator only. It does NOT convert UAV GPS into ROI
coordinates (that would fabricate an ROI position), does NOT read organizer
ground truth, does NOT send commands, does NOT write evidence, and does NOT
weaken ``DetectionDerivedTruth.from_detections`` or ``validate_genuine``.

Runtime authenticity is NOT asserted by this module: a successful build means
the input records passed structural/evidence checks, not that a mission ran.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPTIN_ENV = 'SS_OBSERVATION_PLAN_BRIDGE_ENABLED'
# Only these ENU provenance labels are accepted by default. A caller may pass a
# narrower or different allowlist, but must supply it explicitly.
DEFAULT_ENU_SOURCES = ('VERIFIED_GEOMETRIC_PROJECTION',)
FORBIDDEN_ENU_SOURCES = frozenset({
    'UAV_GPS', 'GPS_UAV_POSITION', 'GROUND_TRUTH', 'GROUND_TRUTH_FILE',
    'PLACEHOLDER', 'TEST_ONLY', 'SYNTHETIC', 'FABRICATED', '',
})
CLASSIFICATION = 'VALIDATED_OBSERVATION_DERIVED_NOT_RUNTIME_ATTESTED'


class BridgeError(RuntimeError):
    pass


def bridge_requested() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _read_journal(path: Path) -> tuple[list[dict], str]:
    journal = Path(path)
    if not journal.is_file():
        raise BridgeError('observation journal unavailable')
    raw = journal.read_bytes()
    records: list[dict] = []
    for line in raw.decode('utf-8').splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError) as exc:
            raise BridgeError(f'journal line not JSON: {exc}') from exc
        if not isinstance(item, dict):
            raise BridgeError('journal record not an object')
        records.append(item)
    if not records:
        raise BridgeError('observation journal empty')
    return records, hashlib.sha256(raw).hexdigest()


def _window(now_wall: float, window_s: float) -> tuple[float, float]:
    if not _finite(now_wall) or not _finite(window_s) or window_s <= 0:
        raise BridgeError('invalid run window')
    return float(now_wall) - float(window_s), float(now_wall) + 60.0


def _enu_from_record(ev: dict, allowed: tuple[str, ...]) -> list[float]:
    """Return verified ENU; never derive a coordinate from GPS or pixels."""
    enu = ev.get('enu')
    if (not isinstance(enu, (list, tuple)) or len(enu) < 2
            or not all(_finite(v) for v in enu[:2])):
        raise BridgeError('detection ENU missing or invalid (no coordinate invented)')
    x, y = float(enu[0]), float(enu[1])
    if (x, y) == (0.0, 0.0) and float(ev.get('simulation_time_s', 0.0)) == 0.0:
        raise BridgeError('placeholder detection ENU rejected')
    source = ev.get('enu_source')
    if not isinstance(source, str) or source not in allowed:
        raise BridgeError('ENU provenance not in allowlist')
    if source.lower() in {s.lower() for s in FORBIDDEN_ENU_SOURCES}:
        raise BridgeError('ENU provenance forbidden')
    return [x, y]


def build_detections(journal: Path, *, poi_count: int, run_id: str,
                     now_wall: float | None = None, window_s: float = 1200.0,
                     allowed_enu_sources: tuple[str, ...] = DEFAULT_ENU_SOURCES) -> dict:
    """Build plan detections strictly from genuine, ENU-bearing observations.

    ``run_id`` must equal every record's ``session_id``; ``now_wall`` and
    ``window_s`` bind the journal to the current run's wall-clock window. A
    preserved historical journal therefore cannot be replayed into a new plan.
    """
    if not bridge_requested():
        raise BridgeError('observation plan bridge opt-in required')
    if not isinstance(run_id, str) or not run_id:
        raise BridgeError('run_id required for replay binding')
    try:
        count = int(poi_count)
    except (TypeError, ValueError) as exc:
        raise BridgeError('invalid poi_count') from exc
    if count <= 0:
        raise BridgeError('invalid poi_count')
    if not isinstance(allowed_enu_sources, (tuple, list)) or not allowed_enu_sources:
        raise BridgeError('ENU source allowlist required')
    allowed = tuple(str(s) for s in allowed_enu_sources)

    # Imported lazily so importing this module never mutates mission globals.
    import mission_core

    records, journal_sha = _read_journal(journal)
    if not isinstance(now_wall, (int, float)):
        now_wall = datetime.now(timezone.utc).timestamp()
    low, high = _window(float(now_wall), float(window_s))

    # Identity/activation maps are derived from the observations themselves,
    # never from organizer ground truth.
    activation: dict[int, float] = {}
    aruco_to_roi: dict[int, str] = {}
    identity_rejections: list[dict] = []
    valid_sim_times: list[float] = []
    for ev in records:
        try:
            aruco = int(ev.get('aruco_id', -1))
            sim_t = float(ev.get('simulation_time_s'))
        except (TypeError, ValueError):
            identity_rejections.append({'event_id': ev.get('event_id'),
                                       'reason': 'invalid_observation_identity_or_time'})
            continue
        if not math.isfinite(sim_t) or sim_t < 0:
            identity_rejections.append({'event_id': ev.get('event_id'),
                                       'reason': 'invalid_observation_time'})
            continue
        roi = ev.get('roi_id')
        if not isinstance(roi, str) or not roi:
            identity_rejections.append({'event_id': ev.get('event_id'),
                                       'reason': 'observation_roi_id_missing'})
            continue
        if aruco in aruco_to_roi and aruco_to_roi[aruco] != roi:
            identity_rejections.append({'event_id': ev.get('event_id'),
                                       'reason': 'conflicting_aruco_roi_mapping'})
            continue
        activation[aruco] = min(sim_t, activation.get(aruco, sim_t))
        aruco_to_roi[aruco] = roi
        valid_sim_times.append(sim_t)

    if not valid_sim_times:
        raise BridgeError('no well-formed observations in journal')
    sim_now = max(valid_sim_times)
    sim_span = sim_now - min(valid_sim_times)
    # Plan construction, not live consumption: the evidence-age guard covers the
    # whole journal span; freshness of live events stays in mission_core/pipeline.
    age_guard = max(sim_span + 1.0, 1.0)

    seen_events: set[str] = set()
    seen_sha: set[str] = set()
    best: dict[tuple[int, str], dict] = {}
    rejections: list[dict] = list(identity_rejections)
    accepted = 0

    for ev in records:
        eid = ev.get('event_id')
        if not isinstance(eid, str) or not eid or eid in seen_events:
            rejections.append({'event_id': eid, 'reason': 'duplicate_or_missing_event_id'})
            continue
        if ev.get('session_id') != run_id:
            rejections.append({'event_id': eid, 'reason': 'session_run_id_mismatch'})
            continue
        try:
            wall = float(ev.get('capture_wall_time'))
        except (TypeError, ValueError):
            rejections.append({'event_id': eid, 'reason': 'invalid_capture_wall_time'})
            continue
        if not math.isfinite(wall) or not (low <= wall <= high):
            rejections.append({'event_id': eid, 'reason': 'outside_current_run_window'})
            continue
        sha = ev.get('raw_observation_sha256')
        if not isinstance(sha, str) or len(sha) != 64 or sha in seen_sha:
            rejections.append({'event_id': eid, 'reason': 'duplicate_or_invalid_sha256'})
            continue
        image = ev.get('original_image')
        image_size = None
        if isinstance(image, dict) and isinstance(image.get('width'), int) and isinstance(image.get('height'), int):
            image_size = (image['width'], image['height'])
        valid, reason = mission_core.validate_observation(
            ev, activation, sim_now=sim_now, max_observation_age_s=age_guard,
            aruco_to_roi=aruco_to_roi, require_gps=True, require_corners=True,
            image_size=image_size, strict_evidence=True)
        if not valid:
            rejections.append({'event_id': eid, 'reason': reason or 'validation_rejected'})
            continue
        try:
            enu = _enu_from_record(ev, allowed)
        except BridgeError as exc:
            rejections.append({'event_id': eid, 'reason': str(exc)})
            continue
        seen_events.add(eid)
        seen_sha.add(sha)
        accepted += 1
        aruco = int(ev['aruco_id'])
        key = (aruco, str(ev['roi_id']))
        candidate = {
            'id': str(ev['roi_id']),
            'roi_id': str(ev['roi_id']),
            'enu': enu,
            'appear_s': float(ev['simulation_time_s']),
            'aruco_id': aruco,
            'marker': {'aruco_id': aruco},
            'event_id': eid,
            'raw_observation_sha256': sha,
            'enu_source': ev['enu_source'],
        }
        prior = best.get(key)
        if prior is None or candidate['appear_s'] < prior['appear_s']:
            best[key] = candidate

    if len(best) != count:
        raise BridgeError(
            f'genuine ROI count {len(best)} does not match plan poi_count {count}; '
            'no detection fabricated or duplicated')

    detections = [best[k] for k in sorted(best, key=lambda k: (k[1], k[0]))]
    return {
        'detections': detections,
        'classification': CLASSIFICATION,
        'run_id': run_id,
        'journal_sha256': journal_sha,
        'journal_records': len(records),
        'accepted_events': accepted,
        'rejections': rejections[:50],
        'enu_sources': sorted({d['enu_source'] for d in detections}),
        'ground_truth_read': False,
        'coordinates_invented': False,
    }
