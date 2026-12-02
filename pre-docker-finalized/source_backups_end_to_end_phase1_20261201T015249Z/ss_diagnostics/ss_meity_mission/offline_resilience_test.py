#!/usr/bin/env python3
"""Offline battery/endurance/freshness tests. No runtime telemetry claims."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resilience as r

results = []


def check(name, fn):
    try:
        results.append((name, "PASS", fn()))
    except Exception as exc:
        results.append((name, "FAIL", repr(exc)))


def t_battery_validation():
    assert r.validate_battery(0.5, 12.6, 2.0, 5.0)["valid"]
    assert not r.validate_battery(float("nan"))["valid"]
    assert not r.validate_battery(1.2)["valid"]
    assert r.validate_battery(0.5, timestamp=100, now=106, max_age_s=5)["reason"] == "STALE"
    assert r.validate_battery(0.5, timestamp=102, now=100)["reason"] == "FUTURE"
    assert r.validate_battery(0.5, timestamp=0, now=1)["age_s"] == 1.0
    return {"cases": 6}


def t_endurance_estimate():
    value = r.estimate_endurance_s(0.5, 12.0, 10.0, 100.0)
    assert value["status"] == "ESTIMATED"
    assert abs(value["endurance_s"] - 1500.0) < 1e-6
    assert value["within_20_min_constraint"] is False
    assert value["operational_endurance_s"] == 1200.0
    assert value["official_reserve_claimed"] is False
    unknown = r.estimate_endurance_s(0.5, 12.0, 0.0, 100.0)
    assert unknown["status"] == "UNKNOWN"
    return {"estimated_s": value["endurance_s"], "unknown_zero_current": True}


def t_mission_battery_no_reserve():
    value = r.assess_mission_battery(0.1, 12.0, 10.0, 100.0,
                                     mission_elapsed_s=300.0,
                                     distance_to_home_m=500.0, speed_ms=10.0)
    assert value["reserve_assumed"] is False
    assert value["within_20_min_duration"] is True
    assert value["can_complete_and_return"] is False
    return value


def t_configurable_reserve():
    value = r.estimate_endurance_s(0.5, 12.0, 10.0, 100.0,
                                   reserve_ratio=0.1,
                                   reserve_source="SS_CONFIGURED_POLICY")
    assert value["reserve_configured"] is True
    assert value["reserve_wh"] == 10.0 and value["usable_wh"] == 40.0
    assert abs(value["endurance_s"] - 1200.0) < 1e-6
    assert value["official_reserve_claimed"] is False
    invalid = r.estimate_endurance_s(0.1, 12.0, 10.0, 100.0,
                                     reserve_wh=20.0,
                                     reserve_source="SS_CONFIGURED_POLICY")
    assert invalid["status"] == "INVALID"
    return {"reserve_wh": value["reserve_wh"], "usable_endurance_s": value["endurance_s"]}


def t_mission_cap_enforced():
    abundant = r.assess_mission_battery(1.0, 12.0, 1.0, 1000.0,
                                       mission_elapsed_s=1201.0,
                                       distance_to_home_m=0.0, speed_ms=10.0)
    assert abundant["within_20_min_duration"] is False
    assert abundant["can_complete_and_return"] is False
    boundary = r.assess_mission_battery(1.0, 12.0, 1.0, 1000.0,
                                        mission_elapsed_s=1200.0,
                                        distance_to_home_m=0.0, speed_ms=10.0)
    assert boundary["within_20_min_duration"] is True
    assert boundary["can_complete_and_return"] is True
    return {"over_cap_rejected": True, "boundary_accepted": True}


def t_freshness_failure_recovery():
    tracker = r.FreshnessTracker(timeout_s=5)
    tracker.update("uav1", timestamp=100, now=100)
    assert tracker.is_fresh("uav1", now=104)
    assert not tracker.is_fresh("uav1", now=106)
    assert tracker.failed_nodes(now=106) == {"uav1"}
    tracker.update("uav1", timestamp=107, now=107)
    assert tracker.failed_nodes(now=107) == set()
    assert tracker.update("uav1", timestamp=106, now=107) is False
    assert tracker.update("uav1", timestamp=109, now=107) is False
    assert tracker.update("uav1", timestamp=108, now=108) is True
    return {"loss_recovery_out_of_order_future": True}


for name, fn in [
    ("battery_validation", t_battery_validation),
    ("endurance_estimate", t_endurance_estimate),
    ("mission_battery_no_invented_reserve", t_mission_battery_no_reserve),
    ("configurable_reserve", t_configurable_reserve),
    ("mission_cap_enforced", t_mission_cap_enforced),
    ("freshness_failure_recovery", t_freshness_failure_recovery),
]:
    check(name, fn)

out = Path('/home/surya/pushpak_native/final_evidence/ss_resilience_offline_20261126_r2_blocker_closure.json')
out.write_text(json.dumps([{"name": n, "status": s, "detail": d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print("TOTAL", len(results), "PASS", sum(1 for _, s, _ in results if s == "PASS"),
      "FAIL", sum(1 for _, s, _ in results if s == "FAIL"))
