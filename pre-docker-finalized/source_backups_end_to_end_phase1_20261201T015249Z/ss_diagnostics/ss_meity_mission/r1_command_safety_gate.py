#!/usr/bin/env python3
"""Runtime command-intent safety gate (additive, offline safe).

Every command intent is authorised here before delegation to the existing,
unchanged fail-closed `sim_command_bridge`. This module sends no MAVLink
command itself and does not modify world, scenario, configuration or opt-ins.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import sim_command_bridge as bridge
import ss_world_geometry as wg
import r1_meity_config as meity

CLASSIFICATION = 'SS_COMMAND_SAFETY_GATE'
COMMAND_KINDS = ('navigate_enu', 'set_velocity_enu', 'takeoff', 'arm', 'land',
                 'return_to_simulation_home', 'set_guided', 'set_gimbal_nadir')


class CommandSafetyError(RuntimeError):
    pass


def official_geometry(*, organizer_fragment: str | Path | None = None) -> wg.WorldGeometry:
    """Build the official baseline geometry from SS-owned source, never ground truth."""
    geometry = wg.WorldGeometry()
    if organizer_fragment is not None:
        verdict = wg.validate_before_mission_start(
            geometry, organizer_fragment=organizer_fragment)
        if verdict['status'] != 'PASS':
            raise CommandSafetyError('official geometry validation failed')
    return geometry


class GuardedCommandBridge:
    """Wrapper enforcing all safety gates before the unchanged bridge sends."""

    def __init__(self, delegate: Any, *, fleet: dict, safety_config: Any,
                 geometry: wg.WorldGeometry | None = None,
                 organizer_fragment: str | Path | None = None,
                 climb_verified: bool = False):
        if delegate is None or not hasattr(delegate, 'navigate_enu'):
            raise CommandSafetyError('command bridge delegate missing')
        if not isinstance(fleet, dict) or not fleet.get('runtime_manifest'):
            raise CommandSafetyError('validated runtime manifest required')
        if safety_config is None:
            raise CommandSafetyError('safety configuration required')
        try:
            safety_config.validate()
        except Exception as exc:
            raise CommandSafetyError('safety configuration invalid: ' + type(exc).__name__) from exc
        self.delegate = delegate
        self.fleet = fleet
        self.safety = safety_config
        self.geometry = geometry or official_geometry(
            organizer_fragment=organizer_fragment)
        self.climb_verified = climb_verified
        self.climb_feasible = True  # terrain/climb facts installed only by genuine context
        self.terrain_z: float | None = None
        self.remaining_time_s = 0.0  # genuine remaining endurance must be supplied
        self.vehicle = bridge.manifest_vehicle(fleet, int(delegate.sysid))
        self.sysid = int(delegate.sysid)
        self.decisions: list[dict] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.delegate, name)

    def set_climb_verified(self, verified: bool) -> None:
        """Mark genuine verified climb from the existing climb gate (not a claim)."""
        if verified is not True:
            self.climb_verified = False
        else:
            self.climb_verified = True

    def set_remaining_time_s(self, seconds: float) -> None:
        """Install genuine remaining-endurance evidence for return-home checks."""
        try:
            value = float(seconds)
        except (TypeError, ValueError) as exc:
            raise CommandSafetyError('invalid remaining endurance') from exc
        if not math.isfinite(value) or value < 0:
            raise CommandSafetyError('invalid remaining endurance')
        self.remaining_time_s = value

    def set_terrain_height(self, z_m: float) -> None:
        """Install approved terrain elevation for terrain-relative altitude checks."""
        try:
            value = float(z_m)
        except (TypeError, ValueError) as exc:
            raise CommandSafetyError('invalid terrain elevation') from exc
        if not math.isfinite(value):
            raise CommandSafetyError('invalid terrain elevation')
        self.terrain_z = value

    def set_climb_feasible(self, feasible: bool) -> None:
        """Install genuine terrain-aware climb feasibility."""
        if feasible is not True:
            self.climb_feasible = False
        else:
            self.climb_feasible = True

    def _record(self, kind: str, verdict: dict) -> dict:
        row = {'classification': CLASSIFICATION, 'command': kind,
               'sysid': self.sysid, 'authorized': verdict['authorized'],
               'reason': verdict['reason'], 'physical_safety': dict(bridge.PHYSICAL_SAFETY)}
        self.decisions.append(row)
        return row

    def _authorize(self, kind: str, *, x: float | None = None, y: float | None = None,
                   altitude_m: float | None = None, speed_ms: float | None = None,
                   others: dict | None = None, battery_ratio: float | None = None,
                   telemetry_age_s: float | None = None,
                   altitudes: dict | None = None,
                   vertical_layer_m: float | None = None,
                   velocity: tuple[float, float, float] | None = None,
                   return_position: tuple[float, float] | None = None,
                   remaining_time_s: float | None = None) -> dict:
        reason = None
        # The bridge itself enforces SIM_COMMAND_ENABLED / simulate at construction;
        # the gate validates that the physical path remains fail-closed at call time.
        if bridge.PHYSICAL_SAFETY != {'enabled': False, 'command_enable': False,
                                      'dry_run': True}:
            reason = 'physical command path not fail-closed simulation-only'
        if reason is None and self.sysid != int(self.vehicle.get('sysid', -1)):
            reason = 'SYSID not owned by validated manifest'
        if reason is None and kind not in COMMAND_KINDS:
            reason = 'unsupported command intent'
        if reason is None and telemetry_age_s is not None:
            try:
                age = float(telemetry_age_s)
            except (TypeError, ValueError):
                reason = 'invalid telemetry timestamp'
            else:
                if not math.isfinite(age) or age < 0 or age > float(self.safety.telemetry_age_s):
                    reason = 'stale or invalid telemetry'
        if reason is None and battery_ratio is not None:
            try:
                ratio = float(battery_ratio)
            except (TypeError, ValueError):
                reason = 'invalid battery evidence'
            else:
                if (not math.isfinite(ratio) or ratio <= float(self.safety.battery_reserve)):
                    reason = 'battery reserve violated'
        if reason is None:
            speed = speed_ms
            if velocity is not None:
                speed = math.sqrt(sum(float(v) ** 2 for v in velocity))
            if speed is not None:
                try:
                    value = float(speed)
                except (TypeError, ValueError):
                    reason = 'invalid speed evidence'
                else:
                    if not math.isfinite(value) or not 0 < value <= float(meity.MAX_SPEED_MS):
                        reason = 'speed limit violated'
        if reason is None and x is not None and y is not None:
            if not self.geometry.contains(float(x), float(y)):
                reason = 'geo-fence violation'
        if reason is None and altitude_m is not None:
            try:
                alt = float(altitude_m)
            except (TypeError, ValueError):
                reason = 'invalid altitude evidence'
            else:
                if not (float(meity.MIN_ALTITUDE_M) <= alt <= float(meity.MAX_ALTITUDE_M)):
                    reason = 'altitude limit violated'
                elif self.terrain_z is not None:
                    terrain_relative = alt - float(self.terrain_z)
                    if not (float(meity.MIN_ALTITUDE_M) <= terrain_relative
                            <= float(meity.MAX_ALTITUDE_M)):
                        reason = 'terrain-relative altitude limit violated'
        if reason is None and kind in ('takeoff', 'navigate_enu', 'arm'):
            if self.climb_verified is not True:
                reason = 'verified climb not available'
            elif self.climb_feasible is not True:
                reason = 'terrain-aware climb infeasible'
        if reason is None and x is not None and y is not None and others:
            for sid, other in others.items():
                if int(sid) == self.sysid:
                    continue
                d = math.hypot(float(x) - float(other[0]), float(y) - float(other[1]))
                if d >= float(self.safety.separation_m):
                    continue
                alt_layers = altitudes or {}
                layer = vertical_layer_m or self.safety.vertical_layer_m
                if (altitude_m is not None and int(sid) in alt_layers
                        and abs(float(altitude_m) - float(alt_layers[int(sid)])) >= float(layer)):
                    continue
                reason = 'minimum separation violated'
                break
        if reason is None and return_position is not None:
            verdict = self.geometry.return_feasible(
                (float(return_position[0]), float(return_position[1])),
                float(remaining_time_s) if remaining_time_s is not None
                else float(self.safety.endurance_s) * (1.0 - float(self.safety.battery_reserve)),
                speed_ms=float(meity.MAX_SPEED_MS),
                reserve_fraction=float(self.safety.battery_reserve))
            if not verdict['feasible']:
                reason = 'return-home feasibility failed'
        authorized = reason is None
        return {'authorized': authorized, 'reason': reason}

    def _guard(self, kind: str, **kwargs) -> dict:
        verdict = self._authorize(kind, **kwargs)
        self._record(kind, verdict)
        if not verdict['authorized']:
            raise CommandSafetyError('%s refused: %s' % (kind, verdict['reason']))
        return {'status': 'AUTHORIZED', 'command': kind}

    def navigate_enu(self, x, y, altitude_m, *, speed_ms=10.0, others=None,
                     battery_ratio=None, telemetry_age_s=None, altitudes=None,
                     vertical_layer_m=None) -> dict:
        self._guard('navigate_enu', x=x, y=y, altitude_m=altitude_m,
                    speed_ms=speed_ms, others=others, battery_ratio=battery_ratio,
                    telemetry_age_s=telemetry_age_s, altitudes=altitudes,
                    vertical_layer_m=vertical_layer_m)
        return self.delegate.navigate_enu(
            x, y, altitude_m, speed_ms=speed_ms, others=others,
            battery_ratio=battery_ratio, telemetry_age_s=telemetry_age_s,
            altitudes=altitudes, vertical_layer_m=vertical_layer_m)

    def set_velocity_enu(self, vx, vy, vz=0.0) -> dict:
        self._guard('set_velocity_enu', velocity=(vx, vy, vz))
        return self.delegate.set_velocity_enu(vx, vy, vz)

    def takeoff(self, altitude_m: float) -> dict:
        self._guard('takeoff', altitude_m=altitude_m)
        return self.delegate.takeoff(altitude_m)

    def arm(self) -> dict:
        self._guard('arm')
        return self.delegate.arm()

    def land(self, tolerance_m: float = 2.0) -> dict:
        self._guard('land')
        return self.delegate.land(tolerance_m)

    def return_to_simulation_home(self, altitude_m: float = 15.0) -> dict:
        pos = list(getattr(self.delegate, 'last_position_enu', []) or [])
        if len(pos) < 2:
            raise CommandSafetyError('return-home requires genuine current position')
        self._guard('return_to_simulation_home', x=pos[0], y=pos[1],
                    altitude_m=altitude_m,
                    return_position=(pos[0], pos[1]),
                    remaining_time_s=float(self.remaining_time_s))
        return self.delegate.return_to_simulation_home(altitude_m)

    def set_guided(self) -> dict:
        self._guard('set_guided')
        return self.delegate.set_guided()

    def set_gimbal_nadir(self) -> dict:
        self._guard('set_gimbal_nadir')
        return self.delegate.set_gimbal_nadir()
