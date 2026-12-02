#!/usr/bin/env python3
"""TEST ONLY Phase 1 integration and safety coverage. No runtime or organizer write."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_manifest_adapter as adapter
import r1_mission_logger as logger_mod
import r1_phase1_integration as phase1
import r1_safety_gates as safety

ROOT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_r1_phase1')
ROOT.mkdir(parents=True, exist_ok=True)
APPROVED = (ROOT / 'approved_root').resolve()
APPROVED.mkdir(parents=True, exist_ok=True)
for stale in list(APPROVED.glob('SS_MEITY_R1_*')):
    if stale.is_dir():
        shutil.rmtree(stale)
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_meity_phase1_integration_results.json')
ORIG_LOGGER_ROOT = logger_mod.APPROVED_RETENTION_ROOT
ORIG_BRIDGE_ROOT = phase1.APPROVED_RETENTION_ROOT
logger_mod.APPROVED_RETENTION_ROOT = APPROVED
phase1.APPROVED_RETENTION_ROOT = APPROVED
results = []


def check(name, fn):
    try:
        results.append({'name': name, 'status': 'PASS', 'detail': fn() or {}})
    except Exception as exc:
        import traceback
        results.append({'name': name, 'status': 'FAIL', 'detail': traceback.format_exc()})


def expect_error(fn, reason, exc_type=ValueError):
    try:
        fn()
    except exc_type as exc:
        assert reason in str(exc), (reason, str(exc))
        return {'rejected': True, 'reason': str(exc)}
    raise AssertionError(f'{reason} was not rejected')


def bridge(run_id):
    return phase1.Phase1Bridge(run_id=run_id)


def event(marker=8, uav=1):
    sha = hashlib.sha256(b'TEST_ONLY_FRAME').hexdigest()
    return {'aruco_id': marker, 'uav_id': uav, 'event_id': 'obs-8',
            'raw_observation_sha256': sha,
            'original_image': {'path': 'TEST_ONLY://raw/frame', 'sha256': sha},
            'simulation_time_s': 12.0}


# --- manifest adapter ---------------------------------------------------------
def t_manifest_names():
    names = adapter.read_manifest_names()
    assert [names[i] for i in range(1, 5)] == ['ardupilot_iris_gimbal_%d' % i for i in range(4)]
    return {'sysids': sorted(names)}


def t_manifest_endpoints():
    m = adapter.build_manifest()
    assert [v['telemetry'] for v in m['vehicles']] == [f'127.0.0.1:{14650+10*i}' for i in range(4)]
    assert [v['command'] for v in m['vehicles']] == [f'127.0.0.1:{14651+10*i}' for i in range(4)]
    assert m['organizer_endpoints_consumed'] is False
    return {'vehicles': len(m['vehicles']), 'organizer_endpoints_consumed': False}


def t_manifest_wrong_sysid():
    return expect_error(lambda: adapter.resolve(adapter.build_manifest(), 9),
                        'SYSID missing or ambiguous', adapter.ManifestAdapterError)


def t_manifest_wildcard_rejected():
    entry = adapter.resolve(adapter.build_manifest(), 1)
    bad = dict(entry, telemetry='0.0.0.0:14550')
    return expect_error(lambda: adapter.validate_connection(bad),
                        'wildcard or non-localhost', adapter.ManifestAdapterError)


def t_manifest_approved_connection():
    entry = adapter.resolve(adapter.build_manifest(), 2)
    result = adapter.validate_connection(entry)
    assert result['validated'] and result['connection_opened'] is False
    return result


# --- safety gates -------------------------------------------------------------
def t_tree_clearance_requires_threshold():
    return expect_error(lambda: safety.tree_clearance([(0.0, 0.0)], trees=[(1.0, 1.0)],
                                                      clearance_m=None),
                        'tree clearance threshold not supplied', safety.SafetyGateError)


def t_tree_clearance_detects_violation():
    result = safety.tree_clearance([(0.0, 0.0)], trees=[(5.0, 0.0)], clearance_m=10.0)
    assert result['pass'] is False and result['violations'][0]['distance_m'] == 5.0
    return result


def t_separation_r_safe():
    positions = {1: (0.0, 0.0), 2: (6.0, 0.0)}
    result = safety.separation(positions)
    assert result['pass'] is False and result['r_safe_m'] == 20.0
    clear = safety.separation({1: (0.0, 0.0), 2: (25.0, 0.0)})
    assert clear['pass'] is True
    return {'violation': result['violations'], 'clear': clear['pass']}


def t_takeoff_spawn_strategy():
    positions = {1: (0.0, 0.0, 11.0), 2: (6.0, 0.0, 0.0)}
    hold = safety.takeoff_clearance(positions, candidate=2, vertical_layer_m=None)
    assert hold['decision'] == 'HOLD' and hold['reason'] == 'SPAWNS_6M_BELOW_R_SAFE_20M'
    layered = safety.takeoff_clearance(positions, candidate=2, vertical_layer_m=10.0)
    assert layered['decision'] == 'CLEAR'
    return {'hold': hold['decision'], 'layered': layered['decision']}


def t_stale_and_link_loss_owner():
    assert safety.stale_telemetry(6.0) is True
    no_owner = expect_error(lambda: safety.link_loss_failsafe(age_s=9.0, owner=None),
                            'failsafe owner not supplied', safety.SafetyGateError)
    owned = safety.link_loss_failsafe(age_s=9.0, owner='SS_SIM_OPERATOR')
    assert owned['action'] == 'HOLD_AND_ABORT_IF_STALE' and owned['commands_issued'] is False
    return {'no_owner': no_owner, 'owned': owned['action']}


def t_emergency_stop_logs_abort():
    b = bridge('TEST_ONLY_ESTOP')
    b.mission_start(sim_time=10.0)
    rec = safety.emergency_stop(reason='TEST_ONLY link loss', owner='SS_SIM_OPERATOR',
                                sim_time=15.0, logger=b.logger)
    assert rec['mission_logged'] and rec['commands_issued'] is False
    return rec


def t_battery_return_gate():
    rec = safety.battery_return_gate(ratio=0.19, elapsed_s=100.0)
    assert rec['return'] and rec['rtl'] is False
    budget = safety.battery_return_gate(ratio=0.8, elapsed_s=900.0)
    assert budget['return'] and budget['budget_expired']
    return {'low_battery_return': rec['return'], 'budget_return': budget['return']}


def t_landing_requires_independent_proof():
    bad = safety.landing_verified({'source': 'COMMAND_ACK', 'at_pad': True})
    assert bad['landing_verified'] is False
    good = safety.landing_verified({'source': 'INDEPENDENT', 'at_pad': True})
    assert good['landing_verified'] is True and good['rtl'] is False
    rtl = safety.landing_verified({'source': 'INDEPENDENT', 'at_pad': True,
                                   'rtl_used': True})
    assert rtl['landing_verified'] is False and rtl['reason'] == 'RTL_PROHIBITED'
    return {'ack_rejected': True, 'independent_accepted': True,
            'rtl_rejected': True}


def t_protected_tree_read():
    trees = safety.load_tree_positions()
    assert len(trees) > 1000
    return {'tree_positions': len(trees), 'read_only': True}


# --- bridge interfaces --------------------------------------------------------
def t_interface1_lifecycle():
    b = bridge('TEST_ONLY_IF1')
    b.mission_start(sim_time=10.0)
    b.mission_terminal('end', sim_time=20.0, note='TEST_ONLY')
    recs = [json.loads(x) for x in b.logger.files['mission'].read_text().splitlines()]
    assert [r['event'] for r in recs] == ['start', 'end']
    return {'events': [r['event'] for r in recs]}


def t_interface2_manifest_identity():
    b = bridge('TEST_ONLY_IF2')
    assert b.vehicle_name(1) == 'ardupilot_iris_gimbal_0'
    return {'name': b.vehicle_name(3)}


def t_interface3_report_provenance():
    b = bridge('TEST_ONLY_IF3')
    rec = b.report_if_new(event(), sim_time=12.0)
    assert rec['image']['sha256'] == hashlib.sha256(b'TEST_ONLY_FRAME').hexdigest()
    assert b.report_if_new(event(), sim_time=13.0) is None
    return {'marker': rec['marker_id'], 'duplicate_suppressed': True}


def t_interface3_mismatched_image():
    b = bridge('TEST_ONLY_IF3BAD')
    ev = event()
    ev['original_image']['sha256'] = 'b' * 64
    return expect_error(lambda: b.report_if_new(ev, sim_time=12.0),
                        'image provenance mismatch', phase1.Phase1BridgeError)


def t_interface4_comms_relay_order():
    b = bridge('TEST_ONLY_IF4')
    hops = [{'from': 'uav1', 'to': 'uav2'}, {'from': 'uav2', 'to': 'GCS'}]
    recs = b.comms_from_hops(hops, sim_time=13.0)
    assert [r['to'] for r in recs] == ['ardupilot_iris_gimbal_1', 'GCS']
    assert recs[0]['source'] == 'MESH_SIMULATOR_MODEL'
    assert recs[0]['measurement_class'] == 'SIMULATION_MODEL'
    assert b.relay_order == ['ardupilot_iris_gimbal_0', 'ardupilot_iris_gimbal_1']
    return {'hops': len(recs), 'relay_order': b.relay_order,
            'source': recs[0]['source']}


def t_interface5_clock_alias():
    b = bridge('TEST_ONLY_IF5')
    assert b.clock('ROS_CLOCK') == 'ROS_CLOCK'
    assert b.active_clock_domain == 'ROS_CLOCK'
    assert b.clock('CAMERA_HEADER_FALLBACK') == 'CAMERA_HEADER'
    assert b.active_clock_domain == 'CAMERA_HEADER'
    return expect_error(lambda: b.clock('WALL_TIME'), 'unsupported clock domain',
                        logger_mod.MissionLoggerError)


def t_interface5_record_domain_tracks_clock():
    b = bridge('TEST_ONLY_IF5B')
    rec = b.report_if_new(event(), sim_time=12.0)
    assert rec['clock_domain'] == 'CAMERA_HEADER'
    b.clock('ROS_CLOCK')
    comms = b.comms_from_hops([{'from': 'uav1', 'to': 'GCS'}], sim_time=13.0)[0]
    assert comms['clock_domain'] == 'ROS_CLOCK'
    manifest = b.finalize()
    assert manifest['clock_domain'] == 'ROS_CLOCK'
    return {'report_domain': rec['clock_domain'], 'comms_domain': comms['clock_domain']}


def t_interface6_folder_layout():
    b = bridge('TEST_ONLY_IF6')
    assert b.mission_log_dir.name == 'mission_log' and b.mission_log_dir.is_dir()
    assert b.logger.archive_dir.is_dir()
    return {'mission_log': str(b.mission_log_dir.relative_to(b.run_dir))}


def t_interface7_finalize_and_archive():
    archive = ROOT / 'TEST_ONLY_IF7.tar.gz'
    archive.write_bytes(b'TEST_ONLY_PHASE1_ARCHIVE')
    before = hashlib.sha256(archive.read_bytes()).hexdigest()
    b = bridge('TEST_ONLY_IF7')
    b.mission_start(sim_time=1.0)
    ref = b.reference_archive(archive)
    manifest = b.finalize()
    assert ref['sha256'] == before and ref['modified'] is False
    assert manifest['guarded_completion']['complete_task_enabled'] is False
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == before
    return {'archive_unmodified': True, 'files': len(manifest['files'])}


def t_guarded_completion_fence():
    fence = phase1.guarded_completion_blocked()
    assert fence['guarded_completion'] is False and fence['complete_task_enabled'] is False
    return fence


# --- wiring / preservation ----------------------------------------------------
def t_pipeline_wiring_present_but_completion_disabled():
    pipeline = (Path(__file__).resolve().parent / 'pipeline.py').read_text()
    for marker in ('r1_phase1_integration', 'phase1_bridge', 'finalize_phase1_evidence'):
        assert marker in pipeline
    for forbidden in ('complete_task_with_evidence', 'r1_execution_evidence'):
        assert forbidden not in pipeline
    core = (Path(__file__).resolve().parent / 'mission_core.py').read_text()
    assert 'reason="execution_evidence_required"' in core
    return {'phase1_wired': True, 'guarded_completion_unwired': True}


def t_register_v6_permission_recorded():
    reg_path = Path('/home/surya/pushpak_native') / 'final_evidence' / 'ss_meity_r1_authorization_tracking_v6.json'
    reg = json.loads(reg_path.read_text())
    assert reg['gates']['status_map']['G10'] == 'SS_AUTHORITY_WIRING_PERMISSION_RECORDED_NOT_APPLIED'
    assert reg['R1_runtime']['status'] == 'NOT_GRANTED'
    assert reg['complete_task_enabled'] is False
    return {'G10': reg['gates']['status_map']['G10'], 'R1_runtime': 'NOT_GRANTED'}


CASES = [
 ('manifest_names', t_manifest_names),
 ('manifest_endpoints', t_manifest_endpoints),
 ('manifest_wrong_sysid', t_manifest_wrong_sysid),
 ('manifest_wildcard_rejected', t_manifest_wildcard_rejected),
 ('manifest_approved_connection', t_manifest_approved_connection),
 ('tree_clearance_requires_threshold', t_tree_clearance_requires_threshold),
 ('tree_clearance_detects_violation', t_tree_clearance_detects_violation),
 ('separation_r_safe', t_separation_r_safe),
 ('takeoff_spawn_strategy', t_takeoff_spawn_strategy),
 ('stale_and_link_loss_owner', t_stale_and_link_loss_owner),
 ('emergency_stop_logs_abort', t_emergency_stop_logs_abort),
 ('battery_return_gate', t_battery_return_gate),
 ('landing_requires_independent_proof', t_landing_requires_independent_proof),
 ('protected_tree_read', t_protected_tree_read),
 ('interface1_lifecycle', t_interface1_lifecycle),
 ('interface2_manifest_identity', t_interface2_manifest_identity),
 ('interface3_report_provenance', t_interface3_report_provenance),
 ('interface3_mismatched_image', t_interface3_mismatched_image),
 ('interface4_comms_relay_order', t_interface4_comms_relay_order),
 ('interface5_clock_alias', t_interface5_clock_alias),
 ('interface5_record_domain_tracks_clock', t_interface5_record_domain_tracks_clock),
 ('interface6_folder_layout', t_interface6_folder_layout),
 ('interface7_finalize_and_archive', t_interface7_finalize_and_archive),
 ('guarded_completion_fence', t_guarded_completion_fence),
 ('pipeline_wiring_present_but_completion_disabled', t_pipeline_wiring_present_but_completion_disabled),
 ('register_v6_permission_recorded', t_register_v6_permission_recorded),
]

for name, fn in CASES:
    check(name, fn)

passed = sum(1 for x in results if x['status'] == 'PASS')
logger_mod.APPROVED_RETENTION_ROOT = ORIG_LOGGER_ROOT
phase1.APPROVED_RETENTION_ROOT = ORIG_BRIDGE_ROOT
OUT.write_text(json.dumps({'classification': 'TEST_ONLY', 'tests': results,
                           'summary': {'count': len(results), 'passed': passed,
                                       'failed': len(results) - passed}},
                          indent=2, sort_keys=True))
for item in results:
    print(item['status'], item['name'], str(item['detail'])[:180])
print('TOTAL', len(results), 'PASS', passed, 'FAIL', len(results) - passed)
if passed != len(results):
    raise SystemExit(1)
