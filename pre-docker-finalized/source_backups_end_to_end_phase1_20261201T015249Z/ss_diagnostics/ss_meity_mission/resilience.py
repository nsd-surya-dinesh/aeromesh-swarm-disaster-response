#!/usr/bin/env python3
"""SS-owned pure resilience helpers. No telemetry acquisition or actuation."""
from __future__ import annotations

import math
import time

MAX_ENDURANCE_S = 20 * 60.0


def _finite(value, name):
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be numeric" % name)
    if not math.isfinite(value):
        raise ValueError("%s must be finite" % name)
    return value


def validate_battery(ratio, voltage=None, current_a=None, capacity_wh=None,
                     timestamp=None, now=None, max_age_s=5.0):
    now = time.time() if now is None else _finite(now, "now")
    if timestamp is not None:
        timestamp = _finite(timestamp, "timestamp")
        age = now - timestamp
        if age < -1.0:
            return {"valid": False, "reason": "FUTURE"}
        if age > max_age_s:
            return {"valid": False, "reason": "STALE"}
    try:
        ratio = _finite(ratio, "battery_ratio")
    except ValueError:
        return {"valid": False, "reason": "RATIO_NOT_FINITE"}
    if not 0.0 <= ratio <= 1.0:
        return {"valid": False, "reason": "RATIO_OUT_OF_RANGE"}
    result = {"valid": True, "ratio": ratio,
              "age_s": now - timestamp if timestamp is not None else None}
    for name, value in (("voltage", voltage), ("current_a", current_a),
                        ("capacity_wh", capacity_wh)):
        if value is not None:
            value = _finite(value, name)
            if value < 0:
                return {"valid": False, "reason": name.upper() + "_NEGATIVE"}
            result[name] = value
    return result


def estimate_endurance_s(ratio, voltage, current_a, capacity_wh,
                         reserve_wh=None, reserve_ratio=None, reserve_source=None):
    check = validate_battery(ratio, voltage, current_a, capacity_wh)
    if not check["valid"]:
        return {"status": "INVALID", "reason": check["reason"], "endurance_s": None}
    if current_a <= 0 or voltage <= 0 or capacity_wh <= 0:
        return {"status": "UNKNOWN", "reason": "NON_POSITIVE_POWER_OR_CAPACITY",
                "endurance_s": None}
    if reserve_wh is not None and reserve_ratio is not None:
        return {"status": "INVALID", "reason": "RESERVE_FORMS_MUTUALLY_EXCLUSIVE",
                "endurance_s": None}
    remaining_wh = capacity_wh * ratio
    if reserve_wh is not None:
        reserve_wh = _finite(reserve_wh, "reserve_wh")
        reserve_ratio = None
    elif reserve_ratio is not None:
        reserve_ratio = _finite(reserve_ratio, "reserve_ratio")
        if not 0.0 <= reserve_ratio <= 1.0:
            return {"status": "INVALID", "reason": "RESERVE_RATIO_OUT_OF_RANGE",
                    "endurance_s": None}
        reserve_wh = capacity_wh * reserve_ratio
    else:
        reserve_wh = 0.0
    if reserve_wh < 0 or reserve_wh > remaining_wh:
        return {"status": "INVALID", "reason": "RESERVE_EXCEEDS_REMAINING",
                "endurance_s": None}
    if reserve_wh > 0 and (not isinstance(reserve_source, str) or not reserve_source):
        return {"status": "INVALID", "reason": "RESERVE_SOURCE_REQUIRED",
                "endurance_s": None}
    usable_wh = remaining_wh - reserve_wh
    power_w = voltage * current_a
    endurance = usable_wh / power_w * 3600.0
    return {"status": "ESTIMATED", "endurance_s": endurance,
            "raw_endurance_s": remaining_wh / power_w * 3600.0,
            "operational_endurance_s": min(endurance, MAX_ENDURANCE_S),
            "remaining_wh": remaining_wh, "usable_wh": usable_wh,
            "reserve_wh": reserve_wh, "reserve_ratio": reserve_ratio,
            "reserve_source": reserve_source,
            "reserve_configured": reserve_wh > 0,
            "official_reserve_claimed": False,
            "duration_cap_enforced": True,
            "power_w": power_w,
            "max_endurance_constraint_s": MAX_ENDURANCE_S,
            "within_20_min_constraint": endurance <= MAX_ENDURANCE_S}


def assess_mission_battery(ratio, voltage, current_a, capacity_wh,
                           mission_elapsed_s, distance_to_home_m, speed_ms,
                           reserve_wh=None, reserve_ratio=None, reserve_source=None):
    endurance = estimate_endurance_s(ratio, voltage, current_a, capacity_wh,
                                     reserve_wh=reserve_wh,
                                     reserve_ratio=reserve_ratio,
                                     reserve_source=reserve_source)
    elapsed = _finite(mission_elapsed_s, "mission_elapsed_s")
    distance = _finite(distance_to_home_m, "distance_to_home_m")
    speed = _finite(speed_ms, "speed_ms")
    if elapsed < 0 or distance < 0 or speed <= 0:
        return {"status": "INVALID", "reason": "INVALID_MISSION_INPUT",
                "endurance": endurance}
    return_s = distance / speed
    required_s = elapsed + return_s
    result = {"status": "ASSESSED", "endurance": endurance,
              "mission_elapsed_s": elapsed, "return_time_s": return_s,
              "required_s": required_s,
              "max_mission_duration_s": MAX_ENDURANCE_S,
              "within_20_min_duration": required_s <= MAX_ENDURANCE_S,
              "duration_cap_enforced": True,
              "reserve_assumed": bool(endurance.get("reserve_configured")),
              "reserve_wh": endurance.get("reserve_wh"),
              "reserve_ratio": endurance.get("reserve_ratio"),
              "reserve_source": endurance.get("reserve_source"),
              "official_reserve_claimed": False}
    if endurance["status"] != "ESTIMATED":
        result["can_complete_and_return"] = None
        result["reason"] = endurance.get("reason", "ENDURANCE_UNKNOWN")
    else:
        result["can_complete_and_return"] = bool(
            result["within_20_min_duration"]
            and endurance["operational_endurance_s"] >= required_s)
    return result


class FreshnessTracker:
    """Pure heartbeat/link freshness state machine using caller timestamps."""

    def __init__(self, timeout_s=5.0):
        self.timeout_s = float(timeout_s)
        self.last_seen = {}
        self.failed = set()

    def update(self, node, timestamp=None, now=None):
        now = time.time() if now is None else _finite(now, "now")
        timestamp = now if timestamp is None else _finite(timestamp, "timestamp")
        if timestamp > now + 1.0:
            self.failed.add(node)
            return False
        previous = self.last_seen.get(node)
        if previous is not None and timestamp < previous:
            self.failed.add(node)
            return False
        self.last_seen[node] = timestamp
        self.failed.discard(node)
        return True

    def is_fresh(self, node, now=None):
        now = time.time() if now is None else _finite(now, "now")
        if node not in self.last_seen:
            return False
        age = now - self.last_seen[node]
        fresh = -1.0 <= age <= self.timeout_s
        if not fresh:
            self.failed.add(node)
        return fresh

    def failed_nodes(self, now=None):
        now = time.time() if now is None else _finite(now, "now")
        for node in list(self.last_seen):
            self.is_fresh(node, now=now)
        return set(self.failed)
