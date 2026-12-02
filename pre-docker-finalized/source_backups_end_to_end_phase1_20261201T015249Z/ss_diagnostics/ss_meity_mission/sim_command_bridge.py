#!/usr/bin/env python3
"""SS-owned SIMULATION-ONLY navigation/gimbal command bridge.

Physical actuation is fail-closed. Commands are sent only to 127.0.0.1 MAVProxy
extra-output ports of the running SITL simulation, never to physical hardware.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import time
from collections import Counter, deque
from pathlib import Path
import threading

# Physical command path — must remain disabled.
PHYSICAL_SAFETY = {"enabled": False, "command_enable": False, "dry_run": True}
SIM_COMMAND_ENABLED = False  # SS mission-command integration default-disabled

from pymavlink import mavutil

EXTRA_OUT_BASE = 14651  # 14651 + 10*(sysid-1), separate from telemetry 14650+10*i
ALTITUDE_M = 15.0
ARMED_FLAG = 128  # MAV_MODE_FLAG_SAFETY_ARMED
OBSERVED_TYPES = Counter()


def load_target(gt_path: Path, aruco_id: int) -> dict:
    gt = json.loads(gt_path.read_text())
    for roi in gt.get("rois", []):
        marker = roi.get("marker", {})
        if int(marker.get("aruco_id", -1)) == aruco_id:
            enu = marker.get("enu")
            if not enu or len(enu) < 2:
                raise RuntimeError("marker has no ENU position")
            return {"id": roi.get("id"), "aruco_id": aruco_id,
                    "appear_s": float(roi.get("appear_s", 0.0)),
                    "enu": [float(enu[0]), float(enu[1])],
                    "ground_truth": str(gt_path)}
    raise RuntimeError("aruco id %d not in authoritative ground truth" % aruco_id)


def log(evidence_dir: Path, record: dict):
    evidence_dir.mkdir(parents=True, exist_ok=True)
    record["wall_time"] = time.time()
    with (evidence_dir / "sim_commands.jsonl").open("a") as f:
        f.write(json.dumps(record) + "\n")


class MessageHub:
    """Single reader thread; drains all MAVLink messages into one queue.

    ACK waits and telemetry consumption therefore never compete for the socket.
    """

    def __init__(self, conn, maxlen=4096):
        self.conn = conn
        self.queue = deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        while not self.stop.is_set():
            try:
                msg = self.conn.recv_msg()
            except Exception:
                break
            if msg is None:
                continue
            with self.lock:
                self.queue.append(msg)
                OBSERVED_TYPES[msg.get_type()] += 1

    def next(self, timeout=0.05):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if self.queue:
                    return self.queue.popleft()
            time.sleep(0.01)
        return None

    def wait_for(self, predicate, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                for i, msg in enumerate(self.queue):
                    if predicate(msg):
                        del self.queue[i]
                        return msg
            time.sleep(0.01)
        return None

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1.0)


def ack(hub, command, sysid, timeout=5.0):
    msg = hub.wait_for(lambda m: m.get_type() == "COMMAND_ACK"
                       and int(m.command) == int(command), timeout)
    return int(msg.result) if msg is not None else None


def wait_armed(hub, sysid, timeout=20.0):
    """Return (armed, last_base_mode, last_custom_mode) from queued HEARTBEATs."""
    base = custom = None
    end = time.time() + timeout
    while time.time() < end:
        msg = hub.wait_for(lambda m: m.get_type() == "HEARTBEAT"
                           and int(m.get_srcSystem()) == sysid, 0.2)
        if msg is None:
            continue
        base, custom = int(msg.base_mode), int(msg.custom_mode)
        if base & ARMED_FLAG:
            return True, base, custom
    return False, base, custom


def wait_takeoff_ready(hub, sysid, altitude_m, timeout=60.0, tolerance_m=1.0):
    """Wait for measured takeoff altitude before allowing position targets.

    ArduPilot's Guided Pos controller does not run while land_complete is true.
    Sending a position target immediately after takeoff ACK can therefore leave
    the vehicle on the ground.  This gate keeps the TakeOff submode active until
    fresh LOCAL_POSITION_NED proves the requested altitude has been reached.
    """
    end = time.time() + timeout
    last_pos = None
    last_sim_t = None
    base = custom = None
    while time.time() < end:
        msg = hub.next(0.2)
        if msg is None:
            continue
        if int(msg.get_srcSystem()) != sysid:
            continue
        if msg.get_type() == "HEARTBEAT":
            base, custom = int(msg.base_mode), int(msg.custom_mode)
            if not (base & ARMED_FLAG):
                return False, last_pos, last_sim_t, "disarmed"
            if custom != 4:
                return False, last_pos, last_sim_t, "not_guided"
        elif msg.get_type() == "LOCAL_POSITION_NED":
            last_pos = (float(msg.x), float(msg.y), float(msg.z))
            last_sim_t = float(msg.time_boot_ms) / 1000.0
            if -last_pos[2] >= altitude_m - tolerance_m:
                return True, last_pos, last_sim_t, "altitude_reached"
    return False, last_pos, last_sim_t, "timeout"


def run(args):
    if not args.simulate:
        raise RuntimeError("refusing to send commands without --simulate")
    if PHYSICAL_SAFETY != {"enabled": False, "command_enable": False, "dry_run": True}:
        raise RuntimeError("physical command path must remain fail-closed")

    port = EXTRA_OUT_BASE + 10 * (args.sysid - 1)
    if not (14651 <= port <= 14681) or args.sysid not in (1, 2, 3, 4):
        raise RuntimeError("invalid simulation SYSID/port")
    import r1_runtime_manifest as runtime_manifest
    vehicle = manifest_vehicle(runtime_manifest.load_fleet(), args.sysid)
    port = int(vehicle['endpoint'].split(':')[1])
    if not (1.0 <= args.takeoff_timeout <= 120.0):
        raise RuntimeError("takeoff timeout must be between 1 and 120 seconds")

    target = load_target(Path(args.ground_truth), args.aruco)
    evidence_dir = Path(args.evidence_dir)
    log(evidence_dir, {"event": "START", "simulate": True,
                       "physical_safety": PHYSICAL_SAFETY, "sysid": args.sysid,
                       "port": port, "target": target})

    # ENU -> NED: north = ENU y, east = ENU x, down = -altitude.
    n_target, e_target = target["enu"][1], target["enu"][0]
    m = mavutil.mavlink_connection("udpin:127.0.0.1:%d" % port, source_system=250)
    m.wait_heartbeat(timeout=15)
    hub = MessageHub(m)
    hb_sysid = int(m.target_system)
    if hb_sysid != args.sysid:
        raise RuntimeError("heartbeat SYSID %d != requested %d" % (hb_sysid, args.sysid))
    log(evidence_dir, {"event": "HEARTBEAT", "sysid": hb_sysid})

    m.set_mode("GUIDED")
    arm_cmd = mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM
    m.mav.command_long_send(args.sysid, 1, arm_cmd, 0, 1, 21196, 0, 0, 0, 0, 0)
    log(evidence_dir, {"event": "ARM_SIM", "sysid": args.sysid, "accepted": ack(hub, arm_cmd, args.sysid)})
    armed, base_mode, custom_mode = wait_armed(hub, args.sysid)
    log(evidence_dir, {"event": "ARM_STATE_SIM", "sysid": args.sysid,
                       "armed": armed, "base_mode": base_mode, "custom_mode": custom_mode})

    mount_cmd = mavutil.mavlink.MAV_CMD_DO_MOUNT_CONTROL
    m.mav.command_long_send(args.sysid, 1, mount_cmd, 0, -90.0, 0.0, 0.0, 0, 0, 0,
                            mavutil.mavlink.MAV_MOUNT_MODE_MAVLINK_TARGETING)
    log(evidence_dir, {"event": "GIMBAL_NADIR_SIM", "sysid": args.sysid,
                       "pitch_deg": -90.0, "accepted": ack(hub, mount_cmd, args.sysid)})

    takeoff_cmd = mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
    takeoff_result = None
    if not armed:
        log(evidence_dir, {"event": "TAKEOFF_SKIPPED", "sysid": args.sysid,
                           "reason": "vehicle not armed", "base_mode": base_mode})
    else:
        m.mav.command_long_send(args.sysid, 1, takeoff_cmd, 0, 0, 0, 0, 0, 0, 0, ALTITUDE_M)
        takeoff_result = ack(hub, takeoff_cmd, args.sysid)
        log(evidence_dir, {"event": "TAKEOFF_SIM", "sysid": args.sysid,
                           "altitude_m": ALTITUDE_M, "accepted": takeoff_result})

    if takeoff_result != 0:
        log(evidence_dir, {"event": "NAVIGATION_REFUSED", "sysid": args.sysid,
                           "reason": "takeoff not accepted", "accepted": takeoff_result,
                           "observed_message_types": dict(OBSERVED_TYPES)})
        hub.close()
        m.close()
        return

    ready, ready_pos, ready_sim_t, ready_reason = wait_takeoff_ready(
        hub, args.sysid, ALTITUDE_M, timeout=args.takeoff_timeout)
    log(evidence_dir, {"event": "TAKEOFF_READINESS", "sysid": args.sysid,
                       "ready": ready, "reason": ready_reason,
                       "pos_ned": list(ready_pos) if ready_pos else None,
                       "sim_time_s": ready_sim_t, "target_altitude_m": ALTITUDE_M})
    if not ready:
        log(evidence_dir, {"event": "NAVIGATION_REFUSED", "sysid": args.sysid,
                           "reason": "takeoff readiness: " + ready_reason,
                           "observed_message_types": dict(OBSERVED_TYPES)})
        hub.close()
        m.close()
        return

    start = time.time()
    last_send = 0.0
    while time.time() - start < args.duration:
        msg = hub.next(0.2)
        if msg is None:
            continue
        if msg.get_type() == "LOCAL_POSITION_NED":
            pos = (float(msg.x), float(msg.y), float(msg.z))
            sim_t = float(msg.time_boot_ms) / 1000.0
            active = sim_t >= target["appear_s"]
            dist = math.hypot(pos[0] - n_target, pos[1] - e_target)
            if time.time() - last_send >= 1.0 and active:
                m.mav.set_position_target_local_ned_send(
                    0, args.sysid, 1, mavutil.mavlink.MAV_FRAME_LOCAL_NED,
                    0b0000111111111000, n_target, e_target, -ALTITUDE_M,
                    0, 0, 0, 0, 0, 0, 0, 0)
                last_send = time.time()
            log(evidence_dir, {"event": "NAV_TICK", "sysid": args.sysid,
                               "sim_time_s": sim_t, "pos_ned": list(pos),
                               "target_ned": [n_target, e_target, -ALTITUDE_M],
                               "distance_m": dist, "activated": active})
            if dist < 20.0:
                log(evidence_dir, {"event": "TARGET_REACHED", "sysid": args.sysid,
                                   "distance_m": dist, "sim_time_s": sim_t})
                break
    log(evidence_dir, {"event": "END", "sysid": args.sysid,
                       "elapsed_wall_s": time.time() - start,
                       "observed_message_types": dict(OBSERVED_TYPES)})
    hub.close()
    m.close()


class SimulationCommandError(RuntimeError):
    pass


POSITION_TYPE_MASK = 0b0000111111111000
VELOCITY_TYPE_MASK = 0b0000111111000111
GEOFENCE = {'xmin': -620.0, 'xmax': 500.0, 'ymin': -500.0, 'ymax': 500.0,
            'zmin': 0.0, 'zmax': 100.0}
LOCALHOST = re.compile(r'^127\.0\.0\.1:(\d+)$')


def manifest_vehicle(fleet: dict, sysid: int) -> dict:
    """Derive one vehicle strictly from a validated runtime manifest."""
    if not fleet.get('runtime_manifest'):
        raise SimulationCommandError('validated runtime manifest required')
    matches = [v for v in fleet.get('vehicles', []) if int(v.get('sysid', -1)) == int(sysid)]
    if len(matches) != 1:
        raise SimulationCommandError('manifest SYSID missing or ambiguous')
    vehicle = dict(matches[0])
    extra = vehicle.get('extra_out') or []
    endpoint = extra[0] if extra else vehicle.get('command')
    match = LOCALHOST.match(str(endpoint))
    if not match:
        raise SimulationCommandError('command endpoint is not simulation localhost')
    spawn = vehicle.get('spawn_enu')
    if not isinstance(spawn, (list, tuple)) or len(spawn) < 3:
        raise SimulationCommandError('manifest spawn missing')
    return {'sysid': int(sysid), 'name': str(vehicle['name']),
            'endpoint': f'127.0.0.1:{match.group(1)}',
            'spawn_enu': tuple(float(v) for v in spawn[:3]),
            'camera_topic': vehicle.get('camera_topic'),
            'gps_interface': vehicle.get('gps_interface'),
            'gimbal_interface': vehicle.get('gimbal_interface')}


class SimulationCommandBridge:
    """Mission-command API on the existing simulation-only MAVLink path."""

    def __init__(self, fleet: dict, *, sysid: int, safety_config,
                 simulate: bool = False, enabled: bool = False,
                 transport_factory=None, evidence_dir: str | Path | None = None,
                 local_profile: Any = None, authorization: Any = None):
        if PHYSICAL_SAFETY != {"enabled": False, "command_enable": False, "dry_run": True}:
            raise SimulationCommandError('physical command path must remain fail-closed')
        if authorization is None:
            raise SimulationCommandError('simulation authorization token required')
        verdict = authorization.validate(fleet=fleet)
        if int(sysid) not in [int(v) for v in authorization.sysids]:
            raise SimulationCommandError('SYSID not authorized')
        if not simulate:
            raise SimulationCommandError('simulate flag required')
        self.vehicle = manifest_vehicle(fleet, sysid)
        self.sysid = self.vehicle['sysid']
        if local_profile is not None:
            import r1_local_sitl_profile as local_profile_module
            local_profile_module.allows(self.sysid, self.vehicle['endpoint'])
        self.safety = safety_config
        self.safety.validate()
        self.authorization = verdict
        self.transport_factory = transport_factory
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self.conn = None
        self.hub = None
        self.last_position_enu = None
        self.sent = []

    def _record(self, event: str, detail: dict) -> dict:
        record = {'event': event, 'sysid': self.sysid,
                  'vehicle': self.vehicle['name'], 'simulation_only': True,
                  'physical_safety': dict(PHYSICAL_SAFETY), **detail}
        if self.evidence_dir is not None:
            log(self.evidence_dir, record)
        return record

    def connect(self):
        if self.transport_factory is None:
            from pymavlink import mavutil as _mavutil
            self.transport_factory = lambda ep: _mavutil.mavlink_connection(
                "udpin:127.0.0.1:%d" % int(ep.split(':')[1]), source_system=250)
        self.conn = self.transport_factory(self.vehicle['endpoint'])
        self.hub = MessageHub(self.conn)
        hb = self.wait_heartbeat()
        return self._record('CONNECT', {'endpoint': self.vehicle['endpoint'],
                                        'heartbeat_sysid': hb.get_srcSystem()})

    def wait_heartbeat(self, timeout: float = 20.0):
        if self.hub is None:
            raise SimulationCommandError('bridge not connected')
        msg = self.hub.wait_for(
            lambda m: m.get_type() == 'HEARTBEAT' and int(m.get_srcSystem()) == self.sysid,
            timeout)
        if msg is None:
            raise SimulationCommandError('heartbeat timeout or wrong SYSID')
        return msg

    def heartbeat_ok(self, *, age_s: float = 0.0) -> bool:
        self.wait_heartbeat()
        return self.telemetry_fresh(age_s)

    def telemetry_fresh(self, age_s: float) -> bool:
        if not math.isfinite(float(age_s)) or float(age_s) > float(self.safety.telemetry_age_s):
            raise SimulationCommandError('stale or invalid telemetry')
        return True

    def battery_ok(self, ratio: float) -> bool:
        if not math.isfinite(float(ratio)) or float(ratio) <= float(self.safety.battery_reserve):
            raise SimulationCommandError('battery reserve violated')
        return True

    def separation_ok(self, own_enu, others: dict[int, tuple[float, float]], *,
                      own_altitude_m: float | None = None,
                      altitudes: dict[int, float] | None = None,
                      vertical_layer_m: float | None = None) -> bool:
        for other_sysid, other in others.items():
            if int(other_sysid) == self.sysid:
                continue
            d = math.hypot(float(own_enu[0]) - float(other[0]),
                           float(own_enu[1]) - float(other[1]))
            if d >= float(self.safety.separation_m):
                continue
            if (own_altitude_m is not None and altitudes is not None
                    and vertical_layer_m is not None
                    and int(other_sysid) in altitudes
                    and abs(float(own_altitude_m) - float(altitudes[int(other_sysid)]))
                    >= float(vertical_layer_m)):
                continue
            raise SimulationCommandError('minimum separation violated')
        return True

    def _geofence(self, x: float, y: float, alt_m: float) -> None:
        if not (GEOFENCE['xmin'] <= x <= GEOFENCE['xmax']
                and GEOFENCE['ymin'] <= y <= GEOFENCE['ymax']
                and GEOFENCE['zmin'] <= alt_m <= GEOFENCE['zmax']):
            raise SimulationCommandError('geofence or altitude limit violated')

    def _send_long(self, cmd, args, event: str):
        if self.conn is None or self.hub is None:
            raise SimulationCommandError('bridge not connected')
        self.sent.append({'command': cmd, 'args': args, 'sysid': self.sysid})
        self.conn.mav.command_long_send(self.sysid, 1, cmd, 0, *args)
        result = ack(self.hub, cmd, self.sysid)
        if result is None or int(result) != 0:
            raise SimulationCommandError(f'{event} command not accepted')
        return self._record(event, {'result': int(result), 'command': cmd})

    def set_guided(self) -> dict:
        if self.conn is None:
            raise SimulationCommandError('bridge not connected')
        self.conn.set_mode('GUIDED')
        return self._record('GUIDED', {'mode': 'GUIDED'})

    def arm(self) -> dict:
        cmd = mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM
        result = self._send_long(cmd, (1, 21196, 0, 0, 0, 0, 0), 'ARM_SIM')
        armed, _, _ = wait_armed(self.hub, self.sysid)
        if not armed:
            raise SimulationCommandError('armed state not verified')
        result['armed'] = True
        return result

    def takeoff(self, altitude_m: float) -> dict:
        if not 0 < float(altitude_m) <= GEOFENCE['zmax']:
            raise SimulationCommandError('takeoff altitude outside approved envelope')
        cmd = mavutil.mavlink.MAV_CMD_NAV_TAKEOFF
        return self._send_long(cmd, (0, 0, 0, 0, 0, 0, float(altitude_m)), 'TAKEOFF_SIM')

    def set_gimbal_nadir(self) -> dict:
        cmd = mavutil.mavlink.MAV_CMD_DO_MOUNT_CONTROL
        return self._send_long(cmd, (-90.0, 0.0, 0.0, 0, 0, 0,
                                     mavutil.mavlink.MAV_MOUNT_MODE_MAVLINK_TARGETING),
                               'GIMBAL_NADIR_SIM')

    def navigate_enu(self, x: float, y: float, altitude_m: float, *,
                     speed_ms: float = 10.0,
                     others: dict[int, tuple[float, float]] | None = None,
                     battery_ratio: float | None = None,
                     telemetry_age_s: float | None = None,
                      altitudes: dict[int, float] | None = None,
                      vertical_layer_m: float | None = None) -> dict:
        if not 0 < float(speed_ms) <= 10.0:
            raise SimulationCommandError('speed limit 10 m/s violated')
        self._geofence(float(x), float(y), float(altitude_m))
        self.separation_ok((x, y), others or {}, own_altitude_m=float(altitude_m),
                           altitudes=altitudes, vertical_layer_m=vertical_layer_m)
        if battery_ratio is not None:
            self.battery_ok(float(battery_ratio))
        if telemetry_age_s is not None:
            self.telemetry_fresh(float(telemetry_age_s))
        if self.conn is None:
            raise SimulationCommandError('bridge not connected')
        self.sent.append({'position_enu': (float(x), float(y), float(altitude_m)),
                          'sysid': self.sysid})
        self.conn.mav.set_position_target_local_ned_send(
            0, self.sysid, 1, mavutil.mavlink.MAV_FRAME_LOCAL_NED,
            POSITION_TYPE_MASK, float(y), float(x), -float(altitude_m),
            0, 0, 0, 0, 0, 0, 0, 0)
        return self._record('NAVIGATE_ENU', {'target_enu': (float(x), float(y), float(altitude_m)),
                                              'speed_ms': float(speed_ms)})

    def set_velocity_enu(self, vx: float, vy: float, vz: float = 0.0) -> dict:
        speed = math.sqrt(float(vx) ** 2 + float(vy) ** 2 + float(vz) ** 2)
        if not math.isfinite(speed) or speed > 10.0:
            raise SimulationCommandError('velocity exceeds 10 m/s')
        if self.conn is None:
            raise SimulationCommandError('bridge not connected')
        self.sent.append({'velocity_enu': (float(vx), float(vy), float(vz)), 'sysid': self.sysid})
        self.conn.mav.set_position_target_local_ned_send(
            0, self.sysid, 1, mavutil.mavlink.MAV_FRAME_LOCAL_NED,
            VELOCITY_TYPE_MASK, 0, 0, 0, float(vy), float(vx), -float(vz),
            0, 0, 0, 0, 0)
        return self._record('VELOCITY_ENU', {'velocity_enu': (float(vx), float(vy), float(vz))})

    def update_position_enu(self, x: float, y: float, altitude_m: float) -> None:
        self.last_position_enu = (float(x), float(y), float(altitude_m))

    def at_spawn(self, tolerance_m: float = 2.0) -> bool:
        if self.last_position_enu is None:
            return False
        sx, sy, _ = self.vehicle['spawn_enu']
        return math.hypot(self.last_position_enu[0] - sx,
                          self.last_position_enu[1] - sy) <= float(tolerance_m)

    def return_to_simulation_home(self, altitude_m: float = 15.0) -> dict:
        """Fly explicitly to the manifest spawn pad; never issue MAVLink RTL home."""
        sx, sy, _ = self.vehicle['spawn_enu']
        navigation = self.navigate_enu(float(sx), float(sy), float(altitude_m))
        return self._record('RETURN_TO_SPAWN',
                            {'target_enu': (float(sx), float(sy), float(altitude_m)),
                             'navigation': navigation.get('event'),
                             'rtl_command': False})

    def land(self, tolerance_m: float = 2.0) -> dict:
        if not self.at_spawn(float(tolerance_m)):
            raise SimulationCommandError('landing refused: not at manifest spawn pad')
        cmd = mavutil.mavlink.MAV_CMD_NAV_LAND
        return self._send_long(cmd, (0, 0, 0, 0, 0, 0, 0), 'LAND_SIM')

    def close(self):
        if self.hub is not None:
            self.hub.close()
        if self.conn is not None and hasattr(self.conn, 'close'):
            self.conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", action="store_true")
    ap.add_argument("--sysid", type=int, default=1)
    ap.add_argument("--aruco", type=int, default=9)
    ap.add_argument("--duration", type=int, default=120)
    ap.add_argument("--takeoff-timeout", type=float, default=60.0)
    ap.add_argument("--ground-truth", required=True)
    ap.add_argument("--evidence-dir", required=True)
    run(ap.parse_args())


if __name__ == "__main__":
    main()
