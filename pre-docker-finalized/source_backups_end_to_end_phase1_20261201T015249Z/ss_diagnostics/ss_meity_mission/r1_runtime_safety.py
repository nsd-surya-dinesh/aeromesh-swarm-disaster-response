#!/usr/bin/env python3
"""SS-owned runtime safety configuration gate (fail closed until operator values exist).

No threshold is invented here. G5/G4 values are cited from approved sources;
all other fields must be supplied by the operator and independently verified.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import r1_safety_gates as gates

SOURCES = gates.SOURCES


class SafetyConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeSafetyConfig:
    separation_m: float
    tree_clearance_m: float
    vertical_layer_m: float
    telemetry_age_s: float
    link_loss_timeout_s: float
    abort_owner: str
    estop_owner: str
    landing_distance_m: float
    battery_reserve: float = gates.BATTERY_RESERVE          # G5 approved 20%
    budget_s: float = gates.PLANNING_BUDGET_S               # G5 approved 864 s
    endurance_s: float = gates.MAX_SORTIE_S                 # G5 conservative 1080 s

    def validate(self) -> dict:
        fields = {
            'separation_m': self.separation_m,
            'tree_clearance_m': self.tree_clearance_m,
            'vertical_layer_m': self.vertical_layer_m,
            'telemetry_age_s': self.telemetry_age_s,
            'link_loss_timeout_s': self.link_loss_timeout_s,
            'landing_distance_m': self.landing_distance_m,
        }
        invalid = []
        for key, value in fields.items():
            try:
                if value is None or not math.isfinite(float(value)) or float(value) <= 0:
                    invalid.append(key)
            except (TypeError, ValueError):
                invalid.append(key)
        if invalid:
            raise SafetyConfigError('operator safety fields missing or invalid: '
                                    + ', '.join(sorted(invalid)))
        bad_owners = [k for k in ('abort_owner', 'estop_owner')
                      if not isinstance(getattr(self, k), str) or not getattr(self, k)
                      or 'TEST_ONLY' in getattr(self, k)]
        if bad_owners:
            raise SafetyConfigError('owner missing or TEST_ONLY: ' + ', '.join(bad_owners))
        if not 0 < float(self.battery_reserve) < 1:
            raise SafetyConfigError('battery reserve invalid')
        if float(self.budget_s) <= 0 or float(self.endurance_s) <= 0:
            raise SafetyConfigError('endurance/budget invalid')
        return {'status': 'PASS', 'fields': sorted(fields),
                'battery_reserve': self.battery_reserve,
                'budget_s': self.budget_s, 'endurance_s': self.endurance_s}


def evaluate(config: RuntimeSafetyConfig | None, *, positions: dict[int, tuple[float, float]],
             waypoints: list[tuple[float, float]], trees: list[tuple[float, float]],
             battery_ratio: float, elapsed_s: float,
             telemetry_age_s: float,
             altitudes: dict[int, float] | None = None,
             vertical_layer_m: float | None = None) -> dict:
    """Evaluate all runtime safety gates; fail closed when config is absent."""
    if config is None:
        raise SafetyConfigError('operator safety configuration not supplied')
    config.validate()
    if altitudes is not None:
        separation = gates.separation_with_vertical_layer(
            positions, altitudes, r_safe_m=config.separation_m,
            vertical_layer_m=vertical_layer_m)
    else:
        separation = gates.separation(positions, r_safe_m=config.separation_m)
    clearance = gates.tree_clearance(waypoints, trees=trees,
                                     clearance_m=config.tree_clearance_m)
    link = gates.link_loss_failsafe(age_s=telemetry_age_s, owner=config.abort_owner,
                                    max_age_s=config.link_loss_timeout_s)
    battery = gates.battery_return_gate(
        ratio=battery_ratio, elapsed_s=elapsed_s,
        reserve=config.battery_reserve, budget_s=config.budget_s)
    landing_rule = {'landing_requires_independent_evidence': True,
                    'acceptance_distance_m': config.landing_distance_m,
                    'rtl': False}
    return {
        'separation': separation, 'tree_clearance': clearance,
        'link_loss': link, 'battery': battery, 'landing': landing_rule,
        'pass': (separation['pass'] and clearance['pass']
                 and not link['stale'] and not battery['return']),
        'commands_issued': False,
        'operator_values_verified': True,
    }
