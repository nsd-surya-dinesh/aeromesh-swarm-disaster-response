#!/usr/bin/env python3
"""FOCUSED TEST ONLY — step 4 genuine camera/AI detection integration."""
from __future__ import annotations

import hashlib, json, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_ai_detection_integration as ai
import pipeline

TMP = Path(tempfile.mkdtemp(prefix='ss_ai_det_step4_'))
NOW = time.time()
OLD_ENV = os.environ.get(ai.OPTIN_ENV)
os.environ[ai.OPTIN_ENV] = '1'
RUN = 'SS_TEST_RUN'


def frame(*, sid=1, sim=10.0, wall=None, marker=1, event='evt-1', sha=None, gt=False):
    wall = NOW if wall is None else wall
    data = (b'test-only-frame-' + str(sid).encode() + str(marker).encode()) * 4
    digest = sha or hashlib.sha256(data).hexdigest()
    path = TMP / ('frame_%d_%d_%s.raw' % (sid, marker, digest[:8]))
    path.write_bytes(b'tampered' if sha and sha != hashlib.sha256(data).hexdigest() else data)
    doc = {
        'uav_id': sid, 'topic': ai.EXPECTED_TOPICS.get(sid, ai.EXPECTED_TOPICS[1]),
        'aruco_id': marker, 'session_id': RUN, 'event_id': event,
        'simulation_time_s': sim, 'capture_wall_time': wall,
        'raw_observation_sha256': digest,
        'original_image': {'path': str(path), 'sha256': digest,
                           'encoding': 'rgb8', 'width': 640, 'height': 480},
        'source_provenance': {'source': 'opencv_aruco_image_detection',
                              'corners': [[1, 1], [6, 1], [6, 6], [1, 6]]},
    }
    if gt:
        doc['ground_truth'] = {'activation': {1: 0.0}}
    return doc


def inference(fr, *, status='INFERENCE_COMPLETED', req=None, res=None, gt=False):
    req = NOW - 0.5 if req is None else req
    res = NOW - 0.2 if res is None else res
    out = {'classification': 'survivor', 'priority': 5.0, 'hazard': 'none',
           'recommendation': 'inspect', 'confidence': 0.8,
           'image_region': {'source': 'GEMINI_CV_IMAGE_REGION',
                            'centroid_px': [320.0, 240.0]}}
    if gt:
        out['true_enu'] = [1.0, 2.0]
    return {'status': status, 'classification': 'GENUINE_GEMINI_INFERENCE',
            'input_sha256': fr['raw_observation_sha256'],
            'original_sha256': fr['raw_observation_sha256'],
            'uav_id': fr['uav_id'], 'event_id': fr['event_id'],
            'session_id': fr['session_id'], 'request_wall_time': req,
            'response_wall_time': res, 'model': 'gemini-3.8-flash',
            'output': out, 'output_sha256': 'a' * 64,
            'output_full': {}}


def context(pairs=None, **kwargs):
    if pairs is None:
        fr = frame(); pairs = [(fr, inference(fr))]
    return ai.GenuineDetectionContext(pairs, run_id=RUN, now_wall=NOW, **kwargs)


def expect_unavailable(fn, needle):
    try:
        fn()
    except ai.DetectionUnavailable as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:150]
    return False, 'no exception raised'


def t_successful_context():
    ctx = context()
    roi, activation = ctx.identity_for(1, 10.0)
    return roi == 'roi_1' and activation == 10.0 and ctx.ground_truth_used is False, {
        'roi': roi}


def t_missing_frames():
    ok, msg = expect_unavailable(lambda: context([]), 'evidence missing')
    return ok, {'detail': msg}


def t_stale_frame():
    fr = frame(wall=NOW - 100)
    ok, msg = expect_unavailable(lambda: context([(fr, inference(fr))]), 'stale')
    return ok, {'detail': msg}


def t_invalid_identity():
    fr = frame(sid=9)
    ok, msg = expect_unavailable(lambda: context([(fr, inference(fr))]), 'identity')
    return ok, {'detail': msg}


def t_altered_image():
    fr = frame(sha='b' * 64)
    ok, msg = expect_unavailable(lambda: context([(fr, inference(fr))]), 'altered')
    return ok, {'detail': msg}


def t_invalid_timestamps():
    fr = frame()
    rec = inference(fr, req=NOW, res=NOW - 1)
    ok, msg = expect_unavailable(lambda: context([(fr, rec)]), 'timestamps')
    return ok, {'detail': msg}


def t_unavailable_inference():
    fr = frame()
    ok, msg = expect_unavailable(
        lambda: context([(fr, inference(fr, status='UNAVAILABLE'))]), 'inference unavailable')
    return ok, {'detail': msg}


def t_false_roi_activation():
    ctx = context()
    ok, msg = expect_unavailable(lambda: ctx.identity_for(1, 9.0), 'activation')
    return ok, {'detail': msg}


def t_ground_truth_injection():
    fr = frame(gt=True)
    ok1, msg1 = expect_unavailable(lambda: context([(fr, inference(fr))]), 'ground-truth')
    fr2 = frame(event='evt-2')
    ok2, msg2 = expect_unavailable(
        lambda: context([(fr2, inference(fr2, gt=True))]), 'ground-truth')
    return ok1 and ok2, {'detail': msg1 + ' | ' + msg2}


def t_production_fail_closed_without_context():
    class Safety:
        def validate(self): return {'status': 'PASS'}
    old_ctx = pipeline.AI_DETECTION_CONTEXT
    pipeline.AI_DETECTION_CONTEXT = None
    try:
        ok, msg = expect_unavailable(
            lambda: pipeline._run_live(1, TMP, safety_config=Safety()), 'DETECTION_UNAVAILABLE')
    except RuntimeError as exc:
        ok, msg = 'DETECTION_UNAVAILABLE' in str(exc), str(exc)[:150]
    finally:
        pipeline.AI_DETECTION_CONTEXT = old_ctx
    return ok, {'detail': msg}


def t_gt_path_is_offline_compat_only():
    src = Path(pipeline.__file__).read_text(encoding='utf-8')
    return ('OFFLINE_GROUND_TRUTH_COMPATIBILITY' in src
            and 'DETECTION_UNAVAILABLE' in src), {}


TESTS = [
    ('successful_context', t_successful_context),
    ('missing_frames', t_missing_frames),
    ('stale_frame', t_stale_frame),
    ('invalid_identity', t_invalid_identity),
    ('altered_image', t_altered_image),
    ('invalid_timestamps', t_invalid_timestamps),
    ('unavailable_inference', t_unavailable_inference),
    ('false_roi_activation', t_false_roi_activation),
    ('ground_truth_injection', t_ground_truth_injection),
    ('production_fail_closed_without_context', t_production_fail_closed_without_context),
    ('gt_path_offline_compat_only', t_gt_path_is_offline_compat_only),
]

if __name__ == '__main__':
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, str(detail)[:220])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    if OLD_ENV is None:
        os.environ.pop(ai.OPTIN_ENV, None)
    else:
        os.environ[ai.OPTIN_ENV] = OLD_ENV
    sys.exit(0 if all(ok for _, ok in results) else 1)
