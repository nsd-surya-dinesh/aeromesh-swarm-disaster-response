#!/usr/bin/env python3
"""SS-owned genuine camera/AI detection integration (default-disabled).

Connects validated Gemini CV output to the live observation path. ROI identity
and activation are derived from genuine detection evidence only; organizer
ground truth is rejected. If any required evidence is missing or invalid this
module raises DetectionUnavailable (status DETECTION_UNAVAILABLE) and no
detection is produced. No synthetic detection, frame or inference is created.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
from typing import Any

import r1_gemini_inference as gemini

OPTIN_ENV = 'SS_AI_DETECTION_INTEGRATION_ENABLED'
UNAVAILABLE = 'DETECTION_UNAVAILABLE'
CLASSIFICATION = 'SS_GENUINE_AI_DETECTION_INTEGRATION'
GT_MARKERS = ('ground_truth', 'groundtruth', 'gt_position', 'gt_enu',
              'true_enu', 'true_position', 'organizer_truth', 'target_id')
PLACEHOLDERS = ('NOT_SUPPLIED', 'TEST_ONLY', 'TEMPLATE', 'PENDING', 'SAMPLE', 'DRAFT')
EXPECTED_TOPICS = {1: '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw',
                   2: '/ardupilot_iris_gimbal_1/gimbal_cam/image_raw',
                   3: '/ardupilot_iris_gimbal_2/gimbal_cam/image_raw',
                   4: '/ardupilot_iris_gimbal_3/gimbal_cam/image_raw'}


class DetectionUnavailable(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(OPTIN_ENV) == '1'


def _finite(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise DetectionUnavailable('invalid ' + label) from exc
    if not math.isfinite(out):
        raise DetectionUnavailable('invalid ' + label)
    return out


def _digest(value: Any, label: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(c not in '0123456789abcdefABCDEF' for c in value)):
        raise DetectionUnavailable('invalid ' + label)
    return value.lower()


def _reject_gt(obj: Any, depth: int = 0) -> None:
    if depth > 12:
        raise DetectionUnavailable('detection input nesting limit exceeded')
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if key != 'ground_truth_read' and any(m in lowered for m in GT_MARKERS):
                raise DetectionUnavailable('ground-truth input rejected: ' + str(key))
            _reject_gt(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _reject_gt(item, depth + 1)
    elif isinstance(obj, str) and any(m in obj.lower() for m in GT_MARKERS):
        raise DetectionUnavailable('ground-truth input rejected')


def validate_frame_record(frame: dict, *, now_wall: float,
                          max_age_s: float = 5.0) -> dict:
    """Validate one genuine camera-frame observation record."""
    if not isinstance(frame, dict):
        raise DetectionUnavailable('camera frame missing')
    _reject_gt(frame)
    sid = int(frame.get('uav_id', -1))
    if sid not in EXPECTED_TOPICS:
        raise DetectionUnavailable('invalid UAV identity')
    if frame.get('topic') != EXPECTED_TOPICS[sid]:
        raise DetectionUnavailable('camera topic mismatch')
    sha = _digest(frame.get('raw_observation_sha256'), 'frame sha256')
    image = frame.get('original_image')
    if not isinstance(image, dict) or _digest(image.get('sha256'), 'image sha256') != sha:
        raise DetectionUnavailable('image hash mismatch')
    path = image.get('path')
    if not isinstance(path, str) or not Path(path).is_file():
        raise DetectionUnavailable('image unavailable')
    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != sha:
        raise DetectionUnavailable('altered image detected')
    sim_t = _finite(frame.get('simulation_time_s'), 'frame sim time')
    wall = _finite(frame.get('capture_wall_time'), 'frame wall time')
    now = _finite(now_wall, 'now_wall')
    if sim_t < 0 or abs(now - wall) > float(max_age_s):
        raise DetectionUnavailable('stale or invalid frame timestamp')
    prov = frame.get('source_provenance')
    if (not isinstance(prov, dict) or prov.get('source') != 'opencv_aruco_image_detection'
            or not isinstance(prov.get('corners'), list) or len(prov['corners']) != 4):
        raise DetectionUnavailable('invalid detector provenance')
    return {'uav_id': sid, 'sha256': sha, 'sim_time_s': sim_t,
            'wall_time': wall, 'aruco_id': int(frame.get('aruco_id', -1)),
            'event_id': frame.get('event_id'), 'session_id': frame.get('session_id')}


def validate_inference_record(record: dict, *, frame: dict, now_wall: float,
                              max_age_s: float = 5.0) -> dict:
    """Validate one genuine CV inference record against its source frame."""
    if not isinstance(record, dict):
        raise DetectionUnavailable('inference record missing')
    _reject_gt(record)
    if (record.get('status') != 'INFERENCE_COMPLETED'
            or record.get('classification') != 'GENUINE_GEMINI_INFERENCE'):
        raise DetectionUnavailable('genuine inference unavailable')
    if _digest(record.get('input_sha256'), 'input sha') != frame['sha256']:
        raise DetectionUnavailable('inference input hash mismatch')
    if _digest(record.get('original_sha256'), 'original sha') != frame['sha256']:
        raise DetectionUnavailable('inference original hash mismatch')
    if int(record.get('uav_id', -1)) != int(frame['uav_id']):
        raise DetectionUnavailable('inference UAV identity mismatch')
    if record.get('event_id') != frame.get('event_id') or record.get('session_id') != frame.get('session_id'):
        raise DetectionUnavailable('inference correlation mismatch')
    req = _finite(record.get('request_wall_time'), 'inference request time')
    res = _finite(record.get('response_wall_time'), 'inference response time')
    now = _finite(now_wall, 'now_wall')
    if res < req or abs(now - req) > float(max_age_s):
        raise DetectionUnavailable('invalid inference timestamps')
    output = gemini.validate_structured(record.get('output'), gemini.CV)
    region = output.get('image_region')
    if (not isinstance(region, dict) or region.get('source') != 'GEMINI_CV_IMAGE_REGION'
            or not isinstance(region.get('centroid_px'), (list, tuple))
            or len(region['centroid_px']) != 2):
        raise DetectionUnavailable('image-space region missing')
    return {'uav_id': frame['uav_id'], 'sha256': frame['sha256'],
            'sim_time_s': frame['sim_time_s'], 'event_id': frame['event_id'],
            'session_id': frame['session_id'], 'output': output,
            'model': record.get('model'), 'output_sha256': record.get('output_sha256')}


class GenuineDetectionContext:
    """Detection-derived ROI identity/activation map for the live path."""

    def __init__(self, pairs: list[tuple[dict, dict]], *, run_id: str,
                 now_wall: float, max_age_s: float = 5.0):
        if not enabled():
            raise DetectionUnavailable('AI detection integration disabled')
        if not isinstance(pairs, list) or not pairs:
            raise DetectionUnavailable('camera/inference evidence missing')
        if not isinstance(run_id, str) or not run_id or run_id in PLACEHOLDERS:
            raise DetectionUnavailable('run id missing or placeholder')
        self.run_id = run_id
        self.aruco_to_roi: dict[int, str] = {}
        self.activation: dict[int, float] = {}
        self.records: list[dict] = []
        for frame, inference in pairs:
            checked_frame = validate_frame_record(frame, now_wall=now_wall,
                                                  max_age_s=max_age_s)
            if checked_frame['session_id'] != run_id:
                raise DetectionUnavailable('detection session mismatch')
            checked = validate_inference_record(inference, frame=checked_frame,
                                                now_wall=now_wall, max_age_s=max_age_s)
            marker = int(checked_frame['aruco_id'])
            if marker < 0:
                raise DetectionUnavailable('invalid marker identity')
            roi_id = 'roi_%d' % marker  # derived from genuine detection, not truth
            self.aruco_to_roi[marker] = roi_id
            self.activation[marker] = min(self.activation.get(marker, checked['sim_time_s']),
                                          checked['sim_time_s'])
            self.records.append({'marker': marker, 'roi_id': roi_id,
                                 'sim_time_s': checked['sim_time_s'],
                                 'sha256': checked['sha256'],
                                 'event_id': checked['event_id'],
                                 'inference': checked})
        self.ground_truth_used = False

    def identity_for(self, marker_id: int, sim_time: float) -> tuple[str, float]:
        marker = int(marker_id)
        if marker not in self.aruco_to_roi:
            raise DetectionUnavailable('no genuine detection for marker')
        activation = float(self.activation[marker])
        observed = _finite(sim_time, 'observation time')
        if observed < activation:
            raise DetectionUnavailable('false ROI activation rejected')
        return self.aruco_to_roi[marker], activation
