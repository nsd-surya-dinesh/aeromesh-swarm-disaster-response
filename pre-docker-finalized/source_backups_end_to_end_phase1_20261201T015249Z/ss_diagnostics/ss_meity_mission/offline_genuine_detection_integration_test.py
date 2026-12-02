#!/usr/bin/env python3
"""Deterministic genuine-frame -> observation -> CBBA -> engine integration test.

Uses the preserved detect-8 raw camera frame and matched telemetry.  No ROS,
MAVLink, subprocess, sleep, simulation or network traffic is used.
"""
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline
from core.event_bus import EventBus, Event, EventType
from core.mission.engine import MissionExecutionEngine
from core.mission.models import TaskStatus

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z')
DET = BASE / 'genuine_detection'
GT_PATH = Path('/home/surya/pushpak_native/uavsim/uavsim_runs/ss_detect8_20261125T144513Z/ground_truth.json')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_phase_a_offline_20261126_production_pipeline_source_closure')
OUT.mkdir(parents=True, exist_ok=True)

raw = (DET / 'original_frame.raw').read_bytes()
capture = json.loads((DET / 'detection_capture.json').read_text())
telemetry = json.loads((BASE / 'telemetry_snapshot.json').read_text())
gt = pipeline.load_ground_truth(GT_PATH)
assert hashlib.sha256(raw).hexdigest() == '2705b4134bf6670ca8b890301111bb5c1b40b36dd5f88ff2f00be5d1e7653ec7'

gps_raw = capture['telemetry']['GPS_RAW_INT']
gps = {"lat": gps_raw['lat'], "lon": gps_raw['lon'],
       "lat_deg": gps_raw['lat'] / 1e7, "lon_deg": gps_raw['lon'] / 1e7,
       "alt": gps_raw['alt'], "fix_type": gps_raw['fix_type'],
       "satellites_visible": gps_raw['satellites_visible'],
       "telemetry_sim_time_s": gps_raw['time_usec'] / 1e6,
       "source": "MAVLINK_GPS_RAW_INT"}
session = 'SS_MEITY_PHASE_A_GENUINE_OFFLINE'
events = pipeline.process_camera_frame(
    raw, capture['encoding'], capture['topic'], 0, 1, capture['sim_time_s'],
    session, gt, OUT / 'frames', gps=gps, width=capture['width'],
    height=capture['height'], step=capture['step'],
    allow_ground_truth=True)
assert len(events) == 1, events
ev = events[0]
assert ev['aruco_id'] == 8 and ev['roi_id'] == 'roi_8'
assert ev['association_status'] == 'ASSOCIATED' and ev['validation_status'] == 'VALID'
assert ev['detection_confidence'] is None
assert ev['source_provenance']['corners'] == [[298.0, 235.0], [325.0, 218.0],
                                                [341.0, 245.0], [314.0, 261.0]]
raw_path = Path(ev['original_image']['path'])
assert hashlib.sha256(raw_path.read_bytes()).hexdigest() == ev['raw_observation_sha256']
preview_path = Path(ev['preview_image']['path'])
assert hashlib.sha256(preview_path.read_bytes()).hexdigest() == ev['preview_image']['sha256']
assert ev['preview_image']['sha256'] != ev['raw_observation_sha256']

bus = EventBus()
seen_events = []
bus.subscribe(EventType.SENSOR_OBSERVATION, lambda event: seen_events.append(event))
errors = bus.publish(Event(event_type=EventType.SENSOR_OBSERVATION,
                           timestamp=ev['simulation_time_s'], vehicle_id=1,
                           source=ev['created_by_component'], payload=ev,
                           event_id=ev['event_id']))
assert not errors and len(seen_events) == 1
assert seen_events[0].event_id == ev['event_id']


class RecordingEngine(MissionExecutionEngine):
    def __init__(self, event_bus=None):
        super().__init__(event_bus=event_bus)
        self.calls = []

    def add_task(self, mission_id, task):
        self.calls.append(('add_task', task.task_id))
        return super().add_task(mission_id, task)

    def assign_task(self, mission_id, task_id, vehicle_id):
        result = super().assign_task(mission_id, task_id, vehicle_id)
        self.calls.append(('assign_task', task_id, vehicle_id, result))
        return result

    def start_task(self, mission_id, task_id):
        result = super().start_task(mission_id, task_id)
        self.calls.append(('start_task', task_id, result))
        return result


now = capture['capture_wall_time']
positions = {}
battery = {}
for uid_text, uav in telemetry['uavs'].items():
    uid = int(uid_text)
    pos = capture['telemetry']['LOCAL_POSITION_NED'] if uid == 1 else uav['messages']['LOCAL_POSITION_NED']
    positions[uid] = ((pos['x'], pos['y'], pos['z']), now)
    battery[uid] = (uav['messages']['SYS_STATUS']['battery_remaining'] / 100.0, now)
ms, relay = pipeline.build_mission_state(gt, positions, battery, now=now)
engine = RecordingEngine(event_bus=bus)
mission = engine.create_mission('phase_a_genuine', vehicle_ids=[1, 2, 3, 4])
assert engine.validate_mission(mission.mission_id) and engine.start_mission(mission.mission_id)
processed = set()
assignment = pipeline.cbba_assign(ms, [ev], gt, engine, mission.mission_id,
                                  battery, sim_now=capture['sim_time_s'], now=now,
                                  seen_event_ids=processed, allow_ground_truth=True)
assert assignment['winners'] == {8: 1}, assignment
assert len(assignment['consumed']) == 1, assignment
item = assignment['consumed'][0]
assert item['task_id'] == 'roi_8' and item['accepted']
assert item['observation_event_ids'] == [ev['event_id']]
assert engine.start_task(mission.mission_id, item['task_id'])
task = engine.get_mission(mission.mission_id).tasks[0]
assert task.status == TaskStatus.RUNNING
assert task.payload['observations'][0]['event_id'] == ev['event_id']
assert ('assign_task', 'roi_8', 1, True) in engine.calls
assert ('start_task', 'roi_8', True) in engine.calls

second = pipeline.cbba_assign(ms, [ev], gt, engine, mission.mission_id,
                              battery, sim_now=capture['sim_time_s'], now=now,
                              seen_event_ids=processed, allow_ground_truth=True)
assert second['consumed'] == []
assert any(r['reason'] == 'duplicate_event_id' for r in second['rejected_events'])

bad = dict(ev)
bad['event_id'] = 'rejected-validation'
bad['validation_status'] = 'REJECTED'
rejected = pipeline.cbba_assign(ms, [bad], gt, engine, mission.mission_id,
                                battery, sim_now=capture['sim_time_s'], now=now,
                                seen_event_ids=set(), allow_ground_truth=True)
assert rejected['consumed'] == []
assert any(r['reason'] == 'validation_rejected' for r in rejected['rejected_events'])

result = {
    'classification': 'GENUINE_FRAME_OFFLINE_INTEGRATION_PASS_NOT_LIVE_RUNTIME',
    'observation_id': ev['event_id'],
    'raw_sha256': ev['raw_observation_sha256'],
    'preview_sha256': ev['preview_image']['sha256'],
    'gps': ev['gps'],
    'simulation_time_s': ev['simulation_time_s'],
    'winner': assignment['winners'],
    'task_id': item['task_id'],
    'engine_calls': engine.calls,
    'task_status': task.status.value,
    'duplicate_rejected': True,
    'validation_rejected': True,
    'runtime_mission_execution_verified': False,
}
(OUT / 'result.json').write_text(json.dumps(result, indent=2, sort_keys=True))
print(json.dumps(result, indent=2, sort_keys=True))
print('TOTAL 1 PASS 1 FAIL 0')
