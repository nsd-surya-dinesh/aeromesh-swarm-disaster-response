#!/usr/bin/env python3
"""SS-owned bounded simulation-only vertical-takeoff actuator diagnostic.

Sends GUIDED, ARM and vertical TAKEOFF only.  It never sends a position target,
ROI navigation command or gimbal command.  Physical actuation is fail-closed.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter, defaultdict
from pathlib import Path

from pymavlink import mavutil
from sim_command_bridge import (MessageHub, PHYSICAL_SAFETY, ack, wait_armed)

PORT = 14651
SYSID = 1
ARMED_FLAG = 128


def record(evidence_dir: Path, event: dict):
    evidence_dir.mkdir(parents=True, exist_ok=True)
    event["wall_time"] = time.time()
    with (evidence_dir / "actuator_diagnostic.jsonl").open("a") as f:
        f.write(json.dumps(event, sort_keys=True) + "\n")


def servo_payload(msg):
    return {"time_usec": int(msg.time_usec), "port": int(msg.port),
            "channels": [int(getattr(msg, "servo%d_raw" % i)) for i in range(1, 9)]}


def run(args):
    if not args.simulate:
        raise RuntimeError("refusing to send commands without --simulate")
    if PHYSICAL_SAFETY != {"enabled": False, "command_enable": False, "dry_run": True}:
        raise RuntimeError("physical command path must remain fail-closed")
    if args.duration <= 0 or args.duration > 120:
        raise RuntimeError("duration must be in (0, 120] seconds")
    if not (1.0 <= args.altitude <= 10.0):
        raise RuntimeError("diagnostic altitude must be between 1 and 10 metres")

    evidence_dir = Path(args.evidence_dir)
    record(evidence_dir, {"event": "START", "simulate": True,
                          "physical_safety": PHYSICAL_SAFETY,
                          "scope": "GUIDED_ARM_VERTICAL_TAKEOFF_ONLY",
                          "forbidden": ["ROI_NAVIGATION", "POSITION_TARGET", "GIMBAL"],
                          "sysid": SYSID, "port": PORT,
                          "duration_s": args.duration, "altitude_m": args.altitude})

    conn = mavutil.mavlink_connection("udpin:127.0.0.1:%d" % PORT,
                                      source_system=250)
    hub = None
    counts = Counter()
    servo_stats = defaultdict(list)
    first_pos = last_pos = None
    first_sim = last_sim = None
    started = time.time()
    try:
        conn.wait_heartbeat(timeout=15)
        heartbeat_sysid = int(conn.target_system)
        if heartbeat_sysid != SYSID:
            raise RuntimeError("heartbeat SYSID %d != %d" % (heartbeat_sysid, SYSID))
        hub = MessageHub(conn)
        record(evidence_dir, {"event": "HEARTBEAT", "sysid": heartbeat_sysid,
                              "source": "wait_heartbeat"})

        conn.set_mode("GUIDED")
        guided = hub.wait_for(lambda m: m.get_type() == "HEARTBEAT"
                              and int(m.get_srcSystem()) == SYSID
                              and int(m.custom_mode) == 4, timeout=15.0)
        if guided is None:
            raise RuntimeError("GUIDED mode not confirmed")
        record(evidence_dir, {"event": "GUIDED_CONFIRMED",
                              "base_mode": int(guided.base_mode),
                              "custom_mode": int(guided.custom_mode)})

        arm_cmd = mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM
        conn.mav.command_long_send(SYSID, 1, arm_cmd, 0, 1, 21196,
                                   0, 0, 0, 0, 0)
        arm_result = ack(hub, arm_cmd, SYSID, timeout=15.0)
        armed, base_mode, custom_mode = wait_armed(hub, SYSID, timeout=15.0)
        record(evidence_dir, {"event": "ARM_STATE", "accepted": arm_result,
                              "armed": armed, "base_mode": base_mode,
                              "custom_mode": custom_mode})
        if arm_result != 0 or not armed or custom_mode != 4:
            raise RuntimeError("arm/GUIDED readiness failed: result=%r armed=%r mode=%r"
                               % (arm_result, armed, custom_mode))

        takeoff_cmd = mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
        conn.mav.command_long_send(SYSID, 1, takeoff_cmd, 0,
                                   0, 0, 0, 0, 0, 0, args.altitude)
        takeoff_result = ack(hub, takeoff_cmd, SYSID, timeout=15.0)
        record(evidence_dir, {"event": "VERTICAL_TAKEOFF", "accepted": takeoff_result,
                              "altitude_m": args.altitude})
        if takeoff_result != 0:
            raise RuntimeError("vertical takeoff rejected: result=%r" % takeoff_result)

        end = time.time() + args.duration
        while time.time() < end:
            msg = hub.next(0.2)
            if msg is None:
                continue
            name = msg.get_type()
            counts[name] += 1
            item = {"event": "TELEMETRY", "type": name,
                    "sysid": int(msg.get_srcSystem())}
            if name == "SERVO_OUTPUT_RAW":
                item.update(servo_payload(msg))
                for idx, value in enumerate(item["channels"], 1):
                    servo_stats[idx].append(value)
            elif name == "LOCAL_POSITION_NED":
                sim_t = float(msg.time_boot_ms) / 1000.0
                pos = [float(msg.x), float(msg.y), float(msg.z)]
                item.update({"sim_time_s": sim_t, "pos_ned": pos})
                if first_pos is None:
                    first_pos, first_sim = pos, sim_t
                last_pos, last_sim = pos, sim_t
            elif name == "SYSTEM_TIME":
                item.update({"time_boot_ms": int(msg.time_boot_ms),
                             "time_unix_usec": int(msg.time_unix_usec)})
            elif name == "GPS_RAW_INT":
                item.update({"fix_type": int(msg.fix_type),
                             "satellites_visible": int(msg.satellites_visible),
                             "time_usec": int(msg.time_usec)})
            elif name == "EKF_STATUS_REPORT":
                item["flags"] = int(msg.flags)
            elif name == "STATUSTEXT":
                item.update({"severity": int(msg.severity), "text": str(msg.text)})
            elif name == "VFR_HUD":
                item.update({"alt": float(msg.alt), "groundspeed": float(msg.groundspeed)})
            elif name == "SIMSTATE":
                item.update({"xacc": float(msg.xacc), "yacc": float(msg.yacc),
                             "zacc": float(msg.zacc), "xgyro": float(msg.xgyro),
                             "ygyro": float(msg.ygyro), "zgyro": float(msg.zgyro)})
            else:
                continue
            record(evidence_dir, item)

        summary = {"event": "END", "elapsed_wall_s": time.time() - started,
                   "observed_message_types": dict(counts),
                   "first_pos_ned": first_pos, "last_pos_ned": last_pos,
                   "first_sim_time_s": first_sim, "last_sim_time_s": last_sim,
                   "sim_delta_s": (last_sim - first_sim)
                   if first_sim is not None and last_sim is not None else None,
                   "servo_channel_stats": {
                       str(ch): {"count": len(values), "min": min(values),
                                 "max": max(values),
                                 "nonzero": sum(v != 0 for v in values)}
                       for ch, values in sorted(servo_stats.items())},
                   "shutdown": "UAVSIM_DOWN_REQUIRED",
                   "disarm_sent": False}
        record(evidence_dir, summary)
        print(json.dumps(summary, indent=2, sort_keys=True))
    except Exception as exc:
        record(evidence_dir, {"event": "ERROR", "error": repr(exc),
                              "elapsed_wall_s": time.time() - started})
        raise
    finally:
        if hub is not None:
            hub.close()
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", action="store_true")
    ap.add_argument("--duration", type=float, default=75.0)
    ap.add_argument("--altitude", type=float, default=5.0)
    ap.add_argument("--evidence-dir", required=True)
    args = ap.parse_args()
    run(args)


if __name__ == "__main__":
    main()
