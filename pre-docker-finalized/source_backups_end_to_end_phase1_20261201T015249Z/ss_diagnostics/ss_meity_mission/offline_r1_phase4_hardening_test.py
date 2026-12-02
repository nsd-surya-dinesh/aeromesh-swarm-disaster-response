#!/usr/bin/env python3
"""FOCUSED TEST ONLY — phase 4 hardening adversarial checks."""
from __future__ import annotations

import ast
import inspect
import os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import r1_participant_mission_runtime as runtime
import r1_local_sitl_live_entry as live_entry
import r1_participant_p0_integration as p0
import r1_mesh_relay_mission_integration as mri
os.environ[mri.OPTIN_ENV] = '1'
import pipeline

TMP = Path(tempfile.mkdtemp(prefix='ss_phase4_hardening_'))
NOW = time.time()


def expect_error(fn, needle):
    try:
        fn()
    except Exception as exc:
        return needle.lower() in str(exc).lower(), str(exc)[:160]
    return False, 'no exception raised'


def t_legacy_runtime_no_flag_bypass():
    import ast
    import inspect

    src = inspect.getsource(runtime.run_mission)
    tree = ast.parse(src)

    def dotted(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return '.'.join(reversed(parts))

    flag_targets = {
        'command_bridge.SIM_COMMAND_ENABLED',
        'pipeline.MISSION_COMMANDS_ENABLED',
        'sim_command_bridge.SIM_COMMAND_ENABLED',
    }
    flag_writes = []
    run_live_calls = []
    p0_calls = []
    manager_calls = []
    fail_closed = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        else:
            targets = []
        for target in targets:
            if dotted(target) in flag_targets:
                flag_writes.append(dotted(target))
        if isinstance(node, ast.Call):
            name = dotted(node.func)
            if name.endswith('run_live'):
                run_live_calls.append(name)
            if name.endswith('activate_p0') or name.endswith('deactivate_p0'):
                p0_calls.append(name)
            if name == 'run_via_swarm_manager':
                manager_calls.append(name)
        if isinstance(node, ast.Raise) and node.exc is not None:
            text = ast.get_source_segment(src, node.exc) or ''
            if ('MissionRuntimeError' in text
                    and 'unsupported legacy execution' in text):
                fail_closed = True

    ok = (not flag_writes and not run_live_calls and not p0_calls
          and manager_calls and fail_closed
          and runtime.SWARM_COMPATIBILITY_NO_DIRECT_FLAG_BYPASS is True)
    return ok, {'flag_writes': flag_writes, 'run_live_calls': run_live_calls,
                'p0_calls': p0_calls, 'manager_calls': len(manager_calls),
                'fail_closed': fail_closed}


def t_production_roi_not_ground_truth():
    import r1_participant_mission_runtime as mission_runtime
    truth = mission_runtime.DetectionDerivedTruth(1).as_dict()
    obs = Path('x')
    # Production default must reject GT identity even when GT is supplied.
    ok, msg = expect_error(
        lambda: pipeline.cbba_assign(None, [], truth, None, 'SESSION',
                                    allow_ground_truth=False),
        'DETECTION_UNAVAILABLE')
    # Explicit compatibility remains available for offline tests only.
    events = pipeline.process_camera_frame(
        b'\x00' * 300, 'rgb8', '/ardupilot_iris_gimbal_2/gimbal_cam/image_raw',
        2, 1, 1.0, 'SESSION', truth, TMP / 'frames', uav_id=3,
        allow_ground_truth=True)
    return ok and isinstance(events, list), {'detail': msg}


def t_missing_genuine_detection_blocks():
    class Safety:
        def validate(self): return {'status': 'PASS'}
    old = os.environ.get('SS_AI_DETECTION_INTEGRATION_ENABLED')
    os.environ['SS_AI_DETECTION_INTEGRATION_ENABLED'] = '1'
    try:
        ok, msg = expect_error(
            lambda: pipeline._run_live(1, TMP, safety_config=Safety()),
            'DETECTION_UNAVAILABLE')
    finally:
        if old is None:
            os.environ.pop('SS_AI_DETECTION_INTEGRATION_ENABLED', None)
        else:
            os.environ['SS_AI_DETECTION_INTEGRATION_ENABLED'] = old
    return ok, {'detail': msg}


def t_production_relay_topology_verified_adapter():
    src = Path(pipeline.__file__).read_text(encoding='utf-8')
    return ('relay_integration.build_verified_pipeline_nodes' in src
            and 'nodes = build_network_nodes(fresh_positions' not in src), {}


def t_relay_failure_reassignment_safe():
    ctx = mri.MeshRelayContext(
        manifest={'runtime_manifest': True, 'vehicles': [
            {'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1} for i in range(4)],
            'gcs_pose_enu': [-615.0, 0.0]},
        positions={1: (-606.0, -15.0), 2: (-606.0, -9.0),
                   3: (-606.0, -3.0), 4: (-606.0, 3.0)},
        battery={1: 0.9, 2: 0.8, 3: 0.7, 4: 0.6},
        availability={1: True, 2: True, 3: True, 4: True},
        link_stats={}, return_home={}, now_wall=NOW)
    first = ctx.select_relay()
    second = ctx.mark_failure(first)
    return first is not None and second is not None and second != first, {
        'first': first, 'second': second}


def t_all_command_intents_guarded():
    src = Path(pipeline.__file__).read_text(encoding='utf-8')
    direct = src.count('sim_command.SimulationCommandBridge(')
    return direct == 1 and 'GuardedCommandBridge' in src, {
        'direct_bridge_constructions': direct}


def t_mission_success_authoritative():
    src = Path(pipeline.__file__).read_text(encoding='utf-8')
    lc = Path(runtime.__file__).parent.joinpath(
        'r1_complete_mission_lifecycle.py').read_text(encoding='utf-8')
    return ('weighted_evaluation.from_summary' in src
            and 'weighted_evaluation.evaluate' in src
            and 'weighted.evaluate(evidence)' in lc), {}



def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return '.'.join(reversed(parts))


def _flag_write_names(fn):
    tree = ast.parse(inspect.getsource(fn))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        else:
            targets = []
        for target in targets:
            name = _dotted(target)
            if name.split('.')[-1] in ('SIM_COMMAND_ENABLED', 'MISSION_COMMANDS_ENABLED'):
                names.append(name)
    return names


def t_relay_adapter_import_resolves():
    assert hasattr(pipeline, 'relay_integration')
    fn = getattr(pipeline.relay_integration, 'build_verified_pipeline_nodes', None)
    assert callable(fn)
    src = Path(pipeline.__file__).read_text(encoding='utf-8')
    assert 'relay_integration.build_verified_pipeline_nodes(' in src
    assert 'nodes = build_network_nodes(fresh_positions' not in src
    return True, {'import_resolves': True, 'callable': True}


def t_relay_adapter_direct_result_and_violations():
    manifest = {
        'runtime_manifest': True,
        'vehicles': [{'name': 'ardupilot_iris_gimbal_%d' % i, 'sysid': i + 1}
                     for i in range(4)],
        'gcs_pose_enu': [-615.0, 0.0],
    }
    positions = {1: (-606.0, -15.0), 2: (-606.0, -9.0),
                 3: (-606.0, -3.0), 4: (-606.0, 3.0)}
    nodes, topology = pipeline.relay_integration.build_verified_pipeline_nodes(
        manifest, positions, (-615.0, 0.0))
    assert sorted(nodes) == ['GCS', 'uav1', 'uav2', 'uav3', 'uav4']
    assert topology['violations'] == []
    bad = dict(positions)
    bad[1] = (-1000.0, -1000.0)
    ok, msg = expect_error(
        lambda: pipeline.relay_integration.build_verified_pipeline_nodes(
            manifest, bad, (-615.0, 0.0)), 'relay hop limit violated')
    return (ok and not topology['violations']), {'nodes': sorted(nodes),
            'violations': topology['violations'], 'bad_hop_rejected': ok, 'detail': msg}


def t_summary_gt_none_safe():
    src = inspect.getsource(pipeline._run_live)
    assert '"ground_truth": (gt["path"] if gt is not None else None)' in src
    assert ('"identity_source": ("OFFLINE_GROUND_TRUTH_COMPATIBILITY" if gt is not None'
            in src)
    assert 'GENUINE_AI_DETECTION' in src
    assert 'summary = {"session_id": session, "ground_truth": gt["path"]' not in src
    return True, {'gt_none_safe': True, 'identity_source_present': True}


def _detected_marker(truth, context=None, allow_gt=False):
    import numpy as np
    saved = pipeline.detect
    pipeline.detect = lambda data, enc, w, h: (
        [(7, [[0, 0], [1, 0], [1, 1], [0, 1]])],
        np.zeros((10, 10, 3), dtype='uint8'))
    try:
        return pipeline.process_camera_frame(
            b'\x00' * 300, 'rgb8', '/fixture/camera', 2, 1, 1.0, 'SESSION', truth,
            TMP / 'frames', gps={'lat_deg': 0.0, 'lon_deg': 0.0},
            width=10, height=10, uav_id=3, detection_context=context,
            allow_ground_truth=allow_gt)
    finally:
        pipeline.detect = saved


def t_genuine_detection_identity_source():
    class Ctx:
        aruco_to_roi = {7: 'roi_7'}
        activation = {'roi_7': 0.0}

        def identity_for(self, marker, sim):
            return 'roi_7', 0.0

    events = _detected_marker({}, context=Ctx())
    assert events and events[0]['roi_identity_source'] == 'GENUINE_AI_DETECTION'
    return True, {'events': len(events), 'source': events[0]['roi_identity_source']}


def t_offline_compatibility_ground_truth():
    truth = runtime.DetectionDerivedTruth(10).as_dict()
    ok, msg = expect_error(lambda: _detected_marker(truth), 'DETECTION_UNAVAILABLE')
    events = _detected_marker(truth, allow_gt=True)
    assert ok and events
    assert events[0]['roi_identity_source'] == 'OFFLINE_GROUND_TRUTH_COMPATIBILITY'
    return ok, {'production_rejected': ok,
                'source': events[0]['roi_identity_source'], 'detail': msg}


def t_task4_live_entry_no_flag_bypass():
    src = inspect.getsource(live_entry.run_same_process_live)
    tree = ast.parse(src)
    writes = []
    run_live_calls = []
    manager_calls = []
    fail_closed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name.endswith('run_live'):
                run_live_calls.append(name)
            if name == 'run_via_swarm_manager':
                manager_calls.append(name)
        if isinstance(node, ast.Raise) and node.exc is not None:
            text = ast.get_source_segment(src, node.exc) or ''
            if ('LiveEntryError' in text and 'unsupported legacy execution' in text):
                fail_closed = True
    assert not _flag_write_names(live_entry.run_same_process_live)
    assert not run_live_calls, run_live_calls
    assert manager_calls, 'no manager delegation'
    assert fail_closed, 'no fail-closed unsupported legacy raise'
    return True, {'flag_writes': [], 'run_live_calls': [],
                  'manager_calls': len(manager_calls), 'fail_closed': True}


def t_task5_p0_no_flag_writes():
    src = inspect.getsource(p0.activate_p0)
    tree = ast.parse(src)
    guarded = False
    fail_closed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _dotted(node.func).endswith('sim_command_bridges'):
            guarded = True
        if isinstance(node, ast.Raise) and node.exc is not None:
            text = ast.get_source_segment(src, node.exc) or ''
            if ('P0IntegrationError' in text and 'command flags must remain disabled' in text):
                fail_closed = True
    assert not _flag_write_names(p0.activate_p0)
    assert guarded, 'guarded bridge construction missing'
    assert fail_closed, 'no fail-closed command-flag gate'
    return True, {'flag_writes': [], 'guarded_bridges': guarded, 'fail_closed': True}


TESTS = [
    ('legacy_runtime_no_flag_bypass', t_legacy_runtime_no_flag_bypass),
    ('production_roi_not_ground_truth', t_production_roi_not_ground_truth),
    ('missing_genuine_detection_blocks', t_missing_genuine_detection_blocks),
    ('production_relay_topology_verified_adapter', t_production_relay_topology_verified_adapter),
    ('relay_failure_reassignment_safe', t_relay_failure_reassignment_safe),
    ('all_command_intents_guarded', t_all_command_intents_guarded),
    ('mission_success_authoritative', t_mission_success_authoritative),
    ('relay_adapter_import_resolves', t_relay_adapter_import_resolves),
    ('relay_adapter_direct_result_and_violations', t_relay_adapter_direct_result_and_violations),
    ('summary_gt_none_safe', t_summary_gt_none_safe),
    ('genuine_detection_identity_source', t_genuine_detection_identity_source),
    ('offline_compatibility_ground_truth', t_offline_compatibility_ground_truth),
    ('task4_live_entry_no_flag_bypass', t_task4_live_entry_no_flag_bypass),
    ('task5_p0_no_flag_writes', t_task5_p0_no_flag_writes),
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
    sys.exit(0 if all(ok for _, ok in results) else 1)
