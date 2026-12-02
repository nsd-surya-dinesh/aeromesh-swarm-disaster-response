#!/usr/bin/env python3
"""TEST ONLY synthetic-frame checks for the live camera-to-AI adapter.

All frames and inference outputs below are synthetic TEST ONLY fixtures. No ROS
topic, Gazebo, SITL, Gemini API or mission runtime is used.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
ROOT = Path('/home/surya/pushpak_native')
sys.path.insert(0, str(BASE))
import pipeline
import r1_ai_detection_integration as ai
import r1_gemini_inference as gemini
import r1_live_camera_ai_adapter as adapter

RESULTS = []
OUT = ROOT / 'final_evidence/ss_meity_live_camera_ai_adapter_results.json'
RAW = b'TEST_ONLY_SYNTHETIC_FRAME_BYTES' * 8
SHA = hashlib.sha256(RAW).hexdigest()


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, needle, exc=Exception):
    try:
        fn()
    except exc as error:
        assert needle in str(error), (needle, str(error))
        return {'rejected': True, 'reason': str(error)}
    raise AssertionError(needle + ' was not rejected')


class Environment:
    def __init__(self, *, enable=True, credential=True, markers=None, inference='ok'):
        self.enable = enable
        self.credential = credential
        self.markers = markers if markers is not None else [
            (0, [[1.0, 2.0], [3.0, 2.0], [3.0, 4.0], [1.0, 4.0]])]
        self.inference = inference
        self.saved = {}
        self.detect = pipeline.detect
        self.run_inference = gemini.run_inference

    def __enter__(self):
        for key in (ai.OPTIN_ENV, gemini.ENABLE_ENV):
            self.saved[key] = os.environ.get(key)
            if self.enable:
                os.environ[key] = '1'
            else:
                os.environ.pop(key, None)
        self.saved['credential'] = gemini.credential_present
        gemini.credential_present = lambda: self.credential
        self.saved['detect'] = pipeline.detect
        pipeline.detect = lambda data, enc, w, h: (list(self.markers), None)
        self.saved['run_inference'] = gemini.run_inference
        def fake_inference(**kwargs):
            if self.inference == 'bad':
                return {'status': 'UNAVAILABLE', 'output': None}
            now = time.time()
            output = {'classification': 'survivor', 'priority': 1.0, 'hazard': 'none',
                      'recommendation': 'inspect', 'confidence': 0.9,
                      'image_region': {'source': 'GEMINI_CV_IMAGE_REGION',
                                       'centroid_px': [10, 10]}}
            return {'status': 'INFERENCE_COMPLETED',
                    'classification': 'GENUINE_GEMINI_INFERENCE',
                    'model': 'TEST_ONLY_MODEL', 'sdk': 'google-genai',
                    'sdk_version': 'TEST_ONLY', 'uav_id': kwargs['uav_id'],
                    'event_id': kwargs['event_id'], 'session_id': kwargs['session_id'],
                    'input_sha256': hashlib.sha256(kwargs['payload']).hexdigest(),
                    'original_sha256': kwargs['original_sha256'],
                    'request_wall_time': now, 'response_wall_time': now + 0.01,
                    'output': output,
                    'output_sha256': hashlib.sha256(json.dumps(output, sort_keys=True).encode()).hexdigest()}
        gemini.run_inference = fake_inference
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if key in ('credential', 'detect', 'run_inference'):
                if key == 'credential':
                    gemini.credential_present = value
                elif key == 'detect':
                    pipeline.detect = value
                else:
                    gemini.run_inference = value
            elif value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        pipeline.AI_DETECTION_CONTEXT = None


def frame(**changes):
    value = {'uav_id': 1, 'topic': adapter.TOPICS[1], 'data': RAW,
             'encoding': 'rgb8', 'width': 8, 'height': 4, 'sim_time': 1.0,
             'wall_time': time.time(), 'frame_seq': 1}
    value.update(changes)
    return value


def make_adapter(root):
    return adapter.LiveCameraAIAdapter(run_id='SS_AI_TEST', evidence_dir=root / 'frames')


def t_valid_frame_creates_context():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_valid_'))
    with Environment():
        a = make_adapter(root)
        n = a.on_frame(**frame())
        assert n == 1, n
        assert pipeline.AI_DETECTION_CONTEXT is a.context
        assert a.context.ground_truth_used is False
        assert a.context.aruco_to_roi == {0: 'roi_0'}
        assert len(a.context.records) == 1
        return {'accepted': n, 'roi_ids': sorted(a.context.aruco_to_roi)}


def t_missing_optin():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_optin_'))
    with Environment(enable=False):
        return expect_error(lambda: make_adapter(root), 'opt-in required',
                            adapter.LiveCameraAIError)


def t_missing_credential():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_cred_'))
    with Environment(credential=False):
        return expect_error(lambda: make_adapter(root), 'credential unavailable',
                            adapter.LiveCameraAIError)


def t_invalid_uav_or_topic():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_uav_'))
    with Environment():
        a = make_adapter(root)
        n = a.on_frame(**frame(uav_id=9))
        assert n == 0 and not a.pairs and a.rejections
        return {'accepted': n, 'rejections': len(a.rejections)}


def t_stale_frame():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_stale_'))
    with Environment():
        a = make_adapter(root)
        n = a.on_frame(**frame(wall_time=time.time() - 60))
        assert n == 0 and not a.pairs and a.rejections
        return {'accepted': n, 'rejections': len(a.rejections)}


def t_invalid_inference():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_invalid_'))
    with Environment(inference='bad'):
        a = make_adapter(root)
        n = a.on_frame(**frame())
        assert n == 0 and not a.pairs and a.rejections
        return {'accepted': n, 'rejections': len(a.rejections)}


def t_no_marker_no_detection():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_nomarker_'))
    with Environment(markers=[]):
        a = make_adapter(root)
        n = a.on_frame(**frame())
        assert n == 0 and not a.pairs and a.context is None
        return {'accepted': n, 'context': None}


def t_no_ground_truth_fallback():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_gt_'))
    with Environment():
        a = make_adapter(root)
        a.on_frame(**frame())
        assert 'ground_truth' not in json.dumps(a.context.records).lower()
        assert a.context.aruco_to_roi == {0: 'roi_0'}
        return {'ground_truth_used': a.context.ground_truth_used}


def t_logs_and_cleanup():
    root = Path(tempfile.mkdtemp(prefix='ss_ai_logs_'))
    with Environment():
        a = make_adapter(root)
        a.on_frame(**frame())
        text = a.log_path.read_text(encoding='utf-8')
        assert 'INFERENCE' in text and 'CONTEXT_INSTALLED' in text and SHA in text
        verdict = a.stop()
        assert pipeline.AI_DETECTION_CONTEXT is None
        assert verdict['context_restored'] is True
        return {'events': len(text.splitlines()), 'context_restored': True}


CASES = [
    ('valid_frame_creates_context', t_valid_frame_creates_context),
    ('missing_optin', t_missing_optin),
    ('missing_credential', t_missing_credential),
    ('invalid_uav_or_topic', t_invalid_uav_or_topic),
    ('stale_frame', t_stale_frame),
    ('invalid_inference', t_invalid_inference),
    ('no_marker_no_detection', t_no_marker_no_detection),
    ('no_ground_truth_fallback', t_no_ground_truth_fallback),
    ('logs_and_cleanup', t_logs_and_cleanup),
]
for name, fn in CASES:
    check(name, fn)
passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
OUT.write_text(json.dumps({'classification': 'TEST_ONLY_SYNTHETIC_FRAMES',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for item in RESULTS:
    print(item['status'], item['name'], str(item['detail'])[:170])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
