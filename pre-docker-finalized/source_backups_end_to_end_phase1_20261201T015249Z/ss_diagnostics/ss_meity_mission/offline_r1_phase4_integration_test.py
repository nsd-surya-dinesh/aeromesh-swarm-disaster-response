#!/usr/bin/env python3
"""TEST ONLY Phase 4 end-to-end interface and coverage checks. No runtime."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
sys.path.insert(0, str(BASE))
import pipeline
import r1_manifest_adapter as adapter
import r1_survey_integration as survey
import r1_phase1_integration as phase1
import r1_mission_logger as logger_mod
import r1_runtime_safety as runtime_safety
import r1_relay_integration as relay
from mesh_transport import MeshTransport
from control_panel import ControlPanel

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_phase4')
ROOT.mkdir(parents=True, exist_ok=True)
APPROVED = (ROOT / 'approved_root').resolve()
APPROVED.mkdir(parents=True, exist_ok=True)
for stale in list(APPROVED.glob('SS_MEITY_R1_*')):
    if stale.is_dir():
        shutil.rmtree(stale)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_phase4_results.json')
ORIG_LOGGER = logger_mod.APPROVED_RETENTION_ROOT
ORIG_BRIDGE = phase1.APPROVED_RETENTION_ROOT
logger_mod.APPROVED_RETENTION_ROOT = APPROVED
phase1.APPROVED_RETENTION_ROOT = APPROVED
RESULTS = []


def check(name, fn):
    try:
        RESULTS.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        RESULTS.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ValueError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def plan():
    gt = pipeline.load_ground_truth(
        Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_roi8live_20261125T175746Z'))
    return survey.build_survey_plan(adapter.build_manifest(), gt,
                                    gcs_pose=(0.0, 0.0))


def observation(valid=True):
    sha = hashlib.sha256(b'PHASE4_FRAME').hexdigest()
    return {'aruco_id': 8, 'uav_id': 1, 'event_id': 'obs-phase4',
            'raw_observation_sha256': sha,
            'original_image': {'path': 'TEST_ONLY://frame', 'sha256': sha},
            'validation_status': 'VALID' if valid else 'REJECTED',
            'association_status': 'ASSOCIATED' if valid else 'REJECTED',
            'simulation_time_s': 12.0}


def bridge(tag):
    return phase1.Phase1Bridge(run_id=tag)


def t_all_ten_pois_feasible():
    p = plan()
    assert len(p['poi_plan']) == 10
    assert all(item['feasible'] for item in p['poi_plan'])
    assert p['revisits']['unvisited_sites'] == []
    return {'pois': len(p['poi_plan']), 'unvisited': [], 'feasible': True}


def t_roi1_next_sortie():
    entry = next(e for e in plan()['revisits']['entries'] if e['site_id'] == 'roi_1')
    assert entry['feasible'] and entry['dedicated_revisit'] is True
    assert entry['visit_s'] >= 1652.0 and entry['visit_s'] <= 1652.0 + 300.0
    assert entry['visit_s'] <= 2700.0
    return {'sortie_index': entry['sortie_index'], 'visit_s': entry['visit_s'],
            'dedicated_revisit': True}


def t_roi5_lane_radius():
    entry = next(e for e in plan()['revisits']['entries'] if e['site_id'] == 'roi_5')
    assert entry['feasible'] and 50.0 < entry['nearest_waypoint_distance_m'] <= 100.0
    return {'nearest_m': entry['nearest_waypoint_distance_m'],
            'radius_m': entry['assignment_radius_m']}


def t_no_false_coverage():
    p = plan()
    assert p['claimed_complete_coverage'] is False
    assert p['allocations']['claimed_complete_coverage'] is False
    assert p['revisits']['claimed_complete_coverage'] is False
    return {'coverage_claim': False}


def t_interface_provenance():
    b = bridge('TEST_ONLY_IFACE')
    rec = b.report_if_new(observation(), sim_time=12.0)
    assert rec['image']['sha256'] == hashlib.sha256(b'PHASE4_FRAME').hexdigest()
    assert rec['observation_event_id'] == 'obs-phase4'
    assert rec['clock_domain'] in ('ROS_CLOCK', 'CAMERA_HEADER')
    return {'marker': rec['marker_id'], 'sim_time': rec['sim_time']}


def t_invalid_observation_rejected():
    b = bridge('TEST_ONLY_BAD_OBS')
    bad = observation()
    bad['event_id'] = ''
    return expect_error(lambda: b.report_if_new(bad, sim_time=12.0),
                        'observation event id missing', phase1.Phase1BridgeError)


def t_corrupted_image_hash_rejected():
    b = bridge('TEST_ONLY_BAD_SHA')
    bad = observation()
    bad['raw_observation_sha256'] = 'not-a-sha'
    return expect_error(lambda: b.report_if_new(bad, sim_time=12.0),
                        'original image sha256 invalid', phase1.Phase1BridgeError)


def t_relay_hop_over_100_rejected():
    m = adapter.build_manifest()
    positions = {v['name']: (float(i * 150), 0.0) for i, v in enumerate(m['vehicles'])}
    result = relay.build_relay_topology(m, positions, gcs_pose=(500.0, 0.0))
    assert result['violations'] and all(v['hop_m'] > 100.0 for v in result['violations'])
    return {'violations': len(result['violations'])}


def t_missing_ack_retry_behavior():
    class FakeSender:
        def __init__(self):
            self.attempts = 0

        def send(self, ev, image, packet_id=None):
            self.attempts += 1
            return {'status': 'ACK_TIMEOUT', 'packet_id': packet_id, 'attempts': self.attempts}

    sender = FakeSender()
    panel = ControlPanel({'GCS': (0.0, 0.0)}, str(ROOT / 'panel.jsonl'))
    ev = observation()
    ev.update({'observation_id': 'obs-phase4', 'aruco_id': 8, 'roi_id': 'roi_8',
               'gps': None, 'detector_completed_wall_time': 1.0,
               'detector_completed_monotonic': 1.0,
               'source_provenance': {'corners': []}})
    record = pipeline.deliver_observation(ev, b'PHASE4_FRAME', None, sender, panel)
    assert sender.attempts == 1
    assert record['direct_ack_correlated'] is False
    assert record['external_direct']['status'] == 'ACK_TIMEOUT'
    transport = (BASE / 'gcs_transport.py').read_text()
    assert 'retries: int = 3' in transport
    return {'send_attempts': sender.attempts, 'configured_retries': 3,
            'ack_correlated': False}


def t_uav_failure_and_relay_recovery():
    nodes = {'uav1': (0.0, 0.0), 'uav2': (80.0, 0.0), 'GCS': (150.0, 0.0)}
    mesh = MeshTransport(nodes, ber=0.0)
    assert mesh.route('uav1', 'GCS') == (['uav1', 'uav2', 'GCS'], [80.0, 70.0])
    mesh.fail_node('uav2')
    assert mesh.route('uav1', 'GCS') is None
    mesh.recover_node('uav2')
    assert mesh.route('uav1', 'GCS') == (['uav1', 'uav2', 'GCS'], [80.0, 70.0])
    return {'failed_route': None, 'recovered_route': True}


def t_battery_return():
    rec = runtime_safety.gates.battery_return_gate(ratio=0.19, elapsed_s=100.0)
    assert rec['return'] and rec['rtl'] is False
    return {'return': True, 'rtl': False, 'reserve': rec['reserve']}


def t_landing_verification():
    bad = runtime_safety.gates.landing_verified({'source': 'COMMAND_ACK', 'at_pad': True})
    rtl = runtime_safety.gates.landing_verified({'source': 'INDEPENDENT', 'at_pad': True,
                                                'rtl_used': True})
    good = runtime_safety.gates.landing_verified({'source': 'INDEPENDENT', 'at_pad': True})
    assert bad['landing_verified'] is False and rtl['landing_verified'] is False
    assert good['landing_verified'] is True
    return {'ack_rejected': True, 'rtl_rejected': True, 'independent': True}


def t_abort_and_archive_finalization():
    archive = ROOT / 'phase4_archive.tar.gz'
    archive.write_bytes(b'PHASE4_ARCHIVE')
    before = hashlib.sha256(archive.read_bytes()).hexdigest()
    b = bridge('TEST_ONLY_ARCHIVE')
    b.mission_start(sim_time=1.0)
    b.mission_terminal('abort', sim_time=2.0, note='TEST_ONLY abort')
    ref = b.reference_archive(archive)
    manifest = b.finalize()
    assert ref['sha256'] == before and ref['modified'] is False
    assert manifest['mission_lifecycle']['aborted'] is True
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == before
    return {'archive_unmodified': True, 'abort_recorded': True,
            'manifest_files': len(manifest['files'])}


def t_startup_entrypoint_arguments():
    text = (BASE / 'deployment/full_mission_entrypoint.sh').read_text()
    for marker in ('--mode live', '--duration', '--evidence-dir', '--ground-truth',
                   '--safety-config', '--archive-path', 'exec python3'):
        assert marker in text
    return {'startup_command': True}


def t_dockerfile_static_safety():
    text = (BASE / 'deployment/Dockerfile.full_mission').read_text()
    assert 'PHYSICAL_ENABLED=false' in text and 'COMMAND_ENABLE=false' in text
    assert 'DRY_RUN=true' in text and 'ARG MISSION_BASE' in text
    assert 'uavsim' not in text and 'meity_grand_challenge' not in text
    return {'docker_static': True, 'organizer_assets_copied': False}


def t_recovery_procedure_documented():
    doc = Path('/home/surya/pushpak_native') / 'final_evidence' / 'SS_MEITY_PHASE3_STARTUP_AND_RECOVERY.md'
    text = doc.read_text()
    for marker in ('safety_abort.jsonl', 'terminal_note.jsonl', 'Recovery after abort',
                   'Re-run focused suite'):
        assert marker in text
    return {'recovery_documented': True}


def t_no_physical_mavlink_in_live_pipeline():
    text = (BASE / 'pipeline.py').read_text()
    assert 'command_long_send' not in text
    assert 'set_mode("GUIDED")' not in text
    assert 'mavutil.mavlink_connection' in text  # passive telemetry only
    return {'physical_commands': False, 'passive_telemetry_only': True}


def t_completion_fence():
    text = (BASE / 'pipeline.py').read_text()
    core = (BASE / 'mission_core.py').read_text()
    assert all(x not in text for x in ('complete_task_with_evidence', 'r1_execution_evidence'))
    assert 'reason="execution_evidence_required"' in core
    return {'guarded_completion': False, 'complete_task_disabled': True}


def t_protected_hashes():
    expected = {
        Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml'):
            '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a',
        Path('/home/surya/pushpak_native/meity_grand_challenge/test/params.yaml'):
            '3c563854d64f6e32c450b816e232c7f2f4627e8ab34a2b4589a8230670629f2d',
    }
    for path, digest in expected.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    return {'protected_files': len(expected), 'unchanged': True}


CASES = [
 ('all_ten_pois_feasible', t_all_ten_pois_feasible),
 ('roi1_next_sortie', t_roi1_next_sortie),
 ('roi5_lane_radius', t_roi5_lane_radius),
 ('no_false_coverage', t_no_false_coverage),
 ('interface_provenance', t_interface_provenance),
 ('invalid_observation_rejected', t_invalid_observation_rejected),
 ('corrupted_image_hash_rejected', t_corrupted_image_hash_rejected),
 ('relay_hop_over_100_rejected', t_relay_hop_over_100_rejected),
 ('missing_ack_retry_behavior', t_missing_ack_retry_behavior),
 ('uav_failure_and_relay_recovery', t_uav_failure_and_relay_recovery),
 ('battery_return', t_battery_return),
 ('landing_verification', t_landing_verification),
 ('abort_and_archive_finalization', t_abort_and_archive_finalization),
 ('startup_entrypoint_arguments', t_startup_entrypoint_arguments),
 ('dockerfile_static_safety', t_dockerfile_static_safety),
 ('recovery_procedure_documented', t_recovery_procedure_documented),
 ('no_physical_mavlink_in_live_pipeline', t_no_physical_mavlink_in_live_pipeline),
 ('completion_fence', t_completion_fence),
 ('protected_hashes', t_protected_hashes),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in RESULTS if x['status'] == 'PASS')
logger_mod.APPROVED_RETENTION_ROOT = ORIG_LOGGER
phase1.APPROVED_RETENTION_ROOT = ORIG_BRIDGE
OUT.write_text(json.dumps({'classification': 'TEST_ONLY',
                           'note': 'No production evidence or mission success fabricated',
                           'tests': RESULTS,
                           'summary': {'count': len(RESULTS), 'passed': passed,
                                       'failed': len(RESULTS) - passed}},
                          indent=2, sort_keys=True))
for x in RESULTS:
    print(x['status'], x['name'], str(x['detail'])[:180])
print('TOTAL', len(RESULTS), 'PASS', passed, 'FAIL', len(RESULTS) - passed)
if passed != len(RESULTS):
    raise SystemExit(1)
