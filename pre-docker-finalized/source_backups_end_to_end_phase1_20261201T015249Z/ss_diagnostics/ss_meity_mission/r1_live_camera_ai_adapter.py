#!/usr/bin/env python3
"""Participant-owned live camera-to-Gemini detection adapter.

Subscribes to genuine ROS camera frames, preserves raw bytes and provenance,
runs the validated Gemini inference interface and builds/injects a
GenuineDetectionContext into pipeline.AI_DETECTION_CONTEXT. No organizer ground
truth is read and no detection is fabricated. The adapter is explicit: it never
starts itself, never enables opt-ins and never commands a vehicle.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pipeline
import r1_ai_detection_integration as ai
import r1_gemini_inference as gemini


CLASSIFICATION = 'PARTICIPANT_LIVE_CAMERA_AI_ADAPTER'
TOPICS = {1: '/ardupilot_iris_gimbal_0/gimbal_cam/image_raw',
          2: '/ardupilot_iris_gimbal_1/gimbal_cam/image_raw',
          3: '/ardupilot_iris_gimbal_2/gimbal_cam/image_raw',
          4: '/ardupilot_iris_gimbal_3/gimbal_cam/image_raw'}


class LiveCameraAIError(RuntimeError):
    pass


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


class LiveCameraAIAdapter:
    """Controlled adapter for one run; caller owns opt-ins and lifecycle."""

    def __init__(self, *, run_id: str, evidence_dir: Path | str,
                 max_age_s: float = 5.0):
        if not isinstance(run_id, str) or not run_id.strip():
            raise LiveCameraAIError('run id required')
        if not ai.enabled():
            raise LiveCameraAIError('AI detection integration opt-in required')
        if not gemini.enabled():
            raise LiveCameraAIError('Gemini inference opt-in required')
        if not gemini.credential_present():
            raise LiveCameraAIError('approved Gemini credential unavailable')
        self.run_id = run_id.strip()
        self.evidence_dir = Path(evidence_dir)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.max_age_s = float(max_age_s)
        if not math.isfinite(self.max_age_s) or self.max_age_s <= 0:
            raise LiveCameraAIError('invalid frame max age')
        self.log_path = self.evidence_dir / 'live_camera_ai.jsonl'
        self.pairs: list[tuple[dict, dict]] = []
        self.context: Any = None
        self.previous_context = getattr(pipeline, 'AI_DETECTION_CONTEXT', None)
        self.rejections: list[dict] = []
        self.subscriptions: list[Any] = []

    def _log(self, event: str, **detail: Any) -> dict:
        row = {'utc': _utc(), 'event': event, 'classification': CLASSIFICATION,
               'run_id': self.run_id, **detail}
        with self.log_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, sort_keys=True, default=str) + '\n')
        return row

    def _reject(self, reason: str, **detail: Any) -> None:
        row = {'reason': reason, **detail}
        self.rejections.append(row)
        self._log('REJECTED', reason=reason, **detail)

    def on_frame(self, *, uav_id: int, topic: str, data: bytes,
                 encoding: str, width: int, height: int,
                 sim_time: float, wall_time: float | None = None,
                 frame_seq: int = 0) -> int:
        """Process one genuine camera frame. Returns number of accepted markers."""
        wall = time.time() if wall_time is None else float(wall_time)
        try:
            sid = int(uav_id)
            if sid not in TOPICS or TOPICS[sid] != topic:
                raise LiveCameraAIError('invalid UAV identity or camera topic')
            if not isinstance(data, (bytes, bytearray)) or not bytes(data):
                raise LiveCameraAIError('frame bytes missing')
            if not math.isfinite(float(sim_time)) or float(sim_time) < 0:
                raise LiveCameraAIError('invalid frame timestamp')
            if not math.isfinite(wall) or abs(time.time() - wall) > self.max_age_s:
                raise LiveCameraAIError('stale camera frame')
            if int(width) <= 0 or int(height) <= 0:
                raise LiveCameraAIError('invalid image dimensions')
        except Exception as exc:
            self._reject(type(exc).__name__, detail=str(exc), uav_id=uav_id, topic=topic)
            return 0

        raw = bytes(data)
        sha = hashlib.sha256(raw).hexdigest()
        det_dir = self.evidence_dir / 'detections'
        det_dir.mkdir(parents=True, exist_ok=True)
        raw_path = det_dir / f'uav{sid}_frame{frame_seq}_{sha[:12]}.raw'
        raw_path.write_bytes(raw)
        markers, _image = pipeline.detect(raw, encoding, int(width), int(height))
        if not markers:
            self._log('FRAME', uav_id=sid, topic=topic, sha256=sha,
                      markers=[], accepted=0)
            return 0
        accepted = 0
        for marker_id, corners in markers:
            event_id = hashlib.sha256(
                f'{self.run_id}|{sid}|{frame_seq}|{sha}|{marker_id}'.encode()).hexdigest()[:32]
            frame = {
                'uav_id': sid, 'topic': topic, 'raw_observation_sha256': sha,
                'original_image': {'path': str(raw_path), 'sha256': sha,
                                   'encoding': encoding, 'width': int(width),
                                   'height': int(height)},
                'simulation_time_s': float(sim_time), 'capture_wall_time': wall,
                'source_provenance': {'source': 'opencv_aruco_image_detection',
                                      'corners': corners},
                'event_id': event_id, 'session_id': self.run_id,
                'aruco_id': int(marker_id),
            }
            try:
                validated_frame = ai.validate_frame_record(frame, now_wall=time.time(),
                                                           max_age_s=self.max_age_s)
                record = gemini.run_inference(
                    mode=gemini.CV, payload=raw, original_sha256=sha,
                    uav_id=sid, event_id=event_id, session_id=self.run_id,
                    width=int(width), height=int(height))
                validated_inference = ai.validate_inference_record(
                    record, frame=validated_frame, now_wall=time.time(),
                    max_age_s=self.max_age_s)
            except Exception as exc:
                self._reject(type(exc).__name__, detail=str(exc), sha256=sha,
                             uav_id=sid, marker_id=marker_id)
                continue
            self.pairs.append((frame, record))
            accepted += 1
            self._log('INFERENCE', uav_id=sid, marker_id=marker_id, sha256=sha,
                      model=record.get('model'), sdk=record.get('sdk'),
                      sdk_version=record.get('sdk_version'),
                      status=record.get('status'), output_sha256=record.get('output_sha256'),
                      request_wall_time=record.get('request_wall_time'),
                      response_wall_time=record.get('response_wall_time'),
                      roi_id=validated_inference['output'].get('classification'))
        if accepted:
            self._refresh_context(wall)
        self._log('FRAME', uav_id=sid, topic=topic, sha256=sha,
                  markers=[m for m, _ in markers], accepted=accepted)
        return accepted

    def _refresh_context(self, now_wall: float) -> None:
        self.context = ai.GenuineDetectionContext(
            self.pairs, run_id=self.run_id, now_wall=now_wall,
            max_age_s=self.max_age_s)
        pipeline.AI_DETECTION_CONTEXT = self.context
        self._log('CONTEXT_INSTALLED', aruco_ids=sorted(self.context.aruco_to_roi),
                  records=len(self.context.records),
                  ground_truth_used=self.context.ground_truth_used)

    def install(self, node: Any) -> list[Any]:
        """Install four ROS subscriptions on a caller-owned rclpy node."""
        from rclpy.qos import QoSProfile, ReliabilityPolicy
        from sensor_msgs.msg import Image

        qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE)
        self.subscriptions = []
        for sid, topic in TOPICS.items():
            def callback(msg, fixed_sid=sid, fixed_topic=topic):
                stamp = getattr(getattr(msg, 'header', None), 'stamp', None)
                sim_t = 0.0
                if stamp is not None:
                    sim_t = float(getattr(stamp, 'sec', 0)) + \
                            float(getattr(stamp, 'nanosec', 0)) / 1e9
                self.on_frame(uav_id=fixed_sid, topic=fixed_topic,
                              data=bytes(getattr(msg, 'data', b'')),
                              encoding=str(getattr(msg, 'encoding', '')),
                              width=int(getattr(msg, 'width', 0)),
                              height=int(getattr(msg, 'height', 0)),
                              sim_time=sim_t, frame_seq=int(getattr(msg, 'header', None)._seq)
                              if hasattr(getattr(msg, 'header', None), '_seq') else 0)
            self.subscriptions.append(
                node.create_subscription(Image, topic, callback, qos))
        self._log('SUBSCRIBED', topics=sorted(TOPICS.values()))
        return list(self.subscriptions)

    def stop(self) -> dict:
        """Restore pipeline context; never modifies command or mission flags."""
        pipeline.AI_DETECTION_CONTEXT = self.previous_context
        self.subscriptions = []
        self._log('STOPPED', accepted=len(self.pairs),
                  rejections=len(self.rejections))
        return {'accepted_pairs': len(self.pairs), 'rejections': len(self.rejections),
                'context_restored': True}
