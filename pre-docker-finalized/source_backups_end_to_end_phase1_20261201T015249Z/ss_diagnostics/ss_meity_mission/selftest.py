#!/usr/bin/env python3
"""SYNTHETIC FIXTURE self-test for SS MEITY mission integration logic.

This does NOT constitute camera or mission runtime evidence.  It validates the
integration path: event schema, activation gating, CBBA invocation, relay
routing, local-loopback receipt and mission-state transitions.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline import (LocalReceiver, build_mission_state, cbba_assign,
                      load_ground_truth, latest_run_dir, observation_event)


def _fixture_ground_truth() -> dict:
    """Self-contained TEST_ONLY identity fixture; not mission evidence."""
    rois = [{"id": "roi_0", "index": 0, "marker": {"aruco_id": 0}, "appear_s": 0.0},
            {"id": "roi_9", "index": 9, "marker": {"aruco_id": 9}, "appear_s": 500.0}]
    return {"path": "SYNTHETIC_FIXTURE_NOT_RUNTIME_EVIDENCE", "rois": rois,
            "activation": {0: 0.0, 9: 500.0},
            "aruco_to_roi": {0: "roi_0", 9: "roi_9"},
            "gcs": {"pose_enu": [-615, 0]}}


def run_selftest(evidence_dir: Path, gt_path: str | None = None):
    evidence_dir.mkdir(parents=True, exist_ok=True)
    if gt_path:
        gt = load_ground_truth(Path(gt_path))
    else:
        try:
            gt = load_ground_truth(latest_run_dir())
        except Exception:
            gt = _fixture_ground_truth()
    session = "SS_MEITY_SYNTHETIC_FIXTURE"
    fixture_sha = hashlib.sha256(b"SYNTHETIC_FRAME_NOT_CAMERA_EVIDENCE").hexdigest()

    events = []
    # Marker 9 with a deliberately pre-activation timestamp.
    act9 = gt["activation"].get(9, 500.0)
    events.append(observation_event(1, fixture_sha, 0.0, 9,
                                    [[0, 0], [1, 0], [1, 1], [0, 1]], act9, 1, session,
                                    gt["aruco_to_roi"].get(9, "roi_9")))
    # Marker 0 with a timestamp after its activation.
    act0 = gt["activation"].get(0, 0.0)
    events.append(observation_event(2, fixture_sha, act0 + 1.0, 0,
                                    [[2, 2], [3, 2], [3, 3], [2, 3]], act0, 2, session,
                                    gt["aruco_to_roi"].get(0, "roi_0")))

    with (evidence_dir / "synthetic_events.jsonl").open("w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")

    now = time.time()
    battery = {i: (0.9, now) for i in range(1, 5)}
    positions = {i: (i * 10.0, i * 10.0, 0.0) for i in range(1, 5)}
    ms, relay = build_mission_state(gt, positions, battery, now=now)

    from core.event_bus import EventBus
    from core.mission.engine import MissionExecutionEngine
    bus = EventBus()
    engine = MissionExecutionEngine(event_bus=bus)
    m = engine.create_mission("synthetic_fixture", vehicle_ids=[1, 2, 3, 4])
    validated = engine.validate_mission(m.mission_id)
    started = engine.start_mission(m.mission_id) if validated else False
    sim_now = max(float(e["simulation_time_s"]) for e in events)
    # Synthetic fixtures have no genuine image evidence; the assignment path is
    # exercised with strict evidence validation disabled and labelled accordingly.
    assignment = cbba_assign(ms, events, gt, engine, m.mission_id, battery,
                             sim_now=sim_now, strict_evidence=False)

    from phase67_sim_suite import SimRadio, SimNetwork
    from mission_core import build_network_nodes
    radio = SimRadio(250.0, seed=69)
    nodes = build_network_nodes({i: (i * 10.0, i * 10.0) for i in range(1, 5)},
                                gt.get("gcs", {}).get("pose_enu", [-615, 0])[:2])
    net = SimNetwork(radio, nodes) if nodes else None
    if net:
        net.set_role("uav%d" % relay, "RELAY")
    receiver = LocalReceiver(evidence_dir / "synthetic_delivery_journal.jsonl")
    receiver.start()
    routed = []
    for e in events:
        if e["association_status"] != "ASSOCIATED" or net is None:
            continue
        payload = {"id": e["event_id"], "event_id": e["event_id"], "uav_id": e["uav_id"],
                   "roi_id": e["roi_id"], "aruco_id": e["aruco_id"],
                   "frame_sha256": e["raw_observation_sha256"],
                   "sim_time_s": e["simulation_time_s"], "session_id": session,
                   "transport": "LOCAL_INTEGRATION_LOOPBACK", "final": False}
        r = net.send("uav%d" % e["uav_id"], "GCS", payload, 5, e["simulation_time_s"])
        routed.append({"event_id": e["event_id"], "status": r.get("status")})
        if r.get("status") == "DELIVERED":
            receiver.send(payload)
    receiver.stop()

    summary = {
        "fixture": "SYNTHETIC - NOT CAMERA OR MISSION EVIDENCE",
        "ground_truth": gt["path"],
        "events": len(events),
        "associated": sum(1 for e in events if e["association_status"] == "ASSOCIATED"),
        "rejected_pre_activation": sum(1 for e in events if e["association_status"] == "REJECTED_PRE_ACTIVATION"),
        "cbba": assignment,
        "routed": routed,
        "transport": "LOCAL_INTEGRATION_LOOPBACK",
        "hardware_range": "UNKNOWN",
        "mission_validated": validated,
        "mission_started": started,
        "timestamp": time.time(),
    }
    (evidence_dir / "synthetic_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    run_selftest(Path(__file__).resolve().parent / "evidence" / "selftest")
