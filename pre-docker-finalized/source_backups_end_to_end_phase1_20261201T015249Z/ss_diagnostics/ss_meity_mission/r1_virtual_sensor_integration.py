#!/usr/bin/env python3
"""SS-owned virtual-sensor -> ENU observation producer adapters (offline safe).

This module does NOT subscribe to a topic, open a socket, start a process,
send a MAVLink command, generate a detection, measure a frame or invent an
approval. It ONLY parses and correlates already-observed message objects from
the existing Gazebo/SITL interfaces and converts them to the input contract of
``r1_enu_observation_producer``.

Sources traced in the official assets:
- camera: Gazebo `gimbal_small_3d` camera sensor (640x480, 10 Hz, ogre2) bridged
  to the manifest topic `/ardupilot_iris_gimbal_<i>/gimbal_cam/image_raw`; frame
  metadata/hash is produced by the existing `pipeline.observation_event`.
- attitude: MAVLink `ATTITUDE` (q1=w,q2=x,q3=y,q4=z, body->NED) from the
  manifest SITL stream; converted here to body->ENU.
- position: MAVLink `LOCAL_POSITION_NED` (x,y,z); converted here to ENU.
- gimbal: Gazebo joint-state FEEDBACK topic
  `/world/rescue/model/ardupilot_iris_gimbal_<i>/joint_state`
  (yaw_joint axis +Y, roll_joint axis +Z, pitch_joint axis +X). Commanded
  orientation is explicitly rejected.
- target-plane height: no independent sensor exists in the official assets;
  an operator-supplied measurement record remains mandatory.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
from typing import Any

import r1_enu_observation_producer as producer

OPTIN_ENV = 'SS_VIRTUAL_SENSOR_INTEGRATION_ENABLED'
CLASSIFICATION = 'SS_VIRTUAL_SENSOR_ADAPTERS'
CAMERA_SOURCE = 'GAZEBO_ROS_BRIDGE_IMAGE'
ATTITUDE_SOURCE = 'MAVLINK_ATTITUDE_BODY_NED'
POSITION_SOURCE = 'MAVLINK_LOCAL_POSITION_NED'
GIMBAL_SOURCE = 'GAZEBO_JOINT_STATE_FEEDBACK'
JOINT_AXES = {'yaw_joint': (0.0, 1.0, 0.0),
              'roll_joint': (0.0, 0.0, 1.0),
              'pitch_joint': (1.0, 0.0, 0.0)}
JOINT_ORDER = ('yaw_joint', 'roll_joint', 'pitch_joint')
NED_TO_ENU_QUAT = (0.0, 1.0, 0.0, 0.0)  # 180 deg about ENU X
MAX_CORRELATION_S = 2.0
FORBIDDEN_COMMAND_MARKERS = ('cmd', 'command', 'setpoint', 'target_attitude')


class SensorIntegrationError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise SensorIntegrationError('non-finite ' + label) from exc
    if not math.isfinite(out):
        raise SensorIntegrationError('non-finite ' + label)
    return out


def _get(msg: Any, key: str, default: Any = None) -> Any:
    if isinstance(msg, dict):
        return msg.get(key, default)
    return getattr(msg, key, default)


def _digest(value: Any, label: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in value)):
        raise SensorIntegrationError('invalid ' + label)
    return value.lower()


def _sysid(msg: Any) -> int:
    try:
        getter = getattr(msg, 'get_srcSystem', None)
        return int(getter() if getter else _get(msg, 'sysid', _get(msg, 'uav_id', -1)))
    except (TypeError, ValueError) as exc:
        raise SensorIntegrationError('invalid SYSID') from exc


def qmul(a: tuple, b: tuple) -> tuple:
    """Hamilton product [w,x,y,z]."""
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw)


def _axis_angle_quat(axis: tuple, angle: float) -> tuple:
    norm = math.sqrt(sum(v * v for v in axis))
    if norm < 1e-9:
        raise SensorIntegrationError('degenerate joint axis')
    half = angle / 2.0
    s = math.sin(half)
    return (math.cos(half), axis[0] / norm * s, axis[1] / norm * s, axis[2] / norm * s)


def _validate_quat(q: Any, label: str) -> tuple:
    if not isinstance(q, (list, tuple)) or len(q) != 4:
        raise SensorIntegrationError(label + ' quaternion must have 4 components')
    out = tuple(_finite(v, label) for v in q)
    norm = math.sqrt(sum(v * v for v in out))
    if norm < 1e-9 or abs(norm - 1.0) > 1e-3:
        raise SensorIntegrationError(label + ' quaternion not normalized')
    return out


def _fresh(wall: float, now_wall: float | None, label: str) -> None:
    if now_wall is not None and abs(wall - _finite(now_wall, 'now_wall')) > MAX_CORRELATION_S:
        raise SensorIntegrationError('stale ' + label)


def _camera_topic(sysid: int) -> str:
    if sysid not in (1, 2, 3, 4):
        raise SensorIntegrationError('SYSID outside 1-4')
    return '/ardupilot_iris_gimbal_%d/gimbal_cam/image_raw' % (sysid - 1)


def _joint_topic(sysid: int) -> str:
    if sysid not in (1, 2, 3, 4):
        raise SensorIntegrationError('SYSID outside 1-4')
    return '/world/rescue/model/ardupilot_iris_gimbal_%d/joint_state' % (sysid - 1)


def parse_camera_message(msg: Any, *, expected_sysid: int,
                         expected_topic: str | None = None,
                         now_wall: float | None = None) -> dict:
    """Parse an existing observation_event; generate no detection."""
    if not isinstance(msg, dict):
        raise SensorIntegrationError('camera message must be a dict observation_event')
    sid = _sysid(msg)
    if sid != int(expected_sysid):
        raise SensorIntegrationError('camera SYSID mismatch')
    topic = _get(msg, 'topic') or _get(msg.get('source_provenance') or {}, 'topic')
    wanted = expected_topic or _camera_topic(sid)
    if topic != wanted:
        raise SensorIntegrationError('camera topic missing or unexpected')
    sha = _digest(msg.get('raw_observation_sha256'), 'frame sha256')
    image = msg.get('original_image')
    if not isinstance(image, dict) or _digest(image.get('sha256'), 'image sha256') != sha:
        raise SensorIntegrationError('image metadata hash mismatch')
    if (not isinstance(image.get('width'), int) or isinstance(image.get('width'), bool)
            or not isinstance(image.get('height'), int) or isinstance(image.get('height'), bool)
            or image['width'] <= 0 or image['height'] <= 0):
        raise SensorIntegrationError('invalid image dimensions')
    if not isinstance(image.get('encoding'), str) or not image['encoding']:
        raise SensorIntegrationError('image encoding missing')
    sim_t = _finite(msg.get('simulation_time_s'), 'camera sim time')
    if sim_t < 0:
        raise SensorIntegrationError('invalid camera sim time')
    wall = _finite(msg.get('capture_wall_time'), 'camera wall time')
    _fresh(wall, now_wall, 'camera frame')
    prov = msg.get('source_provenance')
    corners = prov.get('corners') if isinstance(prov, dict) else None
    if (not isinstance(prov, dict) or prov.get('source') != 'opencv_aruco_image_detection'
            or not isinstance(corners, list) or len(corners) != 4
            or not all(isinstance(p, (list, tuple)) and len(p) == 2 for p in corners)):
        raise SensorIntegrationError('invalid detector provenance')
    gps = msg.get('gps')
    if not isinstance(gps, dict) or gps.get('source') != 'MAVLINK_GPS_RAW_INT':
        raise SensorIntegrationError('genuine GPS telemetry missing')
    try:
        int(msg['aruco_id'])
    except (KeyError, TypeError, ValueError) as exc:
        raise SensorIntegrationError('invalid aruco id') from exc
    if not isinstance(msg.get('roi_id'), str) or not msg['roi_id']:
        raise SensorIntegrationError('roi id missing')
    out = dict(msg)
    out['raw_observation_sha256'] = sha
    out['source'] = CAMERA_SOURCE
    return out


def parse_attitude_message(msg: Any, *, expected_sysid: int,
                           now_wall: float | None = None) -> dict:
    """Parse MAVLink ATTITUDE and convert body->NED quaternion to body->ENU."""
    sid = _sysid(msg)
    if sid != int(expected_sysid):
        raise SensorIntegrationError('attitude SYSID mismatch')
    mtype = _get(msg, 'type', None)
    getter = getattr(msg, 'get_type', None)
    if getter:
        mtype = getter()
    if str(mtype).upper() != 'ATTITUDE':
        raise SensorIntegrationError('not an ATTITUDE message')
    raw = tuple(_get(msg, key) for key in ('q1', 'q2', 'q3', 'q4'))
    q_ned = _validate_quat(raw, 'attitude')
    q_enu = qmul(NED_TO_ENU_QUAT, q_ned)
    sim_t = _get(msg, 'sim_time_s')
    if sim_t is not None:
        sim = _finite(sim_t, 'attitude sim time')
        wall = _get(msg, 'capture_wall_time')
        wall = _finite(wall, 'attitude wall time') if wall is not None else None
    elif _get(msg, 'capture_wall_time') is not None:
        wall = _finite(_get(msg, 'capture_wall_time'), 'attitude wall time')
        sim = None
    else:
        boot_ms = _finite(_get(msg, 'time_boot_ms'), 'time_boot_ms')
        boot_epoch = _get(msg, 'boot_epoch_s')
        if boot_epoch is None:
            raise SensorIntegrationError('attitude clock reference missing')
        wall = boot_ms / 1000.0 + _finite(boot_epoch, 'boot_epoch_s')
        sim = None
    if wall is not None:
        _fresh(wall, now_wall, 'attitude')
    return {'attitude_quaternion': list(q_enu), 'raw_ned_quaternion': list(q_ned),
            'frame_conversion': 'BODY_NED_TO_BODY_ENU', 'source': ATTITUDE_SOURCE,
            'sim_time_s': sim, 'wall_time': wall, 'sysid': sid}


def parse_position_message(msg: Any, *, expected_sysid: int,
                           now_wall: float | None = None) -> dict:
    """Parse LOCAL_POSITION_NED and convert x/y/z to ENU."""
    sid = _sysid(msg)
    if sid != int(expected_sysid):
        raise SensorIntegrationError('position SYSID mismatch')
    mtype = _get(msg, 'type', None)
    getter = getattr(msg, 'get_type', None)
    if getter:
        mtype = getter()
    if str(mtype).upper() != 'LOCAL_POSITION_NED':
        raise SensorIntegrationError('not a LOCAL_POSITION_NED message')
    x, y, z = (_finite(_get(msg, k), 'position ' + k) for k in ('x', 'y', 'z'))
    sim_t = _get(msg, 'sim_time_s')
    sim = _finite(sim_t, 'position sim time') if sim_t is not None else None
    wall = _get(msg, 'capture_wall_time')
    wall = _finite(wall, 'position wall time') if wall is not None else None
    if wall is not None:
        _fresh(wall, now_wall, 'position')
    return {'uav_position_enu': [x, -y, -z], 'position_ned': [x, y, z],
            'frame_conversion': 'NED_TO_ENU', 'source': POSITION_SOURCE,
            'sim_time_s': sim, 'wall_time': wall, 'sysid': sid}


def parse_gimbal_feedback(msg: Any, *, expected_sysid: int,
                          joint_reference: dict | None = None,
                          now_wall: float | None = None) -> dict:
    """Parse Gazebo joint-state FEEDBACK; never accept commanded orientation."""
    if not isinstance(msg, dict):
        raise SensorIntegrationError('joint_state message must be a dict')
    topic = msg.get('topic')
    if not isinstance(topic, str) or not topic:
        raise SensorIntegrationError('joint_state topic missing')
    low = str(topic).lower()
    if any(marker in low for marker in FORBIDDEN_COMMAND_MARKERS):
        raise SensorIntegrationError('commanded gimbal orientation rejected')
    if any(marker in str(msg.get('source', '')).lower() for marker in FORBIDDEN_COMMAND_MARKERS):
        raise SensorIntegrationError('commanded gimbal orientation rejected')
    if topic != _joint_topic(expected_sysid):
        raise SensorIntegrationError('joint_state topic mismatch')
    names, positions = msg.get('name'), msg.get('position')
    if (not isinstance(names, list) or not isinstance(positions, list)
            or len(names) != len(positions) or not names):
        raise SensorIntegrationError('invalid joint_state arrays')
    states = {str(n): _finite(p, 'joint position') for n, p in zip(names, positions)}
    if not all(j in states for j in JOINT_ORDER):
        raise SensorIntegrationError('gimbal joints missing')
    if not isinstance(joint_reference, dict):
        raise SensorIntegrationError('operator joint reference required')
    delta = {}
    for joint in JOINT_ORDER:
        if joint not in joint_reference:
            raise SensorIntegrationError('operator joint reference incomplete')
        ref = _finite(joint_reference[joint], 'joint reference')
        angle = states[joint] - ref
        if abs(angle) > math.pi + 1e-6:
            raise SensorIntegrationError('joint angle outside physical limit')
        delta[joint] = angle
    q_yaw = _axis_angle_quat(JOINT_AXES['yaw_joint'], delta['yaw_joint'])
    q_roll = _axis_angle_quat(JOINT_AXES['roll_joint'], delta['roll_joint'])
    q_pitch = _axis_angle_quat(JOINT_AXES['pitch_joint'], delta['pitch_joint'])
    q_total = qmul(qmul(q_pitch, q_roll), q_yaw)
    wall = _finite(msg.get('capture_wall_time', msg.get('wall_time')), 'joint wall time')
    _fresh(wall, now_wall, 'joint_state')
    ref_bytes = repr(sorted((str(k), _finite(v, 'ref')) for k, v in joint_reference.items())).encode()
    return {'gimbal_attitude_quaternion': list(q_total),
            'joint_deltas_rad': delta, 'joint_state': states,
            'joint_reference_sha256': hashlib.sha256(ref_bytes).hexdigest(),
            'source': GIMBAL_SOURCE, 'wall_time': wall,
            'axis_convention': 'yaw+Y, roll+Z, pitch+X (official SDF)'}


def build_producer_input(*, camera: dict, attitude: dict, position: dict,
                         gimbal: dict, expected_sysid: int) -> dict:
    """Correlate parsed sensor messages into the producer observation contract."""
    walls = [camera.get('capture_wall_time'), attitude.get('wall_time'),
             position.get('wall_time'), gimbal.get('wall_time')]
    if any(w is None for w in walls):
        raise SensorIntegrationError('sensor timestamp missing')
    walls = [_finite(w, 'sensor wall') for w in walls]
    if max(walls) - min(walls) > MAX_CORRELATION_S:
        raise SensorIntegrationError('sensor timestamps not correlated')
    sim_values = [camera.get('simulation_time_s'), attitude.get('sim_time_s'),
                  position.get('sim_time_s')]
    if any(v is None for v in sim_values):
        raise SensorIntegrationError('simulation clock missing')
    sim_values = [_finite(v, 'sim time') for v in sim_values]
    if max(sim_values) - min(sim_values) > 1e-6:
        raise SensorIntegrationError('simulation clocks mismatch')
    obs = dict(camera)
    obs['telemetry'] = {
        'source': 'MAVLINK_TELEMETRY', 'sim_time_s': sim_values[0],
        'uav_position_enu': list(position['uav_position_enu']),
        'attitude_quaternion': list(attitude['attitude_quaternion']),
        'gimbal_attitude_quaternion': list(gimbal['gimbal_attitude_quaternion']),
        'adapter_classification': CLASSIFICATION,
    }
    obs['sensor_provenance'] = {
        'camera_source': camera.get('source'), 'attitude_source': attitude.get('source'),
        'position_source': position.get('source'), 'gimbal_source': gimbal.get('source'),
        'attitude_frame_conversion': attitude.get('frame_conversion'),
        'position_frame_conversion': position.get('frame_conversion'),
        'joint_reference_sha256': gimbal.get('joint_reference_sha256'),
        'ground_truth_read': False, 'coordinates_invented': False,
    }
    return obs


def produce_from_sensors(*, camera: dict, attitude: dict, position: dict,
                         gimbal: dict, target_height: dict, calibration: dict,
                         joint_reference: dict, run_id: str, journal: Path,
                         now_wall: float, window_s: float = 1200.0,
                         expected_sysid: int | None = None) -> dict:
    """End-to-end adapter -> producer call. No socket, command or detection."""
    if not enabled():
        raise SensorIntegrationError('virtual sensor integration opt-in required')
    if not producer.enabled():
        raise SensorIntegrationError('ENU observation producer opt-in required')
    sid = int(expected_sysid) if expected_sysid is not None else _sysid(camera)
    camera_p = parse_camera_message(camera, expected_sysid=sid, now_wall=now_wall)
    attitude_p = parse_attitude_message(attitude, expected_sysid=sid, now_wall=now_wall)
    position_p = parse_position_message(position, expected_sysid=sid, now_wall=now_wall)
    if not isinstance(joint_reference, dict):
        raise SensorIntegrationError('operator joint reference required')
    gimbal_p = parse_gimbal_feedback(
        gimbal, expected_sysid=sid, joint_reference=joint_reference, now_wall=now_wall)
    obs = build_producer_input(camera=camera_p, attitude=attitude_p,
                               position=position_p, gimbal=gimbal_p,
                               expected_sysid=sid)
    return producer.produce_observation(
        observation=obs, calibration=calibration, target_height=target_height,
        run_id=run_id, journal=journal, now_wall=now_wall, window_s=window_s)
