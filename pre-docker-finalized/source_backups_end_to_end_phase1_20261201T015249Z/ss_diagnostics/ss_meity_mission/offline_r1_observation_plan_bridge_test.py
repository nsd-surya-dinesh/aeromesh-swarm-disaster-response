#!/usr/bin/env python3
"""FOCUSED TEST ONLY — observation->plan bridge. No simulation, no runtime claim."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_observation_plan_bridge as bridge  # noqa: E402

ENV = bridge.OPTIN_ENV
PRESERVED = (Path('/home/surya/pushpak_native/final_evidence/ss_roi8live_20261125T175722Z'
                  '/adapter/live/observation_events.jsonl'))


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:160]
    return False, 'no exception raised'


def image_bytes(tag):
    return (f'test-only-image-{tag}'.encode() * 4)[:64]


def make_event(tag, aruco, roi, sim_t, wall, enu, enu_source='TEST_ONLY_FIXTURE',
               session='SS_TEST_RUN', image_dir=None):
    data = image_bytes(tag)
    p = Path(image_dir) / f'{tag}.raw'
    p.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    return {
        'event_id': f'test-event-{tag}', 'session_id': session,
        'validation_status': 'VALID', 'association_status': 'ASSOCIATED',
        'aruco_id': aruco, 'roi_id': roi, 'simulation_time_s': sim_t,
        'capture_wall_time': wall, 'raw_observation_sha256': sha,
        'enu': enu, 'enu_source': enu_source,
        'detection_confidence': None, 'confidence_status': 'NOT_AVAILABLE',
        'created_by_component': 'TEST_ONLY', 'model_identity': 'TEST_ONLY',
        'detector_parameters': {'dictionary': 'DICT_4X4_50'},
        'source_provenance': {'source': 'opencv_aruco_image_detection',
                               'encoding': 'rgb8',
                               'corners': [[1.0, 1.0], [6.0, 1.0], [6.0, 6.0], [1.0, 6.0]]},
        'original_image': {'path': str(p), 'sha256': sha, 'encoding': 'rgb8',
                           'width': 8, 'height': 8},
        'gps': {'source': 'MAVLINK_GPS_RAW_INT', 'lat': -353858762,
                'lon': 1492151649, 'alt': 594990, 'fix_type': 6,
                'telemetry_sim_time_s': sim_t},
    }


def write_journal(path, events):
    path.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
    return path


def t_default_disabled():
    os.environ.pop(ENV, None)
    ok, msg = expect_error(
        lambda: bridge.build_detections(PRESERVED, poi_count=10, run_id='x'),
        'opt-in')
    return ok, {'detail': msg}


def t_preserved_journal_rejected():
    # No ENU in the genuine preserved journal -> bridge must refuse, not invent.
    os.environ[ENV] = '1'
    ok, msg = expect_error(
        lambda: bridge.build_detections(
            PRESERVED, poi_count=10, run_id='SS_MEITY_LIVE_1795630081',
            now_wall=1795630200.0, window_s=600.0),
        'enu')
    return ok, {'detail': msg}


def t_accepted_and_count_fail_closed():
    os.environ[ENV] = '1'
    wall = time.time()
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        events = [make_event('a', 0, 'roi_0', 10.0, wall, [12.0, -3.0], image_dir=d),
                  make_event('b', 1, 'roi_1', 11.0, wall + 1, [-7.0, 9.0], image_dir=d)]
        j = write_journal(d / 'obs.jsonl', events)
        out = bridge.build_detections(j, poi_count=2, run_id='SS_TEST_RUN',
                                      now_wall=wall + 5, window_s=60,
                                      allowed_enu_sources=('TEST_ONLY_FIXTURE',))
        ok = (len(out['detections']) == 2 and out['journal_sha256']
              == hashlib.sha256(j.read_bytes()).hexdigest()
              and out['ground_truth_read'] is False
              and out['coordinates_invented'] is False
              and out['accepted_events'] == 2
              and out['classification'] == bridge.CLASSIFICATION)
        ok2, msg = expect_error(
            lambda: bridge.build_detections(j, poi_count=3, run_id='SS_TEST_RUN',
                                            now_wall=wall + 5, window_s=60),
            'does not match')
        return ok and ok2, {'detail': msg, 'accepted': out['accepted_events']}


def t_replay_and_bad_enu_rejected():
    os.environ[ENV] = '1'
    wall = time.time()
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        events = [make_event('c', 2, 'roi_2', 12.0, wall, [3.0, 4.0], image_dir=d),
                  make_event('d', 3, 'roi_3', 13.0, wall, [5.0, 6.0], image_dir=d)]
        j = write_journal(d / 'obs.jsonl', events)
        replay, msg1 = expect_error(
            lambda: bridge.build_detections(j, poi_count=2, run_id='SS_OTHER_RUN',
                                            now_wall=wall + 5, window_s=60),
            'does not match')
        stale, msg2 = expect_error(
            lambda: bridge.build_detections(j, poi_count=2, run_id='SS_TEST_RUN',
                                            now_wall=wall + 5000, window_s=60),
            'does not match')
        bad = [make_event('e', 4, 'roi_4', 14.0, wall, [1.0, 2.0],
                          enu_source='UAV_GPS', image_dir=d),
               make_event('f', 5, 'roi_5', 15.0, wall, [2.0, 3.0],
                          enu_source='UAV_GPS', image_dir=d)]
        jb = write_journal(d / 'bad.jsonl', bad)
        forbidden, msg3 = expect_error(
            lambda: bridge.build_detections(jb, poi_count=2, run_id='SS_TEST_RUN',
                                            now_wall=wall + 5, window_s=60),
            'does not match')
        return (replay and stale and forbidden), {'replay': msg1, 'stale': msg2,
                                                   'forbidden': msg3}


def t_consumer_unchanged():
    p = Path(__file__).resolve().parent / 'r1_participant_mission_runtime.py'
    src = p.read_text(encoding='utf-8')
    ok = ('DetectionDerivedTruth.from_detections' in src
          and 'truth.validate_genuine()' in src
          and 'opt-in required' in src)
    return ok, {}


TESTS = [
    ('default_disabled', t_default_disabled),
    ('preserved_journal_rejected_no_enu', t_preserved_journal_rejected),
    ('accepted_and_count_fail_closed', t_accepted_and_count_fail_closed),
    ('replay_stale_forbidden_enu_rejected', t_replay_and_bad_enu_rejected),
    ('strict_consumer_unchanged', t_consumer_unchanged),
]

if __name__ == '__main__':
    os.environ.pop(ENV, None)
    results = []
    for name, fn in TESTS:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, repr(exc)
        results.append((name, ok))
        print(('PASS' if ok else 'FAIL'), name, json.dumps(detail, sort_keys=True, default=str)[:400])
    print('TOTAL', len(results), 'PASS', sum(1 for _, ok in results if ok),
          'FAIL', sum(1 for _, ok in results if not ok))
    sys.exit(0 if all(ok for _, ok in results) else 1)
