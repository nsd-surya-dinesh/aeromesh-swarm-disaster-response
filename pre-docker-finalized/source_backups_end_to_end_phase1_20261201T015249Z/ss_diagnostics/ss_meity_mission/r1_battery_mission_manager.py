#!/usr/bin/env python3
"""SS-owned battery-aware mission allocation and return-home manager (default-disabled).

Uses genuine P0 battery telemetry, operator-supplied power-model evidence,
existing resilience/geometry feasibility calculations and the command safety
gate. No battery telemetry, endurance model or return evidence is fabricated.
"""
from __future__ import annotations

import math
import os
from typing import Any

import resilience
import ss_world_geometry as wg
import r1_meity_config as meity
import r1_terrain_provider as terrain_provider

OPTIN_ENV = 'SS_BATTERY_MISSION_MANAGER_ENABLED'
UNAVAILABLE = 'BATTERY_INPUT_UNAVAILABLE'
CLASSIFICATION = 'SS_BATTERY_AWARE_MISSION_ALLOCATION'
GT_MARKERS = ('ground_truth', 'groundtruth', 'gt_', 'true_', 'organizer_truth')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
CLIMB_RATE_MS = 2.0


class BatteryManagerError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise BatteryManagerError('invalid ' + label) from exc
    if not math.isfinite(out):
        raise BatteryManagerError('invalid ' + label)
    return out


def _reject_gt(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise BatteryManagerError('battery evidence nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            if any(m in str(key).lower() for m in GT_MARKERS):
                raise BatteryManagerError('ground-truth input rejected: ' + str(key))
            _reject_gt(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_gt(item, depth + 1)
    elif isinstance(obj, str) and any(m in obj.lower() for m in GT_MARKERS):
        raise BatteryManagerError('ground-truth input rejected')


class BatteryMissionManager:
    """Battery eligibility, return-home coordination and relay exclusion."""

    def __init__(self, *, manifest: dict, geometry: wg.WorldGeometry,
                 battery_records: dict[int, tuple[float, float]],
                 power_model: dict[int, dict], now_wall: float,
                 reserve_ratio: float | None = None,
                 battery_max_age_s: float = 5.0,
                 provider: Any | None = None):
        if not enabled():
            raise BatteryManagerError('battery mission manager disabled')
        for doc in (manifest, battery_records, power_model):
            _reject_gt(doc)
        if not isinstance(manifest, dict) or not manifest.get('runtime_manifest'):
            raise BatteryManagerError('validated runtime manifest required')
        self.manifest = manifest
        self.geometry = geometry
        self.battery = {int(k): v for k, v in battery_records.items()}
        self.power_model = {int(k): dict(v) for k, v in power_model.items()}
        self.now_wall = _finite(now_wall, 'now_wall')
        self.reserve_ratio = _finite(
            meity.BATTERY_RESERVE if reserve_ratio is None else reserve_ratio, 'reserve')
        if not 0.0 <= self.reserve_ratio < 1.0:
            raise BatteryManagerError('battery reserve invalid')
        self.reserve_source = 'SS_G5_CONFIGURED_NOT_SIGNED'
        self.battery_max_age_s = _finite(battery_max_age_s, 'battery max age')
        self.provider = provider
        self.return_home: set[int] = set()
        self.assignments: list[dict] = []

    def _battery(self, sysid: int) -> dict:
        item = self.battery.get(int(sysid))
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise BatteryManagerError('battery telemetry missing for sysid %d' % sysid)
        ratio, stamp = item
        verdict = resilience.validate_battery(
            ratio, timestamp=stamp, now=self.now_wall, max_age_s=self.battery_max_age_s)
        if not verdict['valid']:
            raise BatteryManagerError('stale or invalid battery evidence: ' + verdict['reason'])
        return verdict

    def _power(self, sysid: int) -> dict:
        model = self.power_model.get(int(sysid))
        if not isinstance(model, dict):
            raise BatteryManagerError('operator power model missing for sysid %d' % sysid)
        for key in ('voltage', 'current_a', 'capacity_wh', 'source'):
            value = model.get(key)
            if value is None or (isinstance(value, str) and value.upper() in PLACEHOLDERS):
                raise BatteryManagerError('power model field missing: ' + key)
        return model

    def assess(self, sysid: int, *, mission_elapsed_s: float,
               target_xy: tuple[float, float], route_distance_m: float,
               current_altitude_m: float = 15.0,
               now_wall: float | None = None) -> dict:
        now = self.now_wall if now_wall is None else _finite(now_wall, 'now_wall')
        battery = self._battery(sysid)
        model = self._power(sysid)
        tx, ty = _finite(target_xy[0], 'target x'), _finite(target_xy[1], 'target y')
        if not self.geometry.contains(tx, ty):
            raise BatteryManagerError('target outside mission boundary')
        terrain_z = 0.0
        if self.provider is not None:
            sample = self.provider.sample(tx, ty, now)
            terrain_z = _finite(sample.get('z'), 'terrain elevation')
        climb_m = max(0.0, terrain_z + meity.SEARCH_ALTITUDE_M
                      - float(current_altitude_m))
        climb_s = climb_m / CLIMB_RATE_MS
        route_s = _finite(route_distance_m, 'route distance') / meity.MAX_SPEED_MS
        home = self.geometry.return_feasible(
            (tx, ty),
            remaining_time_s=float(meity.CONSERVATIVE_FLIGHT_CAP_S),
            speed_ms=meity.MAX_SPEED_MS, reserve_fraction=self.reserve_ratio)
        assessment = resilience.assess_mission_battery(
            battery['ratio'], _finite(model['voltage'], 'voltage'),
            _finite(model['current_a'], 'current_a'),
            _finite(model['capacity_wh'], 'capacity_wh'),
            mission_elapsed_s=_finite(mission_elapsed_s, 'mission elapsed') + route_s + climb_s,
            distance_to_home_m=home['distance_m'], speed_ms=meity.MAX_SPEED_MS,
            reserve_ratio=self.reserve_ratio, reserve_source=self.reserve_source)
        endurance = assessment.get('endurance', {})
        if endurance.get('status') != 'ESTIMATED':
            raise BatteryManagerError('battery evidence invalid: '
                                      + str(endurance.get('reason', 'ENDURANCE_UNKNOWN')))
        remaining = endurance.get('operational_endurance_s')
        eligible = bool(assessment.get('can_complete_and_return') and home['feasible']
                        and remaining is not None and remaining > home['required_time_s'])
        return {'status': 'ASSESSED', 'sysid': int(sysid), 'eligible': eligible,
                'assessment': assessment, 'home': home, 'terrain_z_m': terrain_z,
                'climb_m': climb_m, 'remaining_time_s': remaining,
                'ground_truth_read': False, 'commands_issued': False}

    def trigger_return_home(self, sysid: int, cmd: Any, *, target_xy: tuple[float, float],
                            mission_elapsed_s: float, route_distance_m: float = 0.0) -> dict:
        """Authorize return-home only with genuine remaining-time evidence."""
        result = self.assess(sysid, mission_elapsed_s=mission_elapsed_s,
                             target_xy=target_xy, route_distance_m=route_distance_m)
        if not result['eligible'] and result['home']['feasible'] is False:
            raise BatteryManagerError('return-home infeasible')
        self.return_home.add(int(sysid))
        if hasattr(cmd, 'set_remaining_time_s') and result['remaining_time_s'] is not None:
            cmd.set_remaining_time_s(float(result['remaining_time_s']))
        return {'status': 'RETURN_HOME_AUTHORIZED', 'sysid': int(sysid),
                'result': result, 'commands_issued': False}

    def relay_exclusions(self) -> set[int]:
        return set(self.return_home)

    def replacement_for(self, failed_sysid: int, tasks: dict[int, Any]) -> dict[int, int]:
        """Reassign tasks to eligible UAVs without altering task payloads."""
        replacement = {}
        for task_id, uav_id in tasks.items():
            if int(uav_id) != int(failed_sysid):
                continue
            candidates = [sid for sid in sorted(self.power_model)
                          if sid != int(failed_sysid) and sid not in self.return_home]
            if not candidates:
                raise BatteryManagerError('no eligible replacement UAV')
            replacement[int(task_id)] = candidates[0]
        if replacement:
            self.assignments.append({'failed_sysid': int(failed_sysid),
                                     'replacements': dict(replacement),
                                     'commands_issued': False})
        return replacement
