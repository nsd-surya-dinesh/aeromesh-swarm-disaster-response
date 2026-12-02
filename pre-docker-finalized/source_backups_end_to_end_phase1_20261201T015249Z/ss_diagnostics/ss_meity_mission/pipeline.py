#!/usr/bin/env python3
"""SS MEITY Forest Rescue â€” integrated mission adapter (SS-owned).

Reuses AeroMesh/SS components from the existing trees. Never sends MAVLink
commands; telemetry and camera input are read-only. Mesh forwarding is an
explicitly labelled simulator model. Optional direct external GCS transfer uses
a configurable TCP/UDP endpoint and is never represented as multi-hop delivery.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path("/home/surya/pushpak_native")
AEROMESH = Path("/mnt/c/Users/umash/aeromesh-swarm-disaster-response")
SIMTOOLS = Path("/mnt/c/Users/umash/robotics-sim-agent")
for p in (str(AEROMESH), str(SIMTOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mission_core import (ned_to_enu, roi_identity_map, fresh_value,
                          battery_state, build_mission_state as core_build_mission_state,
                          cbba_consume, build_network_nodes, validate_observation,
                          GuardedMissionExecutionEngine)
from control_panel import ControlPanel
from delivery_metrics import (latency_measurement, validate_hops,
                              aggregate_delivery_metrics, latency_summary)
from delivery_evidence import (EXTERNAL_ENDPOINT_CONNECTED,
                               INDEPENDENTLY_VERIFIED, build_delivery_evidence,
                               verify_receiver_journal_receipt)
from clock_sync import ClockSyncEvidence
from gcs_config import TrustPolicy, load_json_object, resolve_gcs_config
from gcs_transport import ExternalGcsSender
from mesh_transport import MeshTransport
from transfer_protocol import encode_transfer
import r1_manifest_adapter as manifest_adapter
import r1_runtime_manifest as runtime_manifest
import r1_phase1_integration as phase1
import r1_survey_integration as survey
import r1_meity_config as meity
import r1_runtime_safety as runtime_safety
import r1_phase5_external_inputs as ext_inputs
import r1_executor_boundary as executor_boundary
import r1_four_uav_coordination as coordination
import r1_genuine_task_lifecycle as lifecycle
import sim_command_bridge as sim_command
import r1_local_sitl_profile as local_sitl_profile
import r1_weighted_evaluation as weighted_evaluation
import r1_command_safety_gate as command_safety
import r1_ai_detection_integration as ai_detection
import r1_terrain_enu_mission_integration as terrain_enu
import r1_mesh_relay_mission_integration as mesh_relay
import r1_relay_integration as relay_integration
import r1_battery_mission_manager as battery_manager

MISSION_COMMANDS_ENABLED = False  # simulation-only mission command path, default disabled
CLIMB_GATE = None  # injected verified-takeoff gate; fail-closed when commands are enabled
AI_DETECTION_CONTEXT = None  # injected genuine detection context; GT only for offline tests
TERRAIN_ENU_CONTEXT = None  # injected approved terrain/ENU context; no fixed-height fallback
MESH_RELAY_CONTEXT = None  # injected dynamic relay/GCS evidence context
BATTERY_MANAGER = None  # injected battery-aware allocation/return-home context

MISSION_MIN_RELAYS = 1
RELAY_UAV_ID = 1  # deterministic SS role choice; no flight commands
LOCAL_GCS_PORT = 49173


def endpoint_port(endpoint: str) -> int:
    """Derive a localhost port from a manifest endpoint; no static port table."""
    import re
    match = re.match(r'^(?:udp:)?127\.0\.0\.1:(\d+)$', str(endpoint))
    if not match:
        raise ValueError(f'not a localhost endpoint: {endpoint}')
    return int(match.group(1))


def sim_command_bridges(fleet: dict, safety_config, sysids: list[int],
                        evidence_dir: Path, authorization=None) -> list:
    """Create guarded simulation bridges only with explicit local authorization."""
    if authorization is None or not fleet.get('runtime_manifest'):
        return []
    try:
        profile = local_sitl_profile.active_context()
    except local_sitl_profile.LocalProfileError:
        return []
    if not profile.get('enabled') or any(int(s) not in profile['sysids'] for s in sysids):
        return []
    bridges = [sim_command.SimulationCommandBridge(
        fleet, sysid=int(sysid), safety_config=safety_config,
        simulate=True, evidence_dir=evidence_dir, local_profile=profile,
        authorization=authorization) for sysid in sysids]
    return [command_safety.GuardedCommandBridge(
        bridge, fleet=fleet, safety_config=safety_config,
        organizer_fragment=APPROVED_ORGANIZER_FRAGMENT) for bridge in bridges]


APPROVED_SCENARIO = ROOT / "uavsim/scenarios/forest_rescue.yaml"
APPROVED_SCENARIO_SHA256 = "05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a"
APPROVED_ORGANIZER_FRAGMENT = ROOT / "uavsim/worlds/fragments/roi_forest.yaml"
PHASE1_ARCHIVE_PATH = None  # operator supplies organizer .tar.gz path after uavsim down


def finalize_phase1_evidence(bridge, archive_path):
    """Interface 7: preflight archive, reference it untouched, then finalize Â§7 logs."""
    preflight = ext_inputs.validate_archive_preflight(archive_path)
    reference = bridge.reference_archive(archive_path)
    manifest = bridge.finalize()
    return manifest, reference, preflight


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_ground_truth(run_dir: Path) -> dict:
    run_dir = Path(run_dir)
    gt_path = run_dir / "ground_truth.json" if run_dir.suffix != ".json" else run_dir
    if not gt_path.exists():
        raise FileNotFoundError("ground truth not found: %s" % gt_path)
    gt = json.loads(gt_path.read_text())
    rois = gt.get("rois", [])
    aruco_to_roi, activation = roi_identity_map(gt)
    return {"path": str(gt_path), "rois": rois,
            "activation": activation, "aruco_to_roi": aruco_to_roi}


def latest_run_dir() -> Path:
    runs = sorted((ROOT / "uavsim" / "uavsim_runs").glob("ss_*"))
    if not runs:
        raise RuntimeError("no uavsim run directory found")
    return runs[-1]


def build_mission_state(gt: dict, positions: dict | None = None,
                        battery: dict | None = None, now=None,
                        sysids=None) -> tuple:
    """Convert NED telemetry to ENU and build state with dynamic relay selection.

    Telemetry stores (value, timestamp); unwrap that before coordinate conversion.
    """
    positions_enu = {}
    for k, v in (positions or {}).items():
        value = v[0] if (isinstance(v, tuple) and len(v) == 2
                         and isinstance(v[1], (int, float))) else v
        positions_enu[k] = ned_to_enu(value)
    return core_build_mission_state(gt, positions_enu, battery, now=now,
                                    min_relays=MISSION_MIN_RELAYS,
                                    sysids=sysids)


def detect(frame: bytes, encoding: str, width: int | None = None,
           height: int | None = None):
    """Genuine OpenCV ArUco detection on a raw image payload.

    Production callers supply ROS width/height. The byte count must match those
    dimensions exactly; no 4:3 shape is invented when metadata is absent.
    """
    import cv2
    import numpy as np

    if encoding not in ("rgb8", "bgr8", "mono8"):
        return [], None
    if (not isinstance(width, int) or isinstance(width, bool) or width <= 0
            or not isinstance(height, int) or isinstance(height, bool) or height <= 0):
        return [], None
    arr = np.frombuffer(frame, dtype=np.uint8)
    channels = 3 if encoding in ("rgb8", "bgr8") else 1
    if arr.size != width * height * channels:
        return [], None
    image = arr.reshape((height, width, channels)) if channels == 3 else arr.reshape((height, width))
    if encoding == "rgb8":
        image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    params = cv2.aruco.DetectorParameters()
    # Verified on a genuine detect-8 frame where the marker was visibly present
    # but OpenCV's defaults returned no ID.
    params.adaptiveThreshWinSizeMin = 5
    params.adaptiveThreshWinSizeMax = 5
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_NONE
    params.minMarkerPerimeterRate = 0.01
    detector = cv2.aruco.ArucoDetector(dictionary, params)
    corners, ids, _ = detector.detectMarkers(image)
    if ids is None:
        return [], image
    out = []
    for i, mid in enumerate(ids.flatten().tolist()):
        out.append((int(mid), [[round(float(x), 1), round(float(y), 1)]
                               for x, y in corners[i].reshape(4, 2)]))
    return out, image


def observation_event(uav_id: int, frame_sha: str, sim_time: float,
                      marker_id: int, corners: list, activation: float,
                      frame_seq: int, session: str, roi_id: str,
                      gps: dict | None = None, image_path: str | None = None,
                      confidence: float | None = None, camera_id: int = 0,
                      topic: str | None = None, encoding: str | None = None,
                      image_size: tuple | None = None, step: int | None = None,
                      preview_path: str | None = None,
                      preview_sha: str | None = None) -> dict:
    accepted = sim_time >= activation
    event_id = _sha(("%s|%d|%d|%s|%d|%s" %
                     (session, uav_id, frame_seq, frame_sha, marker_id, roi_id)).encode())[:32]
    return {
        "schema_version": 1,
        "event_id": event_id,
        "observation_id": event_id,
        "session_id": session,
        "simulation_time_s": float(sim_time),
        "uav_id": uav_id,
        "camera_id": camera_id,
        "frame_sequence": frame_seq,
        "aruco_id": marker_id,
        "roi_id": roi_id,
        "model_identity": "ARUCO_MARKER_%d" % marker_id,
        "raw_observation_sha256": frame_sha,
        "original_image": ({"path": image_path, "sha256": frame_sha,
                            "encoding": encoding,
                            "width": image_size[0] if image_size else None,
                            "height": image_size[1] if image_size else None}
                           if image_path else None),
        "preview_image": ({"path": preview_path, "sha256": preview_sha}
                          if preview_path else None),
        "gps": gps,
        "detection_confidence": confidence,
        "confidence_status": "NOT_AVAILABLE" if confidence is None else "PROVIDED",
        "source_provenance": {
            "source": "opencv_aruco_image_detection",
            "dictionary": "DICT_4X4_50",
            "corners": corners,
            "activation_time_s": activation,
            "topic": topic,
            "encoding": encoding,
            "frame_step": step,
        },
        "association_status": "ASSOCIATED" if accepted else "REJECTED_PRE_ACTIVATION",
        "validation_status": "VALID" if accepted else "REJECTED",
        "rejection_reason": None if accepted else "sim_time %.3f < activation %.3f" % (sim_time, activation),
        "created_by_component": "ss_meity_mission.pipeline",
    }


def process_camera_frame(data: bytes, encoding: str, topic: str,
                         camera_index: int, frame_seq: int, sim_time: float,
                         session: str, gt: dict, evidence_dir: Path,
                         gps: dict | None = None, width: int = 640,
                         height: int = 480, step: int | None = None,
                         uav_id: int | None = None,
                         detection_context=None,
                         allow_ground_truth: bool = False) -> list:
    """Process one genuine camera frame into validated observation records.

    This exact function is used by the ROS callback and deterministic offline
    integration tests.  Raw input bytes are retained under their own SHA256;
    PNG previews are stored and hashed separately.
    """
    evidence_dir = Path(evidence_dir)
    callback_wall_time = time.time()
    callback_monotonic = time.monotonic()
    sha = _sha(data)
    detector_started_wall_time = time.time()
    detector_started_monotonic = time.monotonic()
    markers, image = detect(data, encoding, width, height)
    detector_completed_wall_time = time.time()
    detector_completed_monotonic = time.monotonic()
    if not markers:
        return []
    decoded_size = (int(image.shape[1]), int(image.shape[0]))
    det_dir = evidence_dir / "detections"
    det_dir.mkdir(parents=True, exist_ok=True)
    sid = int(uav_id) if uav_id is not None else int(camera_index) + 1
    stem = "uav%d_frame%d_%s" % (sid, frame_seq, sha[:12])
    raw_path = det_dir / (stem + ".raw")
    preview_path = det_dir / (stem + ".png")
    raw_path.write_bytes(data)
    preview_sha = None
    if image is not None:
        import cv2
        cv2.imwrite(str(preview_path), image)
        preview_sha = _sha(preview_path.read_bytes())
    events = []
    for marker_id, corners in markers:
        if detection_context is not None:
            roi_id, activation = detection_context.identity_for(marker_id, sim_time)
            known = True
            identity_source = "GENUINE_AI_DETECTION"
        elif allow_ground_truth:
            known = marker_id in gt["activation"] and marker_id in gt["aruco_to_roi"]
            activation = float(gt["activation"].get(marker_id, float("inf")))
            roi_id = gt["aruco_to_roi"].get(marker_id, "unknown_aruco_%d" % marker_id)
            identity_source = "OFFLINE_GROUND_TRUTH_COMPATIBILITY"
        else:
            raise RuntimeError("DETECTION_UNAVAILABLE: organizer ground truth is offline/test compatibility only")
        ev = observation_event(
            sid, sha, sim_time, marker_id, corners, activation,
            frame_seq, session, roi_id, gps=gps, image_path=str(raw_path),
            confidence=None, camera_id=camera_index, topic=topic,
            encoding=encoding, image_size=decoded_size, step=step,
            preview_path=str(preview_path) if preview_sha else None,
            preview_sha=preview_sha)
        ev["callback_wall_time"] = callback_wall_time
        ev["callback_monotonic"] = callback_monotonic
        ev["detector_started_wall_time"] = detector_started_wall_time
        ev["detector_started_monotonic"] = detector_started_monotonic
        ev["detector_completed_wall_time"] = detector_completed_wall_time
        ev["detector_completed_monotonic"] = detector_completed_monotonic
        ev["detection_completed_wall_time"] = detector_completed_wall_time
        ev["detection_completed_monotonic"] = detector_completed_monotonic
        ev["detection_monotonic"] = detector_completed_monotonic
        ev["detector_completed_sim_time"] = None
        ev["detector_clock_source"] = "WALL_TIME"
        ev["detection_completion_status"] = "WALL_RECORDED_SIM_UNAVAILABLE"
        ev["capture_wall_time"] = detector_completed_wall_time
        ev["capture_monotonic"] = detector_completed_monotonic
        ev["detector_parameters"] = {
            "dictionary": "DICT_4X4_50",
            "adaptiveThreshWinSizeMin": 5,
            "adaptiveThreshWinSizeMax": 5,
            "cornerRefinementMethod": "CORNER_REFINE_NONE",
            "minMarkerPerimeterRate": 0.01,
        }
        identity_map = (detection_context.aruco_to_roi if detection_context is not None
                        else gt["aruco_to_roi"])
        activation_map = (detection_context.activation if detection_context is not None
                          else gt["activation"])
        valid, reason = validate_observation(
            ev, activation_map, sim_now=sim_time,
            aruco_to_roi=identity_map, require_gps=True,
            require_corners=True, image_size=decoded_size)
        if not valid:
            ev["validation_status"] = "REJECTED"
            ev["rejection_reason"] = reason
            if not known:
                ev["association_status"] = "REJECTED_UNKNOWN_MARKER"
            elif reason == "pre_activation":
                ev["association_status"] = "REJECTED_PRE_ACTIVATION"
        ev["roi_identity_source"] = identity_source
        events.append(ev)
    return events


def cbba_assign(ms: object, events: list, gt: dict, engine, mission_id: str,
                battery: dict | None = None, sim_now: float | None = None,
                now: float | None = None, seen_event_ids=None,
                strict_evidence: bool = True, detection_context=None,
                allow_ground_truth: bool = False) -> dict:
    """Run detection-derived CBBA and write assignments into the engine."""
    if detection_context is None and not allow_ground_truth:
        raise RuntimeError("DETECTION_UNAVAILABLE: production ROI identity requires genuine detection evidence")
    roi_map = (detection_context.aruco_to_roi if detection_context is not None
               else gt["aruco_to_roi"])
    activation_map = (detection_context.activation if detection_context is not None
                      else gt["activation"])
    return cbba_consume(ms, events, roi_map, engine, mission_id,
                        activation_map, battery_store=battery or {},
                        sim_now=sim_now, now=now, seen_event_ids=seen_event_ids,
                        strict_evidence=strict_evidence)


class LocalReceiver:
    """Local integration-loopback receiver; NOT external GCS delivery."""
    def __init__(self, journal: Path, port: int = LOCAL_GCS_PORT):
        self.journal = journal
        self.port = port
        self.proc = None
        self.sock = None

    def start(self):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        code = r'''
import socket,sys,json,hashlib,time,os
port=int(sys.argv[1]); journal=sys.argv[2]
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(("127.0.0.1",port)); s.settimeout(1.0)
seen=set(); start=time.time()
while time.time()-start<150:
    try: data,addr=s.recvfrom(65535)
    except socket.timeout: continue
    try: obj=json.loads(data.decode())
    except Exception: continue
    mid=obj.get("id")
    if mid in seen: continue
    seen.add(mid)
    with open(journal,"a") as f:
        f.write(json.dumps({"type":"RECEIPT_LOCAL_LOOPBACK","id":mid,"event_id":obj.get("event_id"),
            "uav_id":obj.get("uav_id"),"roi_id":obj.get("roi_id"),
            "frame_sha256":obj.get("frame_sha256"),"payload_sha256":hashlib.sha256(data).hexdigest(),
            "receiver_pid":os.getpid(),"wall_time":time.time(),"sim_time_s":obj.get("sim_time_s"),
            "source_addr":list(addr),"transport":"LOCAL_INTEGRATION_LOOPBACK"})+"\n")
    if obj.get("final"): break
s.close()
'''
        script = self.journal.parent / "_local_receiver.py"
        script.write_text(code)
        self.proc = subprocess.Popen([sys.executable, str(script), str(self.port), str(self.journal)])
        time.sleep(0.8)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(self, payload: dict):
        data = json.dumps(payload, sort_keys=True).encode()
        self.sock.sendto(data, ("127.0.0.1", self.port))
        return _sha(data)

    def stop(self):
        try:
            self.send({"id": "final", "final": True})
        except Exception:
            pass
        if self.sock:
            self.sock.close()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


TELEMETRY_BIND_HISTORY: list[dict] = []
_TELEMETRY_HISTORY_LOCK = threading.Lock()


TELEMETRY_POLL_S = 0.05
RECEIVER_STALL_WATCHDOG_S = 1.0
MAX_RECEIVER_JOIN_S = 2.0
MAX_SOCKET_CLOSE_S = 0.5


def _socket_for_connection(conn):
    """Return the underlying socket for nonblocking select, when available."""
    return getattr(conn, 'port', None)


def passive_telemetry(battery: dict, positions: dict, gps: dict,
                      stop: threading.Event, ports: list[int] | None = None,
                      diagnostics: dict | None = None,
                      attitude: dict | None = None):
    """Read-only MAVLink telemetry receiver with explicit bind diagnostics.

    Transport behaviour is unchanged: messages are keyed by ``srcSystem`` and
    stored as ``(value, wall_time)``. All manifest ports are polled with
    ``select()`` and a bounded timeout, so a silent socket cannot block the
    others. A watchdog records receiver-wide stalls explicitly.
    """
    from pymavlink import mavutil
    diag = diagnostics if diagnostics is not None else {}
    lock = diag.setdefault('_lock', threading.Lock())
    binds = diag.setdefault('binds', {})
    port_observations = diag.setdefault('ports', {})
    post_bind_errors = diag.setdefault('post_bind_errors', {})
    watchdog = diag.setdefault('watchdog', {
        'last_progress_wall_time': time.time(),
        'last_progress_monotonic': time.monotonic(),
        'stall_count': 0,
        'stall_events': [],
        'poll_timeout_s': TELEMETRY_POLL_S,
        'watchdog_s': RECEIVER_STALL_WATCHDOG_S,
    })
    conns = {}
    sockets = {}
    for port in (ports or []):
        entry = {'port': int(port), 'bound': False, 'error': None,
                 'attempt_wall_time': time.time()}
        try:
            conn = mavutil.mavlink_connection(
                "udpin:127.0.0.1:%d" % int(port), timeout=0.05)
            conns[int(port)] = conn
            sock = _socket_for_connection(conn)
            if sock is not None:
                try:
                    sock.setblocking(False)
                except Exception:
                    pass
                sockets[sock] = int(port)
            entry['bound'] = True
        except Exception as exc:
            entry['error'] = repr(exc)
        with lock:
            binds[str(int(port))] = dict(entry)
        with _TELEMETRY_HISTORY_LOCK:
            TELEMETRY_BIND_HISTORY.append(dict(entry))
            if len(TELEMETRY_BIND_HISTORY) > 200:
                del TELEMETRY_BIND_HISTORY[:-200]
    try:
        while not stop.is_set():
            try:
                ready, _, _ = select.select(
                    list(sockets.keys()), [], [], TELEMETRY_POLL_S)
            except Exception as exc:
                with lock:
                    errors = post_bind_errors.setdefault('select', [])
                    errors.append({'error': repr(exc), 'wall_time': time.time()})
                    if len(errors) > 25:
                        del errors[:-25]
                time.sleep(TELEMETRY_POLL_S)
                continue
            progressed = False
            for sock in ready:
                port = sockets[sock]
                conn = conns.get(port)
                if conn is None:
                    continue
                try:
                    msg = conn.recv_msg()
                    if msg is None:
                        continue
                    sid = int(msg.get_srcSystem())
                    msg_type = str(msg.get_type())
                    with lock:
                        stats = port_observations.setdefault(str(int(port)), {
                            'sysids': set(), 'types': set(), 'type_counts': {},
                            'last_received_wall_time': None, 'message_count': 0,
                            'consecutive_errors': 0})
                        stats['sysids'].add(sid)
                        stats['types'].add(msg_type)
                        stats['type_counts'][msg_type] = int(
                            stats['type_counts'].get(msg_type, 0)) + 1
                        stats['last_received_wall_time'] = time.time()
                        stats['message_count'] += 1
                        stats['consecutive_errors'] = 0
                        watchdog['last_progress_wall_time'] = time.time()
                        watchdog['last_progress_monotonic'] = time.monotonic()
                    progressed = True
                    if msg_type == "SYS_STATUS":
                        battery[sid] = (float(msg.battery_remaining) / 100.0, time.time())
                    elif msg_type == "LOCAL_POSITION_NED":
                        positions[sid] = ((float(msg.x), float(msg.y), float(msg.z)), time.time())
                    elif msg_type == "ATTITUDE" and attitude is not None:
                        attitude[sid] = ({
                            "type": "ATTITUDE", "sysid": sid,
                            "q1": float(msg.q1), "q2": float(msg.q2),
                            "q3": float(msg.q3), "q4": float(msg.q4),
                            "time_boot_ms": int(getattr(msg, "time_boot_ms", 0)),
                            "capture_wall_time": time.time()}, time.time())
                    elif msg_type == "GPS_RAW_INT":
                        gps[sid] = ({"lat": int(msg.lat), "lon": int(msg.lon),
                                     "lat_deg": int(msg.lat) / 1e7,
                                     "lon_deg": int(msg.lon) / 1e7,
                                     "alt": int(msg.alt), "fix_type": int(msg.fix_type),
                                     "satellites_visible": int(msg.satellites_visible),
                                     "telemetry_sim_time_s": int(msg.time_usec) / 1e6,
                                     "source": "MAVLINK_GPS_RAW_INT"}, time.time())
                except (BlockingIOError, socket.timeout):
                    continue
                except Exception as exc:
                    with lock:
                        errors = post_bind_errors.setdefault(str(int(port)), [])
                        errors.append({'error': repr(exc), 'wall_time': time.time()})
                        if len(errors) > 25:
                            del errors[:-25]
                        stats = port_observations.setdefault(str(int(port)), {})
                        stats['consecutive_errors'] = int(
                            stats.get('consecutive_errors', 0)) + 1
            with lock:
                if not progressed:
                    since = time.monotonic() - float(
                        watchdog.get('last_progress_monotonic', time.monotonic()))
                    if since > RECEIVER_STALL_WATCHDOG_S:
                        event = {
                            'wall_time': time.time(),
                            'monotonic': time.monotonic(),
                            'since_last_progress_s': round(since, 3),
                            'last_received': {
                                p: port_observations.get(str(int(p)), {}).get(
                                    'last_received_wall_time')
                                for p in (ports or [])},
                        }
                        event['message_counts'] = {
                            p: port_observations.get(str(int(p)), {}).get('message_count', 0)
                            for p in (ports or [])}
                        watchdog['stall_events'].append(event)
                        if len(watchdog['stall_events']) > 25:
                            del watchdog['stall_events'][:-25]
                        watchdog['stall_count'] = int(watchdog.get('stall_count', 0)) + 1
                        watchdog['last_progress_wall_time'] = time.time()
                        watchdog['last_progress_monotonic'] = time.monotonic()
    finally:
        closed, close_errors = 0, []
        for port, conn in conns.items():
            deadline = time.monotonic() + MAX_SOCKET_CLOSE_S
            try:
                conn.close()
                closed += 1
            except Exception as exc:
                close_errors.append({'port': int(port), 'error': repr(exc)})
            if time.monotonic() > deadline:
                close_errors.append({'port': int(port), 'error': 'close deadline exceeded'})
        with lock:
            diag['receiver_shutdown'] = {
                'closed_sockets': closed,
                'expected_sockets': len(conns),
                'close_errors': close_errors[:25],
                'complete': closed == len(conns) and not close_errors,
                'wall_time': time.time()}


def stop_passive_telemetry(stop, thread, *, timeout_s: float = MAX_RECEIVER_JOIN_S) -> dict:
    """Bounded receiver stop: signal, join, never block mission teardown."""
    stop.set()
    joined = True
    if thread is not None:
        thread.join(timeout=max(0.0, float(timeout_s)))
        joined = not thread.is_alive()
    return {'signal_set': True, 'joined': joined,
            'timeout_s': float(timeout_s), 'complete': joined}


def telemetry_diagnostics_summary(diag: dict | None) -> dict:
    """Bounded, JSON-safe receiver diagnostics for a run summary."""
    diag = diag or {}
    ports = {}
    for key, stats in (diag.get('ports') or {}).items():
        ports[str(int(key))] = {
            'sysids': sorted(int(x) for x in stats.get('sysids', set())),
            'types': sorted(str(x) for x in stats.get('types', set())),
            'message_count': int(stats.get('message_count', 0)),
            'last_received_wall_time': stats.get('last_received_wall_time'),
            'consecutive_errors': int(stats.get('consecutive_errors', 0))}
    watchdog = dict(diag.get('watchdog') or {})
    watchdog['stall_events'] = list(watchdog.get('stall_events') or [])[-10:]
    return {'bound_ports': sorted(int(k) for k in (diag.get('binds') or {})
                                  if (diag['binds'][k] or {}).get('bound')),
            'ports': ports, 'receiver_watchdog': watchdog,
            'post_bind_errors': {str(k): list(v)[-5:] for k, v in
                                 (diag.get('post_bind_errors') or {}).items()},
            'receiver_shutdown': dict(diag.get('receiver_shutdown') or {})}


def deliver_observation(ev: dict, image: bytes, mesh, external_sender,
                        panel, phase1_bridge=None) -> dict:
    """Run the <=100 m mesh model and optional direct external GCS separately."""
    packet_id = "pkt-%s" % ev["observation_id"]
    metadata = {"observation_id": ev["observation_id"], "event_id": ev["event_id"],
                "uav_id": ev["uav_id"], "roi_id": ev["roi_id"],
                "aruco_id": ev["aruco_id"], "gps": ev.get("gps"),
                "sim_time_s": ev.get("simulation_time_s"),
                "wall_time": ev.get("detector_completed_wall_time"),
                "detection_completed_wall_time": ev.get("detector_completed_wall_time"),
                "detection_monotonic": ev.get("detector_completed_monotonic"),
                "clock_domain": "WALL_TIME",
                "corners": ev.get("source_provenance", {}).get("corners")}
    mesh_results = []
    if mesh is not None and mesh_relay.enabled() and MESH_RELAY_CONTEXT is not None:
        authoritative = MESH_RELAY_CONTEXT.deliver(
            mesh=mesh, observation=ev, image=image, packet_id=packet_id,
            detection_wall_time=float(ev.get('detector_completed_wall_time') or time.time()),
            created_wall_time=time.time())
        mesh_results = [{
            'status': ('MODEL_DELIVERED'
                       if authoritative['forward'].get('status') == 'DELIVERED'
                       else authoritative['forward'].get('status', 'NO_ROUTE')),
            'hop_events': authoritative['forward'].get('hop_events', [])}]
        for hop in mesh_results[0]['hop_events']:
            panel.record_hop(hop)
    elif mesh is not None:
        frames = encode_transfer(packet_id, image, metadata, chunk_bytes=32768)
        for index, frame in enumerate(frames):
            result = mesh.send(frame, "uav%d" % ev["uav_id"], "GCS")
            mesh_results.append(result)
            panel.record_transfer_progress({
                "packet_id": packet_id, "chunk_id": frame.get("chunk_id"),
                "received": index + 1 if result.get("status") == "MODEL_DELIVERED" else index,
                "expected": len(frames), "status": result.get("status"),
                "source": "MESH_SIMULATOR_MODEL",
                "measurement_class": "SIMULATION_MODEL", "wall_time": time.time()})
            for hop in result.get("hop_events", []):
                panel.record_hop(hop)
            if phase1_bridge is not None:
                phase1_bridge.comms_from_hops(
                    result.get("hop_events", []),
                    sim_time=float(ev.get("simulation_time_s", 0.0)))
    mesh_status = ("MODEL_DELIVERED" if mesh_results and all(
        r.get("status") == "MODEL_DELIVERED" for r in mesh_results)
        else next((r.get("status") for r in mesh_results
                   if r.get("status") != "MODEL_DELIVERED"), "NO_ROUTE"))
    external_result = None
    latency = None
    if external_sender is not None:
        queue_timestamp = time.time()
        packet_created = time.time()
        external_result = external_sender.send(ev, image, packet_id=packet_id)
        panel.record_transfer_progress({
            "packet_id": packet_id,
            "received": external_result.get("chunks", 0)
                        if external_result.get("status") == "ACK_CORRELATED" else 0,
            "expected": external_result.get("chunks"),
            "status": external_result.get("status"),
            "source": "EXTERNAL_GCS_PROTOCOL",
            "measurement_class": external_result.get("endpoint_class", "UNKNOWN"),
            "wall_time": time.time()})
        delivery_evidence = None
        independent_receipt = None
        receipt_error = None
        if external_result.get("status") == "ACK_CORRELATED":
            ack_receipt = {
                "packet_id": packet_id,
                "transfer_id": external_result.get("transfer_id"),
                "attempt_nonce": external_result.get("attempt_nonce"),
                "destination_id": external_result.get("destination_id"),
                "receiver_id": external_result.get("receiver_id"),
                "observation_id": ev["observation_id"],
                "uav_id": ev.get("uav_id"),
                "source_node": "uav%d" % int(ev.get("uav_id", 0)),
                "payload_valid": False, "image_valid": False,
                "payload_sha256_computed": external_result.get("payload_sha256"),
                "image_sha256_computed": external_result.get("image_sha256"),
                "receiver_wall_time": external_result.get("gcs_received_wall_time"),
                "reassembled_wall_time": external_result.get("reassembled_wall_time"),
                "validated_wall_time": external_result.get("validated_wall_time"),
                "persisted_wall_time": external_result.get("persisted_wall_time"),
                "expires_time": external_result.get("packet_expires_wall_time"),
                "clock_source": "WALL_TIME",
                "receipt_verification": "ACK_EMBEDDED_NOT_INDEPENDENT",
                "source": "ACK_EMBEDDED_RECEIPT",
            }
            if external_result.get("endpoint_class") == "EXTERNAL_GCS":
                try:
                    config = external_sender.config
                    if not config.receiver_evidence_journal or not config.anchor_trust_root_id:
                        raise ValueError("independent receiver journal and trust root are required")
                    independent_receipt = verify_receiver_journal_receipt(
                        external_result, config.receiver_evidence_journal,
                        image_dir=config.receiver_image_dir,
                        chunk_bytes=config.chunk_bytes,
                        anchor_attestation_path=config.anchor_attestation_path,
                        anchor_verifier=config.anchor_verifier,
                        expected_trust_root_id=config.anchor_trust_root_id,
                        evaluation_time=external_result.get("sender_correlated_wall_time"),
                        ack_max_age_s=config.ack_max_age_s)
                except Exception as exc:
                    receipt_error = {"type": type(exc).__name__, "error": str(exc)}
            receipt_for_panel = (independent_receipt["receipt"] if independent_receipt
                                 else ack_receipt)
            panel.record_gcs_receipt(receipt_for_panel)
            panel.record_gcs_ack(external_result)
            receipt_valid = bool(independent_receipt) or (
                external_result.get("endpoint_class") == "LOCALHOST_GCS")
            latency = latency_measurement(
                ev["detector_completed_wall_time"],
                external_result.get("packet_created_wall_time", packet_created),
                (independent_receipt["receipt"]["persisted_wall_time"]
                 if independent_receipt else external_result["gcs_received_wall_time"]),
                external_result["ack_sent_wall_time"],
                queue_timestamp=ev.get("queue_timestamp", queue_timestamp),
                first_send_timestamp=external_result.get("first_send_wall_time"),
                reassembly_timestamp=external_result.get("reassembled_wall_time"),
                validation_timestamp=external_result.get("validated_wall_time"),
                sender_correlated_timestamp=external_result.get("sender_correlated_wall_time"),
                clock_domain="WALL_TIME",
                endpoint_class=external_result.get("endpoint_class"),
                measurement_class=("LOCALHOST_INTEGRATION"
                                   if external_result.get("endpoint_class") == "LOCALHOST_GCS"
                                   else "EXTERNAL_RECEIPT_VERIFIED" if independent_receipt
                                   else "EXTERNAL_ENDPOINT_VERIFICATION"),
                clock_synchronized=external_result.get("clock_synchronized"),
                packet_id=packet_id,
                clock_evidence=external_result.get("clock_evidence"),
                measurement_time=external_result.get("sender_correlated_wall_time"),
                receipt_valid=receipt_valid)
            panel.set_latency(latency)
            if independent_receipt:
                delivery_evidence = build_delivery_evidence(
                    external_result, evidence_class=external_result.get("evidence_class"),
                    receiver_record=independent_receipt["receipt"],
                    receiver_journal_records=independent_receipt["journal_records"],
                    persisted_image=independent_receipt["image"],
                    chunk_bytes=external_sender.config.chunk_bytes,
                    anchor_attestation=independent_receipt["anchor_attestation"],
                    anchor_verifier=external_sender.config.anchor_verifier,
                    expected_trust_root_id=external_sender.config.anchor_trust_root_id,
                    evaluation_time=external_result.get("sender_correlated_wall_time"),
                    ack_max_age_s=external_sender.config.ack_max_age_s)
            else:
                delivery_evidence = build_delivery_evidence(
                    external_result, evidence_class=external_result.get("evidence_class"))
    record = {"event_id": ev["event_id"],
              "observation_id": ev["observation_id"],
              "uav_id": ev.get("uav_id"),
              "source_node": "uav%d" % int(ev.get("uav_id", 0)),
              "detection_completed_wall_time": ev.get("detector_completed_wall_time"),
              "detection_completed_monotonic": ev.get("detector_completed_monotonic"),
              "packet_id": packet_id,
              "mesh_model": {"status": mesh_status,
                             "classification": "SIMULATOR_MODEL",
                             "chunks": len(mesh_results),
                             "runtime_forwarding_verified": False},
              "external_direct": external_result,
              "direct_ack_correlated": bool(
                  external_result and external_result.get("status") == "ACK_CORRELATED"),
              "localhost_gcs_verified": bool(
                  delivery_evidence and delivery_evidence.get("evidence_state")
                  in ("LOCALHOST_TESTED", "CONTAINER_TESTED")),
              "external_endpoint_connected": bool(
                  delivery_evidence and delivery_evidence.get("evidence_state")
                  == EXTERNAL_ENDPOINT_CONNECTED),
              "external_receipt_verified": bool(independent_receipt),
               "receipt_verification_error": receipt_error,
               "external_delivery_verified": bool(
                  delivery_evidence and delivery_evidence.get("evidence_state")
                  == INDEPENDENTLY_VERIFIED),
              "delivery_evidence": delivery_evidence,
              "latency": latency}
    panel.record_delivery(record)
    return record


def _run_live(duration_s: int, evidence_dir: Path, ground_truth: str | None = None,
              external_sender=None, safety_config=None, fleet=None,
              executor_context=None, allow_ground_truth: bool = False,
              authorization=None):
    if safety_config is None:
        raise RuntimeError("operator safety configuration required; G11 thresholds not supplied")
    safety_config.validate()
    if ground_truth is not None and not allow_ground_truth:
        raise RuntimeError("DETECTION_UNAVAILABLE: organizer ground truth is offline/test compatibility only")
    if ai_detection.enabled() and AI_DETECTION_CONTEXT is None:
        raise RuntimeError('DETECTION_UNAVAILABLE: genuine camera/inference detection context required')
    if terrain_enu.enabled() and TERRAIN_ENU_CONTEXT is None:
        raise RuntimeError('TERRAIN_INPUT_UNAVAILABLE: approved terrain/ENU context required')
    if mesh_relay.enabled() and MESH_RELAY_CONTEXT is None:
        raise RuntimeError('COMMUNICATION_INPUT_UNAVAILABLE: genuine relay/GCS evidence context required')
    if battery_manager.enabled() and BATTERY_MANAGER is None:
        raise RuntimeError('BATTERY_INPUT_UNAVAILABLE: operator power model and genuine battery evidence required')
    schema_status = ext_inputs.validate_schema_compatibility()
    duration_s = int(duration_s)
    if duration_s <= 0:
        raise ValueError("duration_s must be positive")
    duration_s = min(duration_s, 1200)
    import rclpy
    from rclpy.node import Node
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.context import Context
    from sensor_msgs.msg import Image
    from rosgraph_msgs.msg import Clock
    from core.event_bus import EventBus, Event, EventType
    from core.mission.models import TaskStatus

    evidence_dir.mkdir(parents=True, exist_ok=True)
    canonical_manifest = runtime_manifest.load_fleet()
    if fleet is not None:
        executor_boundary.validate_fleet_identity(fleet, canonical_manifest)
        ss_manifest = fleet
    else:
        ss_manifest = canonical_manifest
    verified_completions = []
    if lifecycle.lifecycle_requested():
        lifecycle_identity = lifecycle.manifest_identity(ss_manifest)
        (evidence_dir / "genuine_lifecycle_identity.json").write_text(
            __import__('json').dumps(lifecycle_identity, indent=2, sort_keys=True))
    coordinator = None
    if coordination.coordination_requested():
        coordinator = coordination.FleetCoordinator(ss_manifest)
        (evidence_dir / "four_uav_identity.json").write_text(
            __import__('json').dumps(coordinator.identity, indent=2, sort_keys=True))
    vehicles = ss_manifest['vehicles']
    vehicle_ids = [int(v['sysid']) for v in vehicles]
    camera_topics = {int(v['sysid']): (v.get('camera_topic') or
                     "/%s/gimbal_cam/image_raw" % v['name']) for v in vehicles}
    telemetry_ports = [endpoint_port(v['telemetry']) for v in vehicles]
    spawns = {int(v['sysid']): tuple(float(c) for c in v['spawn_enu'][:2])
              for v in vehicles if v.get('spawn_enu')}
    phase1_bridge = phase1.Phase1Bridge(manifest=ss_manifest)
    scenario_bytes = APPROVED_SCENARIO.read_bytes()
    scenario_sha = hashlib.sha256(scenario_bytes).hexdigest()
    if scenario_sha != APPROVED_SCENARIO_SHA256:
        raise RuntimeError("approved scenario SHA256 mismatch")
    if ground_truth is not None and not allow_ground_truth:
        raise RuntimeError("DETECTION_UNAVAILABLE: organizer ground truth is offline/test compatibility only")
    gt = None
    if allow_ground_truth:
        gt = (load_ground_truth(Path(ground_truth)) if ground_truth
              else load_ground_truth(latest_run_dir()))
    session = "SS_MEITY_LIVE_%d" % int(time.time())
    event_path = evidence_dir / "observation_events.jsonl"
    battery, positions, gps = {}, {}, {}
    stop = threading.Event()
    telemetry_diag: dict = {}
    telemetry_thread = threading.Thread(
        target=passive_telemetry,
        args=(battery, positions, gps, stop, telemetry_ports, telemetry_diag), daemon=True)
    telemetry_thread.start()

    gcs_pose = tuple(float(v) for v in ss_manifest.get('gcs_pose_enu', meity.CENTER_ENU))
    survey_plan = survey.build_survey_plan(ss_manifest, gt, gcs_pose=gcs_pose,
                                           spawns=spawns or None)
    panel = ControlPanel({"GCS": gcs_pose[:2]},
                         str(evidence_dir / "panel_journal.jsonl"))
    bus = EventBus()
    engine = GuardedMissionExecutionEngine(event_bus=bus)
    mission = engine.create_mission("meity_forest_rescue", vehicle_ids=vehicle_ids)
    if not engine.validate_mission(mission.mission_id):
        raise RuntimeError("mission validation failed")
    if not engine.start_mission(mission.mission_id):
        raise RuntimeError("mission start rejected")
    phase1_bridge.mission_start(
        sim_time=0.0,
        note='Phase 1 wiring sentinel start (sim_time 0.0); R1 runtime NOT_GRANTED')
    sim_cmds = sim_command_bridges(ss_manifest, safety_config, vehicle_ids, evidence_dir, authorization)
    vertical_layer_m = float(safety_config.vertical_layer_m)
    uav_altitudes = {int(cmd.sysid): meity.SEARCH_ALTITUDE_M + index * vertical_layer_m
                     for index, cmd in enumerate(sim_cmds)}
    if sim_cmds:
        import r1_participant_p0_integration as p0_gate_source
        import r1_climb_gate as climb_gate
        telemetry = (p0_gate_source.ACTIVE or {}).get('telemetry')
        if telemetry is None:
            raise RuntimeError('verified climb gate requires P0 ValidatedTelemetry')
        gate = CLIMB_GATE or climb_gate.verified_takeoff
        airborne_ids = []
        for cmd in sim_cmds:
            uid = int(cmd.sysid)
            if airborne_ids:
                climb_gate.verify_airborne_separation(
                    telemetry, airborne_ids, min_m=meity.MIN_SEPARATION_M)
            gate(cmd, telemetry, uid, uav_altitudes[uid], evidence_dir,
                 timeout_s=60.0)
            if hasattr(cmd, 'set_climb_verified'):
                cmd.set_climb_verified(True)
            airborne_ids.append(uid)

    ctx = Context()
    rclpy.init(context=ctx)
    if not ctx.ok():
        raise RuntimeError("rclpy context invalid after init")
    node = Node("ss_meity_mission_adapter", context=ctx)
    executor = SingleThreadedExecutor(context=ctx)
    executor.add_node(node)
    counts = {int(uid): 0 for uid in vehicle_ids}
    events = []
    pending_events = []
    processed_event_ids = set()
    assigned_arucos = set()
    mission_actions = []
    assignment_history = []
    latest_sim_time = None
    sim_clock_source = "UNKNOWN"
    relay = None
    mesh = None
    delivery_queue = []
    delivery_records = []
    delivered_event_ids = set()
    start_retry_queue = []

    def refresh_mesh(now):
        nonlocal mesh, relay
        fresh_positions = {}
        for uid in vehicle_ids:
            p = fresh_value(positions, uid, now=now)
            if p is not None:
                fresh_positions[uid] = ned_to_enu(p)
        nodes, topology = relay_integration.build_verified_pipeline_nodes(
            ss_manifest, fresh_positions, gcs_pose[:2])
        if not nodes:
            return None
        panel.update_nodes(nodes)
        if mesh is None:
            mesh = MeshTransport(nodes, panel.snapshot()["roles"],
                                 ber=panel.snapshot()["ber"], max_hop_m=100.0)
        if mesh_relay.enabled() and MESH_RELAY_CONTEXT is not None:
            if battery_manager.enabled() and BATTERY_MANAGER is not None:
                MESH_RELAY_CONTEXT.return_home.update(BATTERY_MANAGER.relay_exclusions())
            MESH_RELAY_CONTEXT.install_on_mesh(mesh, panel)
        else:
            if relay is not None:
                panel.set_relay(phase1_bridge.vehicle_name(int(relay)))
            panel.apply_to(mesh)
        return mesh

    def record_verified_completion(item, started, now):
        completion = executor_boundary.maybe_complete(
            engine, context=executor_context,
            validated_fleet=fleet, executed_fleet=ss_manifest,
            evidence_dir=evidence_dir, mission_id=mission.mission_id,
            task_id=item["task_id"], uav_id=int(item.get("uav_id", -1)),
            attempt=int(item.get("attempt", -1)),
            geometry_snapshot=gt, now=now)
        if not completion.get("completed"):
            return completion
        verified_completions.append({"task_id": item["task_id"],
                                     "uav_id": int(item.get("uav_id", -1)),
                                     "attempt": int(item.get("attempt", -1)),
                                     "status": completion["status"],
                                     "evidence_sha256": completion.get("evidence_sha256"),
                                     "wall_time": now})
        with (evidence_dir / "mission_integration.jsonl").open("a") as f:
            f.write(json.dumps({"action": "TASK_COMPLETION_VERIFIED",
                                "task_id": item["task_id"],
                                "uav_id": int(item.get("uav_id", -1)),
                                "attempt": int(item.get("attempt", -1)),
                                "status": completion["status"],
                                "wall_time": now}, sort_keys=True) + "\n")
        return completion

    def record_start_action(task_id, started, now):
        task = next(t for t in engine._missions[mission.mission_id].tasks
                    if t.task_id == task_id)
        action = {"action": "START_TASK" if started else "START_REJECTED",
                  "task_id": task_id, "uav_id": task.vehicle_id,
                  "attempt": task.payload.get("attempt"), "started": bool(started),
                  "observation_event_ids": task.payload.get("observation_event_ids", []),
                  "wall_time": now, "sim_time_s": latest_sim_time,
                  "clock_domain": "WALL_TIME"}
        mission_actions.append(action)
        with (evidence_dir / "mission_integration.jsonl").open("a") as f:
            f.write(json.dumps(action, sort_keys=True) + "\n")
        return action

    def integrate_pending(now):
        nonlocal pending_events, relay, start_retry_queue
        # Retry accepted assignments whose previous start was rejected.
        remaining_retries = []
        for task_id in start_retry_queue:
            task = next((t for t in engine._missions[mission.mission_id].tasks
                         if t.task_id == task_id), None)
            if task is None or task.status != TaskStatus.ASSIGNED:
                continue
            started = engine.start_task(mission.mission_id, task_id,
                                        expected_attempt=task.payload.get("attempt"))
            record_start_action(task_id, started, now)
            if started:
                assigned_arucos.add(task.payload.get("aruco_id"))
            else:
                remaining_retries.append(task_id)
        start_retry_queue = remaining_retries
        if not pending_events:
            return
        pending_events = [ev for ev in pending_events
                          if ev.get("event_id") not in processed_event_ids]
        if not pending_events:
            return
        if sim_clock_source != "ROS_CLOCK" or latest_sim_time is None:
            with (evidence_dir / "mission_integration.jsonl").open("a") as f:
                f.write(json.dumps({"status": "DEFERRED",
                                    "reason": "missing_authoritative_sim_clock",
                                    "pending": len(pending_events), "wall_time": now}) + "\n")
            return
        try:
            ms, relay = build_mission_state(gt, positions, battery, now=now, sysids=vehicle_ids)
            refresh_mesh(now)
        except Exception as exc:
            with (evidence_dir / "mission_integration.jsonl").open("a") as f:
                f.write(json.dumps({"status": "DEFERRED", "reason": repr(exc),
                                    "pending": len(pending_events), "wall_time": now}) + "\n")
            return
        result = cbba_assign(ms, pending_events, gt, engine, mission.mission_id,
                             battery, sim_now=latest_sim_time, now=now,
                             seen_event_ids=processed_event_ids, strict_evidence=True,
                             detection_context=AI_DETECTION_CONTEXT if ai_detection.enabled() else None,
                             allow_ground_truth=allow_ground_truth)
        if battery_manager.enabled() and BATTERY_MANAGER is not None:
            admissible = []
            for item in result.get('consumed', []):
                uid = int(item.get('uav_id', -1))
                prov = item.get('observation_provenance') or [{}]
                target = item.get('roi_center') or (
                    prov[0].get('enu') if isinstance(prov[0], dict) else None)
                if not isinstance(target, (list, tuple)) or len(target) < 2:
                    continue
                try:
                    verdict = BATTERY_MANAGER.assess(
                        uid, mission_elapsed_s=float(latest_sim_time or 0.0),
                        target_xy=(float(target[0]), float(target[1])),
                        route_distance_m=0.0)
                except Exception:
                    continue
                if verdict['eligible']:
                    admissible.append(item)
                else:
                    result.setdefault('rejected_events', []).append({
                        'event_id': item.get('event_id'),
                        'reason': 'BATTERY_RETURN_INFEASIBLE', 'uav_id': uid})
            result['consumed'] = admissible
        assignment_history.append(result)
        retryable = set(result.get("retryable_event_ids", []))
        for item in result.get("consumed", []):
            panel.record_assignment(item)
            if not item.get("accepted"):
                continue
            if item.get("start_required"):
                started = engine.start_task(mission.mission_id, item["task_id"],
                                            expected_attempt=item.get("attempt"))
                record_start_action(item["task_id"], started, now)
                if started:
                    assigned_arucos.add(item["aruco_id"])
                    record_verified_completion(item, started, now)
                    for cmd in sim_cmds:
                        if cmd.sysid != int(item.get('uav_id', -1)):
                            continue
                        provenance = item.get('observation_provenance') or [{}]
                        target = item.get('roi_center') or (
                            provenance[0].get('enu') if isinstance(provenance[0], dict) else None)
                        if isinstance(target, (list, tuple)) and len(target) >= 2:
                            if terrain_enu.enabled() and TERRAIN_ENU_CONTEXT is not None:
                                terrain_uid = int(item.get('uav_id', -1))
                                origin_item = positions.get(terrain_uid)
                                if not origin_item:
                                    raise RuntimeError('TERRAIN_INPUT_UNAVAILABLE: UAV origin missing')
                                terrain_origin = ned_to_enu(origin_item[0])
                                validated = TERRAIN_ENU_CONTEXT.validate_target(
                                    target, terrain_origin, now)
                                target = validated['enu']
                                TERRAIN_ENU_CONTEXT.install_on_command(cmd)
                            cmd.navigate_enu(
                                float(target[0]), float(target[1]),
                                uav_altitudes.get(int(item.get('uav_id', -1)),
                                                  meity.SEARCH_ALTITUDE_M),
                                others=command_others,
                                battery_ratio=command_battery,
                                telemetry_age_s=command_age,
                                altitudes=command_altitudes,
                                vertical_layer_m=vertical_layer_m)
                else:
                    start_retry_queue.append(item["task_id"])
            else:
                mission_actions.append({"action": "TASK_ALREADY_ACTIVE_OR_COMPLETE",
                                        "task_id": item["task_id"],
                                        "uav_id": item["uav_id"], "wall_time": now})
            panel.update_mission(engine.get_state(mission.mission_id).value,
                                 engine.progress(mission.mission_id))
        for ev in pending_events:
            if ev.get("event_id") not in retryable:
                processed_event_ids.add(ev.get("event_id"))
        pending_events = [ev for ev in pending_events
                          if ev.get("event_id") in retryable]

    def make_cb(uav_id):
        def cb(msg):
            nonlocal latest_sim_time, sim_clock_source
            counts[uav_id] += 1
            data = bytes(msg.data)
            sha = _sha(data)
            sim_t = float(msg.header.stamp.sec) + float(msg.header.stamp.nanosec) / 1e9
            if sim_clock_source != "ROS_CLOCK" and (latest_sim_time is None or sim_t > latest_sim_time):
                latest_sim_time = sim_t
                sim_clock_source = "CAMERA_HEADER_FALLBACK"
                phase1_bridge.clock(sim_clock_source)
            gps_value = fresh_value(gps, uav_id, now=time.time())
            frame_events = process_camera_frame(
                data, msg.encoding, camera_topics[uav_id], uav_id,
                counts[uav_id], sim_t, session, gt, evidence_dir,
                gps=gps_value, width=int(msg.width), height=int(msg.height),
                step=int(msg.step), uav_id=uav_id,
                detection_context=AI_DETECTION_CONTEXT if ai_detection.enabled() else None,
                allow_ground_truth=allow_ground_truth)
            with event_path.open("a") as f:
                f.write(json.dumps({"frame": uav_id, "count": counts[uav_id],
                                    "sha256": sha, "sim_time_s": sim_t,
                                    "markers": [e["aruco_id"] for e in frame_events]}) + "\n")
            for ev in frame_events:
                events.append(ev)
                pending_events.append(ev)
                if ev.get("validation_status") == "VALID":
                    ev["queue_timestamp"] = time.time()
                    delivery_queue.append((ev, data))
                    phase1_bridge.report_if_new(ev, sim_time=sim_t)
                panel.record_detection(ev)
                with event_path.open("a") as f:
                    f.write(json.dumps(ev) + "\n")
                bus.publish(Event(event_type=EventType.SENSOR_OBSERVATION,
                                  timestamp=sim_t, vehicle_id=uav_id,
                                  source=ev["created_by_component"], payload=ev,
                                  event_id=ev["event_id"]))
        return cb

    def clock_cb(msg):
        nonlocal latest_sim_time, sim_clock_source
        value = float(msg.clock.sec) + float(msg.clock.nanosec) / 1e9
        if math.isfinite(value) and (latest_sim_time is None or value >= latest_sim_time):
            latest_sim_time = value
            sim_clock_source = "ROS_CLOCK"
            phase1_bridge.clock(sim_clock_source)

    def drain_deliveries():
        nonlocal delivery_queue
        if not delivery_queue or (mesh is None and external_sender is None):
            return
        remaining = []
        for ev, image in delivery_queue:
            if ev.get("event_id") in delivered_event_ids:
                continue
            try:
                record = deliver_observation(ev, image, mesh, external_sender, panel,
                                             phase1_bridge=phase1_bridge)
            except Exception as exc:
                remaining.append((ev, image))
                with (evidence_dir / "delivery_errors.jsonl").open("a") as f:
                    f.write(json.dumps({"event_id": ev.get("event_id"),
                                        "error": repr(exc), "wall_time": time.time()}) + "\n")
                continue
            delivery_records.append(record)
            delivered_event_ids.add(ev.get("event_id"))
        delivery_queue = remaining

    subs = [node.create_subscription(Image, camera_topics[int(sid)], make_cb(int(sid)), 10)
            for sid in vehicle_ids]
    clock_sub = node.create_subscription(Clock, "/clock", clock_cb, 10)
    survey_waypoints = {
        int(a.uav_id): [tuple(float(c) for c in point) for point in a.waypoints]
        for a in survey_plan['allocations'].get('allocations', [])}
    survey_index = {int(uid): 0 for uid in vehicle_ids}
    last_survey_command = {int(uid): 0.0 for uid in vehicle_ids}
    safety_trees = runtime_safety.gates.load_tree_positions()
    safety_aborted = False
    safety_result = None
    loop_start = time.monotonic()
    end = loop_start + duration_s

    def safety_monitor(now):
        nonlocal safety_aborted, safety_result
        pose_xy = {}
        pose_alt = {}
        ages = []
        for uid in vehicle_ids:
            value = fresh_value(positions, uid, now=now)
            if value is None:
                continue
            try:
                pose_xy[int(uid)] = (float(value[0]), float(value[1]))
                if len(value) > 2:
                    pose_alt[int(uid)] = float(value[2])
            except (TypeError, ValueError, IndexError):
                continue
            item = positions.get(uid)
            if item and len(item) == 2:
                try:
                    ages.append(now - float(item[1]))
                except (TypeError, ValueError):
                    continue
        worst_age = max(ages) if ages else float('inf')
        battery_values = []
        for uid in vehicle_ids:
            value = fresh_value(battery, uid, now=now)
            if value is None:
                continue
            try:
                battery_values.append(float(value))
            except (TypeError, ValueError):
                continue
        battery_ratio = min(battery_values) if battery_values else 1.0
        result = runtime_safety.evaluate(
            safety_config, positions=pose_xy, waypoints=survey_plan['grid'],
            trees=safety_trees, battery_ratio=battery_ratio,
            elapsed_s=max(0.0, time.monotonic() - loop_start),
            telemetry_age_s=worst_age,
            altitudes=pose_alt if sim_cmds else None,
            vertical_layer_m=vertical_layer_m if sim_cmds else None)
        safety_result = result
        if result['pass']:
            return True
        safety_aborted = True
        with (evidence_dir / "safety_abort.jsonl").open("a") as f:
            f.write(json.dumps({'status': 'SAFETY_GATE_FAILED',
                                'wall_time': now,
                                'sim_time': float(latest_sim_time or 0.0),
                                'result': result}, sort_keys=True, default=str) + "\n")
        runtime_safety.gates.emergency_stop(
            reason='RUNTIME_SAFETY_GATE_FAILED', owner=safety_config.estop_owner,
            sim_time=float(latest_sim_time or 0.0),
            logger=phase1_bridge.logger, engine=engine)
        return False

    def refresh_command_state(now):
        """Feed manifest-derived telemetry into the simulation command bridges."""
        others = {}
        altitudes = {}
        for uid in vehicle_ids:
            sample = fresh_value(positions, uid, now=now)
            if not sample:
                continue
            enu = ned_to_enu(sample)
            others[uid] = (float(enu[0]), float(enu[1]))
            if len(enu) > 2:
                altitudes[int(uid)] = float(enu[2])
            for cmd in sim_cmds:
                if cmd.sysid == uid:
                    cmd.update_position_enu(float(enu[0]), float(enu[1]), float(enu[2]))
        ratios = []
        for uid in vehicle_ids:
            value = fresh_value(battery, uid, now=now)
            if value is not None:
                try:
                    ratios.append(float(value))
                except (TypeError, ValueError):
                    continue
        for cmd in sim_cmds:
            if not hasattr(cmd, 'set_remaining_time_s'):
                continue
            value = fresh_value(battery, int(cmd.sysid), now=now)
            remaining = 0.0
            if value is not None:
                try:
                    remaining = (float(safety_config.endurance_s)
                                 * max(0.0, float(value)
                                       - float(safety_config.battery_reserve)))
                except (TypeError, ValueError):
                    remaining = 0.0
            cmd.set_remaining_time_s(remaining)
        ages = []
        for uid in vehicle_ids:
            item = positions.get(uid)
            if item and len(item) == 2:
                try:
                    ages.append(now - float(item[1]))
                except (TypeError, ValueError):
                    continue
        return (others, (min(ratios) if ratios else 1.0),
                (max(ages) if ages else 0.0), altitudes)

    while time.monotonic() < end:
        executor.spin_once(timeout_sec=0.5)
        now = time.time()
        (command_others, command_battery, command_age,
         command_altitudes) = refresh_command_state(now)
        for cmd in sim_cmds:
            uid = int(cmd.sysid)
            points = survey_waypoints.get(uid) or []
            if not points or survey_index[uid] >= len(points):
                continue
            if now - last_survey_command[uid] < 6.0:
                continue
            target = points[survey_index[uid]]
            try:
                if terrain_enu.enabled() and TERRAIN_ENU_CONTEXT is not None:
                    origin_item = positions.get(uid)
                    if not origin_item:
                        raise RuntimeError('TERRAIN_INPUT_UNAVAILABLE: UAV origin missing')
                    terrain_origin = ned_to_enu(origin_item[0])
                    validated = TERRAIN_ENU_CONTEXT.validate_target(
                        target, terrain_origin, now)
                    target = validated['enu']
                    TERRAIN_ENU_CONTEXT.install_on_command(cmd)
                cmd.navigate_enu(
                    float(target[0]), float(target[1]),
                    uav_altitudes.get(uid, meity.SEARCH_ALTITUDE_M),
                    others=command_others, battery_ratio=command_battery,
                    telemetry_age_s=command_age, altitudes=command_altitudes,
                    vertical_layer_m=vertical_layer_m)
                survey_index[uid] += 1
                last_survey_command[uid] = now
                with (evidence_dir / "survey_navigation.jsonl").open("a") as f:
                    f.write(json.dumps({"uav_id": uid, "waypoint_index": survey_index[uid] - 1,
                                        "target_enu": [float(target[0]), float(target[1])],
                                        "altitude_m": uav_altitudes.get(uid),
                                        "wall_time": now}, sort_keys=True) + "\n")
            except Exception as exc:
                with (evidence_dir / "survey_navigation_errors.jsonl").open("a") as f:
                    f.write(json.dumps({"uav_id": uid, "error": repr(exc),
                                        "wall_time": now}, sort_keys=True) + "\n")
        integrate_pending(now)
        drain_deliveries()
        if not safety_monitor(now):
            break

    now = time.time()
    integrate_pending(now)
    try:
        ms, relay = build_mission_state(gt, positions, battery, now=now, sysids=vehicle_ids)
        refresh_mesh(now)
    except Exception:
        ms, relay = None, None
    drain_deliveries()
    nodes = panel.snapshot()["nodes"]
    assignment = assignment_history[-1] if assignment_history else {
        "winners": {}, "bids": {}, "consumed": [], "rejected_events": [],
        "detection_derived": True}
    recovery = {}
    for uid in vehicle_ids:
        recovery[str(uid)] = battery_state(fresh_value(battery, uid, now=now), now=now)
    for uav_id, state in recovery.items():
        if state in ("LOW_BATTERY", "RECOVERY_REQUIRED", "SAFE_RETURN_ELIGIBLE",
                     "LANDING_REQUIRED", "TELEMETRY_INVALID"):
            recovery_event = {
                "event_type": "battery_recovery",
                "uav_id": int(uav_id),
                "battery_ratio": fresh_value(battery, int(uav_id), now=now),
                "state": state,
                "decision": "SAFE_RETURN_NO_MAVLINK_COMMAND",
                "simulation_time_s": None,
                "source": "ss_meity_mission.pipeline",
            }
            with (evidence_dir / "recovery_events.jsonl").open("a") as f:
                f.write(json.dumps(recovery_event) + "\n")
            bus.publish(Event(event_type=EventType.MODULE_HEALTH, timestamp=time.time(),
                              vehicle_id=int(uav_id), source="ss_meity_mission.pipeline",
                              payload=recovery_event))
    if safety_result is None:
        final_others, final_battery, final_age, final_altitudes = refresh_command_state(now)
        safety_result = runtime_safety.evaluate(
            safety_config, positions=final_others, waypoints=survey_plan['grid'],
            trees=safety_trees, battery_ratio=final_battery,
            elapsed_s=max(0.0, time.monotonic() - loop_start),
            telemetry_age_s=final_age,
            altitudes=final_altitudes if sim_cmds else None,
            vertical_layer_m=vertical_layer_m if sim_cmds else None)
    recovery_triggered = (
        any(v in ("RECOVERY_REQUIRED", "SAFE_RETURN_ELIGIBLE", "LANDING_REQUIRED")
            for v in recovery.values()) or not safety_result['pass'])
    if recovery_triggered and not safety_aborted:
        engine.pause_mission(mission.mission_id)
    if safety_aborted:
        with (evidence_dir / "terminal_note.jsonl").open("a") as f:
            f.write(json.dumps({'status': 'ABORT_ALREADY_LOGGED_BY_SAFETY_MONITOR',
                                'wall_time': time.time()}) + "\n")
    else:
        phase1_bridge.mission_terminal(
            'abort' if recovery_triggered else 'end',
            sim_time=float(latest_sim_time or 0.0),
            note='authorized Phase 1 terminal record')
    if recovery_triggered:
        return_deadline = time.monotonic() + 30.0
        for cmd in sim_cmds:
            if battery_manager.enabled() and BATTERY_MANAGER is not None:
                pos = getattr(cmd, 'last_position_enu', None)
                if isinstance(pos, (list, tuple)) and len(pos) >= 2:
                    BATTERY_MANAGER.trigger_return_home(
                        int(cmd.sysid), cmd,
                        target_xy=(float(pos[0]), float(pos[1])),
                        mission_elapsed_s=float(latest_sim_time or 0.0))
            cmd.return_to_simulation_home(meity.SEARCH_ALTITUDE_M)
        while time.monotonic() < return_deadline and any(
                not cmd.at_spawn() for cmd in sim_cmds):
            refresh_command_state(time.time())
            time.sleep(0.5)
        for cmd in sim_cmds:
            if cmd.at_spawn():
                cmd.land()
    for cmd in sim_cmds:
        cmd.close()
    if sim_cmds:
        local_sitl_profile.deactivate()
    direct_packet_ids = [r["packet_id"] for r in delivery_records
                         if r.get("external_direct") is not None]
    direct_receipts = [receipt for receipt in panel.snapshot()["gcs_receipts"].values()
                       if receipt.get("payload_valid") is True
                       and receipt.get("image_valid") is True
                       and receipt.get("receipt_verification") != "ACK_EMBEDDED_NOT_INDEPENDENT"]
    direct_events = [{"packet_id": r["packet_id"],
                      "attempt": r["external_direct"].get("attempts", 1),
                      "status": r["external_direct"].get("status")}
                     for r in delivery_records if r.get("external_direct") is not None]
    delivery_metrics_summary = (aggregate_delivery_metrics(
        direct_packet_ids, direct_receipts, direct_events, now=time.time(),
        clock_source="WALL_TIME",
        cohort_closed=(not delivery_queue and all(
            event.get("status") in ("ACK_CORRELATED", "RETRY_EXHAUSTED", "PACKET_EXPIRED")
            for event in direct_events)))
        if external_sender is not None else None)
    latency_samples = list(panel.snapshot()["latency_by_packet"].values())
    summary = {"session_id": session,
               "ground_truth": (gt["path"] if gt is not None else None),
               "identity_source": ("OFFLINE_GROUND_TRUTH_COMPATIBILITY" if gt is not None
                                   else "GENUINE_AI_DETECTION"),
               "frames": counts, "events": len(events),
               "associated": sum(1 for e in events if e["association_status"] == "ASSOCIATED"),
               "valid": sum(1 for e in events if e.get("validation_status") == "VALID"),
               "rejected": sum(1 for e in events if e.get("validation_status") != "VALID"),
               "continuous_integration": True,
               "sim_clock_source": sim_clock_source,
               "deduplication_scope": "PROCESS_LOCAL",
               "task_execution_verified": bool(verified_completions),
               "survey_execution_verified": bool(verified_completions),
               "completion_evidence_count": len(verified_completions),
               "verified_completions": verified_completions,
               "delivery_queue_remaining": len(delivery_queue),
               "cbba": assignment, "cbba_history": assignment_history,
               "mission_actions": mission_actions,
               "mission_state": engine.get_state(mission.mission_id).value,
               "mission_progress": engine.progress(mission.mission_id),
               "battery": battery, "recovery": recovery,
               "relay_uav": relay, "delivery": delivery_records,
               "delivery_metrics": delivery_metrics_summary,
               "latency_summary": latency_summary(latency_samples, min_samples=20,
                                                   clock_domain="WALL_TIME"),
               "network_nodes": nodes,
               "transport": ("MESH_SIMULATOR_MODEL_PLUS_DIRECT_EXTERNAL_GCS"
                             if external_sender is not None else "MESH_SIMULATOR_MODEL_ONLY"),
               "runtime_multi_hop_verified": False,
               "telemetry_diagnostics": telemetry_diagnostics_summary(telemetry_diag),
               "hardware_range": "UNKNOWN",
               "manifest_vehicles": [v['name'] for v in vehicles],
               "manifest_sysids": vehicle_ids,
               "camera_topics": camera_topics,
               "spawn_points_ENU": {str(k): list(v) for k, v in spawns.items()},
               "runtime_manifest": bool(ss_manifest.get('runtime_manifest')),
               "gcs_pose_ENU": list(gcs_pose),
               "scenario_sha256": scenario_sha,
               "meity_ppt_config": {
                   "area_m": list(meity.AREA_M),
                   "center_enu": list(meity.CENTER_ENU),
                   "mission_deadline_s": meity.MISSION_DEADLINE_S,
                   "uav_count": meity.UAV_COUNT,
                   "max_speed_ms": meity.MAX_SPEED_MS,
                   "max_flight_time_s": meity.MAX_FLIGHT_TIME_S,
                   "conservative_cap_s": meity.CONSERVATIVE_FLIGHT_CAP_S,
                   "battery_reserve": meity.BATTERY_RESERVE,
                   "max_altitude_m": meity.MAX_ALTITUDE_M,
                   "min_separation_m": meity.MIN_SEPARATION_M,
                   "max_hop_m": meity.MAX_HOP_M,
                   "poi_count": meity.POI_COUNT,
                   "report_sla_s": meity.REPORT_SLA_S},
               "survey_plan_summary": {
                   "grid_points": len(survey_plan['grid']),
                   "allocations": [a.summary() for a in survey_plan['allocations'].get('allocations', [])],
                   "sorties": [{k: v for k, v in s.items() if k != 'waypoints'}
                               for s in survey_plan['allocations']['sorties']],
                   "speed_ms": survey_plan['speed_ms'],
                   "mission_deadline_s": survey_plan['mission_deadline_s'],
                   "revisit_entries": len(survey_plan['revisits']['entries']),
                   "unvisited_sites": survey_plan['revisits']['unvisited_sites'],
                   "poi_plan": survey_plan['poi_plan'],
                   "claimed_complete_coverage": False},
               "safety_gates": safety_result,
               "sim_commands_enabled": bool(sim_cmds),
               "sim_command_fallback": "RETURN_TO_MANIFEST_SPAWN_NOT_RTL",
               "external_input_status": {
                   "schema": schema_status,
                   "verifier": "PENDING_EXTERNAL",
                   "clock_correlation": "PENDING_EXTERNAL",
                   "gcs_trust": "PENDING_EXTERNAL"}}
    success_constraints = {
        'battery_reserve': bool(isinstance(safety_result, dict)
                                and safety_result.get('battery_reserve_verified') is True),
        'return_home_feasible': bool(isinstance(safety_result, dict)
                                     and safety_result.get('return_home_feasible') is True),
        'geo_fence': bool(isinstance(safety_result, dict)
                          and safety_result.get('geofence_ok') is True),
        'collision_separation': bool(isinstance(safety_result, dict)
                                     and safety_result.get('separation_ok') is True),
        'command_identity': bool(summary.get('runtime_manifest')),
        'physical_fail_closed': (not sim_command.SIM_COMMAND_ENABLED
                                 and sim_command.PHYSICAL_SAFETY == {
                                     'enabled': False, 'command_enable': False,
                                     'dry_run': True}),
    }
    success_evidence = weighted_evaluation.from_summary(
        summary, evidence_ref=session, constraints=success_constraints)
    success_verdict = weighted_evaluation.evaluate(success_evidence)
    summary['mission_success'] = bool(success_verdict['complete'])
    summary['weighted_evaluation'] = success_verdict
    (evidence_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    if delivery_metrics_summary is not None:
        panel.record_delivery_metrics(delivery_metrics_summary)
    panel.set_latency_summary(summary["latency_summary"])
    panel.update_mission_engine(engine.get_state(mission.mission_id).value,
                                engine.progress(mission.mission_id),
                                task_execution_verified=bool(verified_completions),
                                survey_execution_verified=bool(verified_completions))
    for uid in vehicle_ids:
        panel.record_battery_assessment(uid, {
            "status": "UNKNOWN", "reason": "MISSING_VOLTAGE_CURRENT_CAPACITY",
            "battery_ratio": fresh_value(battery, uid, now=now),
            "reserve_assumed": False, "official_reserve_claimed": False,
            "max_mission_duration_s": 1200.0})
    panel.update_mission(engine.get_state(mission.mission_id).value,
                         engine.progress(mission.mission_id))
    (evidence_dir / "panel_snapshot.json").write_text(
        json.dumps(panel.snapshot(), indent=2, sort_keys=True))
    (evidence_dir / "panel.html").write_text(panel.to_html())
    if PHASE1_ARCHIVE_PATH:
        finalize_phase1_evidence(phase1_bridge, PHASE1_ARCHIVE_PATH)
    else:
        skip = {'status': 'FINALIZATION_SKIPPED',
                'reason': 'PHASE1_ARCHIVE_PATH_NOT_SUPPLIED',
                'wall_time': time.time(),
                'archive_path': None,
                'mission_log_dir': str(phase1_bridge.mission_log_dir)}
        with (evidence_dir / "finalization_skip.jsonl").open("a") as f:
            f.write(json.dumps(skip, sort_keys=True) + "\n")
    for s in subs:
        node.destroy_subscription(s)
    node.destroy_subscription(clock_sub)
    executor.remove_node(node)
    node.destroy_node()
    rclpy.shutdown(context=ctx)
    receiver_shutdown = stop_passive_telemetry(stop, telemetry_thread)
    (evidence_dir / "receiver_shutdown.json").write_text(
        json.dumps(receiver_shutdown, indent=2, sort_keys=True))


def run_live(duration_s: int, evidence_dir: Path, ground_truth: str | None = None,
             gcs_host: str | None = None, gcs_port: int | None = None,
             gcs_transport: str | None = None, gcs_timeout: float | None = None,
             gcs_retries: int | None = None, gcs_trust_policy=None,
             gcs_clock_evidence=None, gcs_destination_id: str | None = None,
             gcs_receiver_id: str | None = None,
             gcs_evidence_journal: str | None = None,
             gcs_evidence_class: str | None = None,
              gcs_receiver_evidence_journal: str | None = None,
              gcs_receiver_image_dir: str | None = None,
              gcs_anchor_trust_root_id: str | None = None,
              gcs_anchor_attestation_path: str | None = None,
              gcs_anchor_verifier=None, safety_config=None,
              fleet=None, executor_context=None,
              allow_ground_truth: bool = False, authorization=None):
    """Resolve validated CLI/environment configuration and guarantee cleanup."""
    config = resolve_gcs_config(
        cli_host=gcs_host, cli_port=gcs_port, cli_transport=gcs_transport,
        cli_timeout=gcs_timeout, cli_retries=gcs_retries,
        trust_policy=gcs_trust_policy, clock_evidence=gcs_clock_evidence,
        destination_id=gcs_destination_id, receiver_id=gcs_receiver_id,
        evidence_journal=gcs_evidence_journal, evidence_class=gcs_evidence_class,
        receiver_evidence_journal=gcs_receiver_evidence_journal,
        receiver_image_dir=gcs_receiver_image_dir,
        anchor_trust_root_id=gcs_anchor_trust_root_id,
        anchor_attestation_path=gcs_anchor_attestation_path,
        anchor_verifier=gcs_anchor_verifier)
    if (config is not None and config.endpoint_class == "EXTERNAL_GCS"
            and (not config.receiver_evidence_journal or not config.anchor_trust_root_id
                 or not config.anchor_attestation_path or not callable(config.anchor_verifier))):
        raise ValueError("external live pipeline requires independent receiver journal, "
                         "anchor trust root, attestation path and verifier")
    sender = ExternalGcsSender.from_config(config) if config is not None else None
    try:
        extra = {}
        if fleet is not None:
            extra['fleet'] = fleet
        if executor_context is not None:
            extra['executor_context'] = executor_context
        if authorization is not None:
            extra['authorization'] = authorization
        if safety_config is None:
            return _run_live(duration_s, evidence_dir, ground_truth,
                             external_sender=sender, allow_ground_truth=allow_ground_truth, **extra)
        return _run_live(duration_s, evidence_dir, ground_truth,
                         external_sender=sender, safety_config=safety_config, allow_ground_truth=allow_ground_truth, **extra)
    finally:
        if sender is not None:
            sender.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["live", "selftest"], default="selftest")
    ap.add_argument("--duration", type=int, default=90)
    ap.add_argument("--evidence-dir", default=str(ROOT / "ss_diagnostics" / "ss_meity_mission" / "evidence"))
    ap.add_argument("--ground-truth", default=None)
    ap.add_argument("--gcs-host", default=None)
    ap.add_argument("--gcs-port", type=int, default=None)
    ap.add_argument("--gcs-transport", choices=["tcp", "udp"], default=None)
    ap.add_argument("--gcs-timeout", type=float, default=None)
    ap.add_argument("--gcs-retries", type=int, default=None)
    ap.add_argument("--gcs-trust-policy", default=None,
                    help="JSON file for explicit external trust policy")
    ap.add_argument("--gcs-clock-evidence", default=None,
                    help="JSON file for measured clock synchronization evidence")
    ap.add_argument("--gcs-destination-id", default=None)
    ap.add_argument("--gcs-receiver-id", default=None)
    ap.add_argument("--gcs-evidence-journal", default=None)
    ap.add_argument("--gcs-evidence-class", default=None)
    ap.add_argument("--gcs-receiver-evidence-journal", default=None)
    ap.add_argument("--gcs-receiver-image-dir", default=None)
    ap.add_argument("--gcs-anchor-trust-root-id", default=None)
    ap.add_argument("--gcs-anchor-attestation-path", default=None)
    ap.add_argument("--safety-config", default=None,
                    help="JSON file of operator-supplied G11 safety values; required for live mode")
    ap.add_argument("--archive-path", default=None,
                    help="organizer uavsim .tar.gz path, supplied after operator-owned uavsim down")
    args = ap.parse_args()
    global PHASE1_ARCHIVE_PATH
    PHASE1_ARCHIVE_PATH = args.archive_path
    if args.mode == "live":
        safety_config = (runtime_safety.RuntimeSafetyConfig(
            **load_json_object(path=args.safety_config)) if args.safety_config else None)
        run_live(args.duration, Path(args.evidence_dir) / "live", args.ground_truth,
                 gcs_host=args.gcs_host, gcs_port=args.gcs_port,
                 gcs_transport=args.gcs_transport, gcs_timeout=args.gcs_timeout,
                 gcs_retries=args.gcs_retries,
                 gcs_trust_policy=(TrustPolicy.from_dict(load_json_object(
                     path=args.gcs_trust_policy)) if args.gcs_trust_policy else None),
                 gcs_clock_evidence=(ClockSyncEvidence.from_dict(load_json_object(
                     path=args.gcs_clock_evidence)) if args.gcs_clock_evidence else None),
                 gcs_destination_id=args.gcs_destination_id,
                 gcs_receiver_id=args.gcs_receiver_id,
                 gcs_evidence_journal=args.gcs_evidence_journal,
                 gcs_evidence_class=args.gcs_evidence_class,
                 gcs_receiver_evidence_journal=args.gcs_receiver_evidence_journal,
                 gcs_receiver_image_dir=args.gcs_receiver_image_dir,
                 gcs_anchor_trust_root_id=args.gcs_anchor_trust_root_id,
                 gcs_anchor_attestation_path=args.gcs_anchor_attestation_path,
                 safety_config=safety_config)
    else:
        from selftest import run_selftest
        run_selftest(Path(args.evidence_dir) / "selftest", args.ground_truth)


if __name__ == "__main__":
    main()
