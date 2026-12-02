"""Offline focused tests for SS MEITY P0 remediation. No runtime claims."""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mission_core as mc

results = []


def check(name, fn):
    try:
        fn()
        results.append((name, "PASS", ""))
    except Exception as exc:
        results.append((name, "FAIL", repr(exc)))


def t_coord():
    assert mc.ned_to_enu((10.0, 20.0, -5.0)) == (20.0, 10.0, 5.0)
    assert mc.ned_to_enu(None) is None


def t_roi_identity():
    gt = {"rois": [{"id": "roi_4", "marker": {"aruco_id": 4}, "appear_s": 123.5}]}
    m, a = mc.roi_identity_map(gt)
    assert m[4] == "roi_4" and a[4] == 123.5


def t_battery():
    now = time.time()
    store = {1: (0.9, now - 1), 2: (0.5, now - 30)}
    assert mc.fresh_value(store, 1, now=now) == 0.9
    assert mc.fresh_value(store, 2, now=now) is None
    assert mc.battery_state(0.15) == "SAFE_RETURN_ELIGIBLE"
    assert mc.battery_state(0.05) == "LANDING_REQUIRED"
    assert mc.battery_state(None) == "TELEMETRY_INVALID"


def t_state_relay():
    gt = {"gcs": {"pose_enu": [-615, 0, 0]},
          "rois": [{"id": "roi_0", "marker": {"aruco_id": 0},
                    "enu": [10, 20], "appear_s": 0.0}]}
    now = time.time()
    pos = {1: (0, 0, 0), 2: (5, 5, 0), 3: (10, 10, 0), 4: (15, 15, 0)}
    bat = {1: (0.6, now), 2: (0.95, now), 3: (0.8, now), 4: (0.7, now)}
    ms, relay = mc.build_mission_state(gt, pos, bat, now=now)
    assert relay == 2, relay
    assert ms.uavs[2].position.x == 5.0 and ms.uavs[2].position.y == 5.0
    assert ms.uavs[2].role.name == "RELAY"


def t_cbba_consume():
    from core.mission.engine import MissionExecutionEngine
    gt = {"gcs": {"pose_enu": [-615, 0, 0]},
          "rois": [{"id": "roi_0", "marker": {"aruco_id": 0},
                    "enu": [100, 100], "appear_s": 0.0},
                   {"id": "roi_1", "marker": {"aruco_id": 1},
                    "enu": [200, 200], "appear_s": 10.0}]}
    now = time.time()
    pos = {1: (0, 0, 0), 2: (5, 5, 0), 3: (10, 10, 0), 4: (15, 15, 0)}
    bat = {i: (0.9, now) for i in range(1, 5)}
    ms, relay = mc.build_mission_state(gt, pos, bat, now=now)
    aruco_to_roi, activation = mc.roi_identity_map(gt)
    engine = MissionExecutionEngine()
    mid = engine.create_mission("test", vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid)
    assert engine.start_mission(mid)
    events = [{"event_id": "fixture-0", "association_status": "ASSOCIATED",
               "validation_status": "VALID", "raw_observation_sha256": "a" * 64,
               "aruco_id": 0, "simulation_time_s": 20.0},
              {"event_id": "fixture-1", "association_status": "ASSOCIATED",
               "validation_status": "VALID", "raw_observation_sha256": "b" * 64,
               "aruco_id": 1, "simulation_time_s": 30.0}]
    out = mc.cbba_consume(ms, events, aruco_to_roi, engine, mid, activation,
                          battery_store=bat, now=now)
    assert out["consumed"], out
    mission = engine._missions[mid]
    assigned = [t for t in mission.tasks if t.status == TaskStatus.ASSIGNED] if False else None
    from core.mission.models import TaskStatus
    assigned = [t for t in mission.tasks if t.status == TaskStatus.ASSIGNED]
    assert assigned, [t.status for t in mission.tasks]


def t_cbba_requires_genuine_detection():
    from core.mission.engine import MissionExecutionEngine
    gt = {"gcs": {"pose_enu": [-615, 0, 0]},
          "rois": [{"id": "roi_0", "marker": {"aruco_id": 0},
                    "enu": [100, 100], "appear_s": 0.0},
                   {"id": "roi_1", "marker": {"aruco_id": 1},
                    "enu": [200, 200], "appear_s": 10.0}]}
    now = time.time()
    pos = {1: (0, 0, 0), 2: (5, 5, 0), 3: (10, 10, 0), 4: (15, 15, 0)}
    bat = {i: (0.9, now) for i in range(1, 5)}
    aruco_to_roi, activation = mc.roi_identity_map(gt)

    ms, _ = mc.build_mission_state(gt, pos, bat, now=now)
    engine = MissionExecutionEngine()
    mid = engine.create_mission("empty", vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    empty = mc.cbba_consume(ms, [], aruco_to_roi, engine, mid, activation,
                            battery_store=bat, now=now, sim_now=40.0)
    assert empty["consumed"] == [] and empty["winners"] == {}, empty
    assert engine._missions[mid].tasks == [], engine._missions[mid].tasks

    ms, _ = mc.build_mission_state(gt, pos, bat, now=now)
    engine = MissionExecutionEngine()
    mid = engine.create_mission("detected", vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    events = [
        {"event_id": "valid-0", "association_status": "ASSOCIATED",
         "validation_status": "VALID", "raw_observation_sha256": "a" * 64,
         "aruco_id": 0, "simulation_time_s": 35.0},
        {"event_id": "valid-0", "association_status": "ASSOCIATED",
         "validation_status": "VALID", "raw_observation_sha256": "a" * 64,
         "aruco_id": 0, "simulation_time_s": 35.0},
        {"event_id": "pre-1", "association_status": "ASSOCIATED",
         "validation_status": "VALID", "raw_observation_sha256": "b" * 64,
         "aruco_id": 1, "simulation_time_s": 5.0},
        {"event_id": "stale-0", "association_status": "ASSOCIATED",
         "validation_status": "VALID", "raw_observation_sha256": "c" * 64,
         "aruco_id": 0, "simulation_time_s": 20.0},
        {"event_id": "rejected-0", "association_status": "ASSOCIATED",
         "validation_status": "REJECTED", "raw_observation_sha256": "d" * 64,
         "aruco_id": 0, "simulation_time_s": 35.0},
        {"event_id": "future-0", "association_status": "ASSOCIATED",
         "validation_status": "VALID", "raw_observation_sha256": "e" * 64,
         "aruco_id": 0, "simulation_time_s": 50.0},
    ]
    out = mc.cbba_consume(ms, events, aruco_to_roi, engine, mid, activation,
                          battery_store=bat, now=now, sim_now=40.0)
    assert set(out["winners"]) == {0}, out
    assert len(out["consumed"]) == 1 and out["consumed"][0]["aruco_id"] == 0, out
    assert out["consumed"][0]["observation_event_ids"] == ["valid-0"], out
    reasons = {r["reason"] for r in out["rejected_events"]}
    assert {"duplicate_event_id", "pre_activation", "stale_observation",
            "validation_rejected", "future_timestamp"} <= reasons, out
    assert len(engine._missions[mid].tasks) == 1, engine._missions[mid].tasks
    assert set(ms.pois) == {0, 1}, ms.pois


def t_reassignment_preserves_provenance():
    from core.mission.models import MissionTask, TaskStatus
    engine = mc.GuardedMissionExecutionEngine()
    mid = engine.create_mission("reassign", vehicle_ids=[1, 2, 3, 4]).mission_id
    assert engine.validate_mission(mid) and engine.start_mission(mid)
    engine.add_task(mid, MissionTask(task_id="roi_8", task_type="survey_roi",
                                     payload={"observations": [{"event_id": "obs-8"}]}))
    assert engine.assign_task(mid, "roi_8", 1)
    assert engine.start_task(mid, "roi_8")
    evidence = {"source": "OFFLINE_FAILURE_FIXTURE", "reason": "heartbeat_lost"}
    out = mc.reassign_task(engine, mid, "roi_8", 2, "uav1_failed", now=123.0,
                           failure_evidence=evidence)
    assert out["status"] == "REASSIGNED" and out["provenance_preserved"]
    task = engine._missions[mid].tasks[0]
    assert task.vehicle_id == 2 and task.status == TaskStatus.ASSIGNED
    assert task.payload["observations"][0]["event_id"] == "obs-8"
    assert task.payload["reassignment_history"][0]["from_uav"] == 1
    assert out["previous_owner_fenced"] and 1 in engine.failed_uavs
    assert out["from_attempt"] == 1 and out["to_attempt"] == 2
    assert len(engine._missions[mid].tasks) == 1
    return out


def t_takeoff_readiness_gate():
    import sim_command_bridge as bridge

    class Msg:
        def __init__(self, kind, src=1, **kw):
            self.kind = kind
            self.src = src
            self.__dict__.update(kw)

        def get_type(self):
            return self.kind

        def get_srcSystem(self):
            return self.src

    class Hub:
        def __init__(self, msgs):
            self.msgs = list(msgs)

        def next(self, timeout=0.01):
            return self.msgs.pop(0) if self.msgs else None

    hub = Hub([
        Msg("LOCAL_POSITION_NED", time_boot_ms=1000, x=0, y=0, z=-0.19),
        Msg("HEARTBEAT", base_mode=217, custom_mode=4),
        Msg("LOCAL_POSITION_NED", time_boot_ms=2000, x=0, y=0, z=-14.2),
    ])
    ready, pos, sim_t, reason = bridge.wait_takeoff_ready(
        hub, 1, 15.0, timeout=0.2, tolerance_m=1.0)
    assert ready and reason == "altitude_reached" and sim_t == 2.0, (ready, reason, sim_t)
    assert abs(-pos[2] - 14.2) < 1e-6, pos

    hub = Hub([Msg("HEARTBEAT", base_mode=89, custom_mode=4)])
    ready, _, _, reason = bridge.wait_takeoff_ready(
        hub, 1, 15.0, timeout=0.2, tolerance_m=1.0)
    assert not ready and reason == "disarmed", reason

    ready, _, _, reason = bridge.wait_takeoff_ready(
        Hub([]), 1, 15.0, timeout=0.02, tolerance_m=1.0)
    assert not ready and reason == "timeout", reason


def t_observation_provenance_fields():
    import pipeline
    gps = {"lat": -353858762, "lon": 1492151648,
           "lat_deg": -35.3858762, "lon_deg": 149.2151648, "alt": 595000,
           "fix_type": 6, "telemetry_sim_time_s": 111.824,
           "source": "MAVLINK_GPS_RAW_INT"}
    ev = pipeline.observation_event(1, "a" * 64, 111.8, 8,
                                    [[298, 235], [325, 218], [341, 245], [314, 261]],
                                    0.0, 1, "fixture", "roi_8", gps=gps,
                                    image_path="detections/fixture.raw", confidence=None,
                                    camera_id=0, topic="/fixture/camera", encoding="rgb8",
                                    image_size=(640, 480), step=1920,
                                    preview_path="detections/fixture.png",
                                    preview_sha="f" * 64)
    assert ev["gps"] == gps
    assert ev["original_image"]["sha256"] == "a" * 64
    assert ev["preview_image"]["sha256"] == "f" * 64
    assert ev["source_provenance"]["topic"] == "/fixture/camera"
    assert ev["source_provenance"]["frame_step"] == 1920
    assert ev["confidence_status"] == "NOT_AVAILABLE"
    assert ev["association_status"] == "ASSOCIATED"


def t_network_fail_closed():
    assert mc.build_network_nodes({}, (-615, 0)) is None
    nodes = mc.build_network_nodes({1: (10, 20)}, (-615, 0))
    assert nodes["uav1"] == (10.0, 20.0)


for name, fn in [
    ("coordinate_ned_to_enu", t_coord),
    ("roi_identity_map", t_roi_identity),
    ("battery_freshness_and_state", t_battery),
    ("dynamic_relay_and_enu_state", t_state_relay),
    ("cbba_consumed_by_engine", t_cbba_consume),
    ("cbba_requires_genuine_detection", t_cbba_requires_genuine_detection),
    ("takeoff_readiness_gate", t_takeoff_readiness_gate),
    ("observation_provenance_fields", t_observation_provenance_fields),
    ("reassignment_preserves_provenance", t_reassignment_preserves_provenance),
    ("network_fail_closed", t_network_fail_closed),
]:
    check(name, fn)

for name, status, err in results:
    print("%s %s %s" % (status, name, err))
print("TOTAL {} PASS {} FAIL {}".format(
    len(results),
    sum(1 for r in results if r[1] == "PASS"),
    sum(1 for r in results if r[1] == "FAIL")))
