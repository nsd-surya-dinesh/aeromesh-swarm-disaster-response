#!/usr/bin/env python3
"""Run the complete reproducible SS MEITY regression set.

Tests are offline or explicitly labelled localhost integration. The runner
starts no simulation and sends no MAVLink commands.
"""
import json
import os
import re
import subprocess
import tempfile
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_offline_regression_task9_final_20261129.json')
TESTS = [
    ('mission_core', BASE / 'offline_tests_20261125T080519Z.py'),
    ('mission_safety', BASE / 'offline_mission_safety_test.py'),
    ('genuine_frame_integration', BASE / 'offline_genuine_detection_integration_test.py'),
    ('transfer_protocol', BASE / 'offline_transfer_protocol_test.py'),
    ('gcs_transport', BASE / 'offline_gcs_transport_integration_test.py'),
    ('gcs_protocol_security', BASE / 'offline_gcs_protocol_security_test.py'),
    ('localhost_relay_chain', BASE / 'offline_localhost_relay_chain_test.py'),
    ('mesh_transport', BASE / 'offline_mesh_transport_integration_test.py'),
    ('delivery_metrics', BASE / 'offline_delivery_metrics_test.py'),
    ('resilience', BASE / 'offline_resilience_test.py'),
    ('control_panel', BASE / 'offline_control_panel_test.py'),
    ('pipeline_delivery', BASE / 'offline_pipeline_delivery_test.py'),
    ('independent_baseline', BASE / 'offline_independent_baseline_test.py'),
    ('blocker_fail_closed', BASE / 'offline_blocker_fail_closed_test.py'),
    ('message_hub', BASE / 'offline_message_hub_test.py'),
    ('clock_clamp', BASE / 'offline_clock_clamp_test.py'),
    ('deployment_static', BASE / 'offline_deployment_test.py'),
    ('gcs_config', BASE / 'offline_gcs_config_test.py'),
    ('clock_sync', BASE / 'offline_clock_sync_test.py'),
    ('delivery_evidence', BASE / 'offline_delivery_evidence_test.py'),
    ('production_pipeline_closure', BASE / 'offline_production_pipeline_closure_test.py'),
    ('r1_execution_evidence', BASE / 'offline_r1_execution_evidence_test.py'),
    ('r1_executor_integration', BASE / 'offline_r1_executor_integration_test.py'),
    ('r1_executor_capability', BASE / 'offline_r1_executor_capability_test.py'),
    ('phase1a_capability', BASE / 'offline_phase1a_capability_test.py'),
    ('world_geometry', BASE / 'offline_world_geometry_test.py'),
    ('r1_survey_executor', BASE / 'offline_r1_survey_executor_test.py'),
    ('r1_v2_contract', BASE / 'offline_r1_v2_contract_test.py'),
    ('r1_phase1f_security', BASE / 'offline_r1_phase1f_security_test.py'),
    ('r1_phase1h_hardening', BASE / 'offline_r1_phase1h_hardening_test.py'),
    ('r1_forest_coverage', BASE / 'offline_r1_forest_coverage_test.py'),
    ('r1_waypoint_assignment', BASE / 'offline_r1_waypoint_assignment_test.py'),
    ('r1_integration_adapters', BASE / 'offline_r1_integration_adapters_test.py'),
    ('r1_mission_logger', BASE / 'offline_r1_mission_logger_test.py'),
    ('r1_mission_logger_integration', BASE / 'offline_r1_mission_logger_integration_test.py'),
    ('r1_phase1_integration', BASE / 'offline_r1_phase1_integration_test.py'),
    ('r1_direct_execution', BASE / 'offline_r1_direct_execution_test.py'),
    ('r1_phase4_integration', BASE / 'offline_r1_phase4_integration_test.py'),
    ('r1_phase5_blocker', BASE / 'offline_r1_phase5_blocker_test.py'),
    ('r1_meity_alignment', BASE / 'offline_r1_meity_alignment_test.py'),
    ('r1_official_env', BASE / 'offline_r1_official_env_test.py'),
    ('r1_sim_flight_control', BASE / 'offline_r1_sim_flight_control_test.py'),
    ('r1_sitl_gazebo_readiness', BASE / 'offline_r1_sitl_gazebo_readiness_test.py'),
    ('r1_local_sitl_profile', BASE / 'offline_r1_local_sitl_profile_test.py'),
    ('r1_first_flight_preflight', BASE / 'offline_r1_first_flight_preflight_test.py'),
    ('r1_local_sitl_activation', BASE / 'offline_r1_local_sitl_activation_test.py'),
    ('r1_same_process_entry', BASE / 'offline_r1_same_process_entry_test.py'),
    ('r1_participant_profile', BASE / 'offline_r1_participant_profile_test.py'),
    ('r1_participant_gazebo_launch', BASE / 'offline_r1_participant_gazebo_launch_test.py'),
    ('r1_bounded_gazebo_verification', BASE / 'offline_r1_bounded_gazebo_verification_test.py'),
    ('r1_participant_p0_integration', BASE / 'offline_r1_participant_p0_integration_test.py'),
    ('r1_participant_mission_integration', BASE / 'offline_r1_participant_mission_integration_test.py'),
    ('r1_observation_plan_bridge', BASE / 'offline_r1_observation_plan_bridge_test.py'),
    ('r1_ai_inference_adapter', BASE / 'offline_r1_ai_inference_adapter_test.py'),
    ('r1_enu_projection', BASE / 'offline_r1_enu_projection_test.py'),
    ('r1_gemini_integration', BASE / 'offline_r1_gemini_integration_test.py'),
    ('r1_pre_run_manifest', BASE / 'offline_r1_pre_run_manifest_test.py'),
    ('r1_credential_finalization', BASE / 'offline_r1_credential_and_finalization_test.py'),
    ('r1_participant_range_speed', BASE / 'offline_r1_participant_range_speed_test.py'),
    ('r1_enu_gcs_preflight', BASE / 'offline_r1_enu_gcs_preflight_test.py'),
    ('r1_gcs_four_uav_integration', BASE / 'offline_r1_gcs_four_uav_integration_test.py'),
    ('r1_enu_observation_producer', BASE / 'offline_r1_enu_observation_producer_test.py'),
    ('r1_virtual_sensor_integration', BASE / 'offline_r1_virtual_sensor_integration_test.py'),
    ('r1_gcs_trust_delivery_closure', BASE / 'offline_r1_gcs_trust_delivery_closure_test.py'),
    ('r1_gemini_inference_readiness', BASE / 'offline_r1_gemini_inference_readiness_test.py'),
    ('r1_dynamic_terrain_enu', BASE / 'offline_r1_dynamic_terrain_enu_test.py'),
    ('r1_terrain_provider', BASE / 'offline_r1_terrain_provider_test.py'),
    ('r1_attitude_telemetry', BASE / 'offline_r1_attitude_telemetry_test.py'),
    ('r1_weighted_evaluation', BASE / 'offline_r1_weighted_evaluation_test.py'),
    ('r1_mission_success_consolidation', BASE / 'offline_r1_mission_success_consolidation_test.py'),
    ('r1_command_safety_gate', BASE / 'offline_r1_command_safety_gate_test.py'),
    ('r1_ai_detection_integration', BASE / 'offline_r1_ai_detection_integration_test.py'),
    ('r1_phase4_hardening', BASE / 'offline_r1_phase4_hardening_test.py'),
    ('r1_simulation_authorization', BASE / 'offline_r1_simulation_authorization_test.py'),
    ('r1_live_camera_ai_adapter', BASE / 'offline_r1_live_camera_ai_adapter_test.py'),
    ('r1_terrain_enu_integration', BASE / 'offline_r1_terrain_enu_integration_test.py'),
    ('r1_mesh_relay_integration', BASE / 'offline_r1_mesh_relay_integration_test.py'),
    ('r1_battery_mission_manager', BASE / 'offline_r1_battery_mission_manager_test.py'),
    ('r1_swarm_mission_manager', BASE / 'offline_r1_swarm_mission_manager_test.py'),
    ('r1_executor_boundary', BASE / 'offline_r1_executor_boundary_test.py'),
    ('r1_task3_headless', BASE / 'offline_r1_task3_headless_integration_test.py'),
    ('r1_task4_reliability', BASE / 'offline_r1_task4_reliability_test.py'),
    ('r1_task5_coordination', BASE / 'offline_r1_task5_coordination_test.py'),
    ('r1_task6_lifecycle', BASE / 'offline_r1_task6_lifecycle_test.py'),
    ('r1_task7_mesh_gcs', BASE / 'offline_r1_task7_mesh_gcs_test.py'),
    ('r1_task8_lifecycle', BASE / 'offline_r1_task8_lifecycle_test.py'),
    ('transport_hardening', BASE / 'offline_transport_hardening_test.py'),
    ('regression_runner', BASE / 'offline_regression_runner_test.py'),
    ('offline_consolidated_acceptance',
     Path('/home/surya/pushpak_native/tests/offline_consolidated_acceptance_test.py')),
]
EXPECTED_CHECKS = {
    'mission_core': 10, 'mission_safety': 6, 'genuine_frame_integration': 1,
    'transfer_protocol': 13, 'gcs_transport': 3, 'gcs_protocol_security': 9,
    'localhost_relay_chain': 1, 'mesh_transport': 10, 'delivery_metrics': 11,
    'resilience': 6, 'control_panel': 1, 'pipeline_delivery': 1,
    'independent_baseline': 7, 'blocker_fail_closed': 7, 'message_hub': 1,
    'clock_clamp': 1, 'deployment_static': 5,
    'gcs_config': 11, 'clock_sync': 11, 'delivery_evidence': 15,
    'production_pipeline_closure': 21,
    'r1_execution_evidence': 11,
    'r1_executor_integration': 12,
    'r1_executor_capability': 16,
    'phase1a_capability': 10,
    'world_geometry': 15,
    'r1_survey_executor': 23,
    'r1_v2_contract': 15,
    'r1_phase1f_security': 23,
    'r1_phase1h_hardening': 12,
    'r1_forest_coverage': 13,
    'r1_waypoint_assignment': 12,
    'r1_integration_adapters': 14,
    'r1_mission_logger': 13,
    'r1_mission_logger_integration': 36,
    'r1_phase1_integration': 26,
    'r1_direct_execution': 26,
    'r1_phase4_integration': 19,
    'r1_phase5_blocker': 21,
    'r1_meity_alignment': 15,
    'r1_official_env': 23,
    'r1_sim_flight_control': 26,
    'r1_sitl_gazebo_readiness': 23,
    'r1_local_sitl_profile': 25,
    'r1_first_flight_preflight': 21,
    'r1_local_sitl_activation': 26,
    'r1_same_process_entry': 23,
    'r1_participant_profile': 29,
    'r1_participant_gazebo_launch': 15,
    'r1_bounded_gazebo_verification': 17,
    'r1_participant_p0_integration': 27,
    'r1_participant_mission_integration': 66,
    'r1_observation_plan_bridge': 5,
    'r1_ai_inference_adapter': 6,
    'r1_enu_projection': 7,
    'r1_gemini_integration': 22,
    'r1_pre_run_manifest': 5,
    'r1_credential_finalization': 5,
    'r1_participant_range_speed': 7,
    'r1_enu_gcs_preflight': 12,
    'r1_gcs_four_uav_integration': 9,
    'r1_enu_observation_producer': 10,
    'r1_virtual_sensor_integration': 12,
    'r1_gcs_trust_delivery_closure': 13,
    'r1_gemini_inference_readiness': 13,
    'r1_dynamic_terrain_enu': 9,
    'r1_terrain_provider': 11,
    'r1_attitude_telemetry': 6,
    'r1_weighted_evaluation': 11,
    'r1_mission_success_consolidation': 7,
    'r1_command_safety_gate': 11,
    'r1_ai_detection_integration': 11,
    'r1_phase4_hardening': 14,
    'r1_simulation_authorization': 8,
    'r1_live_camera_ai_adapter': 9,
    'r1_terrain_enu_integration': 10,
    'r1_mesh_relay_integration': 9,
    'r1_battery_mission_manager': 10,
    'r1_swarm_mission_manager': 11,
    'r1_executor_boundary': 20,
    'r1_task3_headless': 22,
    'r1_task4_reliability': 21,
    'r1_task5_coordination': 26,
    'r1_task6_lifecycle': 25,
    'r1_task7_mesh_gcs': 23,
    'r1_task8_lifecycle': 25,
    'transport_hardening': 16, 'regression_runner': 5,
}

CONSOLIDATED = 'offline_consolidated_acceptance'
EXPECTED_CHECKS[CONSOLIDATED] = sum(v for k, v in EXPECTED_CHECKS.items()
                                    if k != CONSOLIDATED)


def parse_suite_result(name, returncode, output, elapsed_s):
    matches = re.findall(r'TOTAL\s+(\d+)\s+PASS\s+(\d+)(?:\s+FAIL(?:\s+(\d+))?)?', output)
    if matches:
        total = int(matches[-1][0])
        passed = int(matches[-1][1])
        failed = int(matches[-1][2] or 0)
    else:
        total = EXPECTED_CHECKS.get(name, 1)
        passed = 0
        failed = total
    expected = EXPECTED_CHECKS.get(name)
    valid_count = (total > 0 and passed == total and failed == 0
                   and passed + failed == total
                   and (expected is None or total == expected))
    if not valid_count and failed == 0:
        failed = total - passed if passed <= total else total
        if failed == 0:
            failed = total
    return {'name': name, 'returncode': returncode,
            'total': total, 'passed': passed, 'failed': failed,
            'expected_total': expected, 'count_valid': valid_count,
            'elapsed_s': elapsed_s, 'output': output}


def main():
    results = []
    manifest = Path(tempfile.gettempdir()) / 'ss_consolidated_parent_results.json'
    for name, path in TESTS:
        started = time.monotonic()
        env = os.environ.copy()
        env.pop('SS_CONSOLIDATED_INPUT', None)
        if name == CONSOLIDATED:
            manifest.write_text(json.dumps({'tests': results}, indent=2, sort_keys=True))
            env['SS_CONSOLIDATED_INPUT'] = str(manifest)
        try:
            proc = subprocess.run([sys.executable, str(path)], capture_output=True,
                                  text=True, timeout=180, env=env)
            output = proc.stdout + proc.stderr
            result = parse_suite_result(name, proc.returncode, output,
                                        time.monotonic() - started)
            result['path'] = str(path)
            results.append(result)
        except subprocess.TimeoutExpired as exc:
            results.append({'name': name, 'path': str(path), 'returncode': None,
                            'total': EXPECTED_CHECKS.get(name, 1),
                            'passed': 0, 'failed': EXPECTED_CHECKS.get(name, 1),
                            'count_valid': False,
                            'elapsed_s': time.monotonic() - started,
                            'output': 'TIMEOUT', 'stdout': exc.stdout or '',
                            'stderr': exc.stderr or ''})
    summary = {'generated_utc': datetime.now(timezone.utc).isoformat(),
               'evidence_classification': 'OFFLINE_TEST_AND_LOCALHOST_INTEGRATION',
               'tests': results,
               'suite_count': len(results),
               'check_count': sum(r['total'] for r in results),
               'passed': sum(r['passed'] for r in results),
               'failed': sum(r['failed'] for r in results),
               'all_pass': all(r['returncode'] == 0 and r['failed'] == 0
                               and r.get('count_valid') is True for r in results),
               'simulation_started': False, 'mavlink_commands_sent': False}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(summary, indent=2, sort_keys=True))
    print(json.dumps({k: v for k, v in summary.items() if k != 'tests'}, indent=2))
    for result in results:
        print(result['name'], 'PASS' if result['returncode'] == 0 and result['failed'] == 0
              and result.get('count_valid') is True else 'FAIL',
              '%d/%d' % (result['passed'], result['total']))
    if not summary['all_pass']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
