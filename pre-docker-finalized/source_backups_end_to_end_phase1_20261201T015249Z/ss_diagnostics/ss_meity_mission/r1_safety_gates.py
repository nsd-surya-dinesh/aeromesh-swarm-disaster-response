#!/usr/bin/env python3
"""SS-owned offline safety gates (no commands, no network, no runtime).

All thresholds are either cited from approved/organizer sources or are explicit
inputs that must be supplied and independently verified. Nothing is invented
silently and no gate is waived.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

TREE_YAML = Path('/home/surya/pushpak_native/uavsim/worlds/fragments/roi_forest.yaml')
R_SAFE_M = 20.0                 # organizer params.yaml:6 (min inter-UAV distance)
SPAWN_SPACING_M = 6.0           # organizer forest_rescue.yaml:33 (conflict with R_SAFE)
MIN_ALTITUDE_M = 10.0           # G5 approved minimum forest altitude
SEARCH_ALTITUDE_M = 15.0        # G5 approved search altitude
BATTERY_RESERVE = 0.20          # G5 approved reserve
MAX_SORTIE_S = 1080.0           # G5 conservative ceiling (organizer 20 min conflict)
PLANNING_BUDGET_S = 864.0       # G5 approved usable planning budget
SS_TELEMETRY_AGE_S = 5.0        # mission_core.py:35 SS default; G11 approval required

SOURCES = {
 'R_SAFE_M': 'meity_grand_challenge/test/params.yaml:6',
 'SPAWN_SPACING_M': 'uavsim/scenarios/forest_rescue.yaml:33',
 'MIN_ALTITUDE_M': 'G5 (v4/v5 register)',
 'SEARCH_ALTITUDE_M': 'G5 (v4/v5 register)',
 'BATTERY_RESERVE': 'G5 (v4/v5 register)',
 'MAX_SORTIE_S': 'G5 (v4/v5 register)',
 'PLANNING_BUDGET_S': 'G5 (v4/v5 register)',
 'SS_TELEMETRY_AGE_S': 'mission_core.py:35 (SS default; G11 approval required)',
}


class SafetyGateError(ValueError):
    pass


def _distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def load_tree_positions(path: str | Path = TREE_YAML) -> list[tuple[float, float]]:
    """Read-only parse of protected forest metadata tree trunk coordinates."""
    target = Path(path)
    if not target.is_file():
        raise SafetyGateError('forest metadata unavailable')
    trees = []
    for line in target.read_text(encoding='utf-8').splitlines():
        match = re.match(r'^\s*-\s*\[\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\]\s*$', line)
        if match:
            trees.append((float(match.group(1)), float(match.group(2))))
    if not trees:
        raise SafetyGateError('no tree positions parsed')
    return trees


def tree_clearance(waypoints: list[tuple[float, float]], *, trees: list[tuple[float, float]],
                   clearance_m: float | None) -> dict:
    """Fail closed until a positive, independently verified clearance is supplied."""
    if clearance_m is None or not math.isfinite(float(clearance_m)) or float(clearance_m) <= 0:
        raise SafetyGateError('tree clearance threshold not supplied or invalid')
    violations = []
    minimum = None
    for index, point in enumerate(waypoints):
        nearest = min((_distance(point, tree) for tree in trees), default=float('inf'))
        minimum = nearest if minimum is None else min(minimum, nearest)
        if nearest < float(clearance_m):
            violations.append({'waypoint_index': index, 'distance_m': round(nearest, 3)})
    return {'checked': len(waypoints), 'minimum_distance_m': round(minimum, 3),
            'clearance_m': float(clearance_m), 'violations': violations,
            'pass': not violations}


def separation(positions: dict[int, tuple[float, float]],
               r_safe_m: float = R_SAFE_M) -> dict:
    """Pairwise inter-UAV separation against organizer R_SAFE."""
    if not math.isfinite(float(r_safe_m)) or float(r_safe_m) <= 0:
        raise SafetyGateError('separation threshold invalid')
    violations = []
    ids = sorted(int(k) for k in positions)
    for i, first in enumerate(ids):
        for second in ids[i + 1:]:
            d = _distance(positions[first], positions[second])
            if d < float(r_safe_m):
                violations.append({'uavs': [first, second], 'distance_m': round(d, 3)})
    return {'r_safe_m': float(r_safe_m), 'violations': violations, 'pass': not violations}


def separation_with_vertical_layer(
        positions: dict[int, tuple[float, float]],
        altitudes: dict[int, float], *,
        r_safe_m: float = R_SAFE_M,
        vertical_layer_m: float | None) -> dict:
    """Pairwise R_SAFE check with the operator-supplied vertical-layer exemption.

    A pair closer than R_SAFE horizontally is accepted only when its vertical
    separation is at least vertical_layer_m, the same explicitly supplied layer
    used by takeoff_clearance(). No layer is invented when none is supplied.
    """
    if vertical_layer_m is None or not math.isfinite(float(vertical_layer_m)) \
            or float(vertical_layer_m) <= 0:
        raise SafetyGateError('vertical layer not supplied or invalid')
    violations = []
    ids = sorted(int(k) for k in positions if k in altitudes)
    for i, first in enumerate(ids):
        for second in ids[i + 1:]:
            horizontal = _distance(positions[first], positions[second])
            vertical = abs(float(altitudes[first]) - float(altitudes[second]))
            if horizontal < float(r_safe_m) and vertical < float(vertical_layer_m):
                violations.append({'uavs': [first, second],
                                   'distance_m': round(horizontal, 3),
                                   'vertical_m': round(vertical, 3)})
    return {'r_safe_m': float(r_safe_m),
            'vertical_layer_m': float(vertical_layer_m),
            'violations': violations, 'pass': not violations}


def takeoff_clearance(positions: dict[int, tuple[float, float, float]], *,
                      candidate: int, vertical_layer_m: float | None,
                      r_safe_m: float = R_SAFE_M) -> dict:
    """Staggered takeoff strategy for 6 m pads vs R_SAFE=20 m.

    Candidate may lift only when horizontally separated by R_SAFE from every
    active UAV, or vertically separated by an explicitly supplied layer.
    The layer is not invented: it must come from the operator-approved plan.
    """
    cand = tuple(float(v) for v in positions.get(int(candidate), ()))
    if len(cand) != 3:
        raise SafetyGateError('candidate pose missing')
    # z == 0 is a pad-held candidate awaiting takeoff clearance, not in flight.
    if cand[2] < 0 or (0 < cand[2] < MIN_ALTITUDE_M):
        raise SafetyGateError('candidate below approved minimum altitude')
    if vertical_layer_m is not None:
        if not math.isfinite(float(vertical_layer_m)) or float(vertical_layer_m) <= 0:
            raise SafetyGateError('vertical layer invalid')
    holds = []
    for sysid, pose in sorted(positions.items()):
        if int(sysid) == int(candidate):
            continue
        other = tuple(float(v) for v in pose)
        if len(other) != 3:
            raise SafetyGateError('active pose malformed')
        horizontal = _distance(cand[:2], other[:2])
        vertical = abs(cand[2] - other[2])
        if horizontal < float(r_safe_m) and not (
                vertical_layer_m is not None and vertical >= float(vertical_layer_m)):
            holds.append({'vs_sysid': int(sysid), 'horizontal_m': round(horizontal, 3),
                          'vertical_m': round(vertical, 3)})
    return {'candidate': int(candidate), 'decision': 'HOLD' if holds else 'CLEAR',
            'r_safe_m': float(r_safe_m),
            'vertical_layer_m': vertical_layer_m,
            'reason': 'SPAWNS_6M_BELOW_R_SAFE_20M' if holds else None,
            'holds': holds}


def stale_telemetry(age_s: float, *, max_age_s: float = SS_TELEMETRY_AGE_S) -> bool:
    if not math.isfinite(float(age_s)) or not math.isfinite(float(max_age_s)):
        raise SafetyGateError('telemetry age invalid')
    return float(age_s) > float(max_age_s)


def link_loss_failsafe(*, age_s: float, owner: str | None,
                       max_age_s: float = SS_TELEMETRY_AGE_S) -> dict:
    """Fail closed; an unowned failsafe is never treated as safe."""
    if not owner or not isinstance(owner, str):
        raise SafetyGateError('link-loss failsafe owner not supplied (G11)')
    stale = stale_telemetry(age_s, max_age_s=max_age_s)
    return {'stale': stale, 'action': 'HOLD_AND_ABORT_IF_STALE' if stale else 'CONTINUE',
            'owner': owner, 'commands_issued': False,
            'threshold_source': SOURCES['SS_TELEMETRY_AGE_S'] if max_age_s == SS_TELEMETRY_AGE_S else 'operator-supplied'}


def emergency_stop(*, reason: str, owner: str | None, sim_time: float,
                   logger: Any = None, engine: Any = None) -> dict:
    """SS-owned abort logic; no MAVLink command is issued."""
    if not reason or not isinstance(reason, str):
        raise SafetyGateError('emergency stop reason missing')
    if not owner or not isinstance(owner, str):
        raise SafetyGateError('emergency stop owner not supplied (G11)')
    record = {'reason': reason, 'owner': owner, 'sim_time': float(sim_time),
              'commands_issued': False, 'rtl_used': False}
    if logger is not None:
        logger.mission_event('abort', time_value=sim_time, note=reason)
        record['mission_logged'] = True
    if engine is not None:
        engine.pause_mission(getattr(engine, '_last_mission_id', '') or '')
        record['engine_paused'] = True
    return record


def battery_return_gate(*, ratio: float, elapsed_s: float,
                        reserve: float = BATTERY_RESERVE,
                        budget_s: float = PLANNING_BUDGET_S) -> dict:
    """G5-approved reserve/budget gate; explicit return only, never RTL."""
    if not math.isfinite(float(ratio)) or not 0 <= float(ratio) <= 1:
        raise SafetyGateError('battery ratio invalid')
    if not math.isfinite(float(budget_s)) or float(budget_s) <= 0:
        raise SafetyGateError('planning budget invalid')
    low = float(ratio) <= float(reserve)
    expired = float(elapsed_s) >= float(budget_s)
    return {'return': low or expired, 'battery_low': low, 'budget_expired': expired,
            'reserve': float(reserve), 'budget_s': float(budget_s),
            'return_method': 'EXPLICIT_MANIFEST_GCS', 'rtl': False}


def landing_verified(evidence: dict | None) -> dict:
    """Independent landing proof only; ACK or RTL assumption is insufficient."""
    if not isinstance(evidence, dict) or evidence.get('source') != 'INDEPENDENT':
        return {'landing_verified': False, 'reason': 'NO_INDEPENDENT_LANDING_EVIDENCE'}
    if bool(evidence.get('rtl_used', False)):
        return {'landing_verified': False, 'reason': 'RTL_PROHIBITED', 'rtl': True,
                'source': 'INDEPENDENT'}
    at_pad = bool(evidence.get('at_pad'))
    return {'landing_verified': at_pad, 'reason': None if at_pad else 'NOT_AT_PAD',
            'rtl': False, 'source': 'INDEPENDENT'}
