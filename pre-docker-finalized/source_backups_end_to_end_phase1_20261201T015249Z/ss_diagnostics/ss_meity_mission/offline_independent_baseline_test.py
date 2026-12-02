#!/usr/bin/env python3
"""Independent baseline checks retained inside the reproducible SS package."""
import base64
import hashlib
import json
import multiprocessing as mp
import os
import socket
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import external_gcs_receiver as gcs
import mesh_transport as mesh
import control_panel as panel
import mission_core as mc

OUT = Path('/mnt/c/Users/umash/AppData/Local/Temp/opencode/ss_regression_complete')
OUT.mkdir(parents=True, exist_ok=True)
results = []


def check(name, fn):
    try:
        fn()
        results.append((name, 'PASS', ''))
    except Exception as exc:
        results.append((name, 'FAIL', repr(exc)))


def t_mesh_100m():
    mt = mesh.MeshTransport({'uav0': (0, 0), 'uav1': (90, 0), 'GCS': (180, 0)},
                            {'uav1': 'RELAY'}, ber=0)
    out = mt.send({'packet_id': 'p1', 'event_id': 'e1'}, 'uav0', 'GCS')
    assert out['status'] == 'MODEL_DELIVERED' and out['hops_m'] == [90.0, 90.0]


def t_mesh_too_far():
    mt = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (150, 0)})
    assert mt.send({'packet_id': 'p2'}, 'uav0')['status'] == 'NO_ROUTE'


def t_mesh_duplicate():
    mt = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (50, 0)})
    packet = {'packet_id': 'p3'}
    assert mt.send(packet, 'uav0')['status'] == 'MODEL_DELIVERED'
    assert mt.send(packet, 'uav0')['status'] == 'DUPLICATE'


def t_ber_drop():
    mt = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (50, 0)}, ber=1.0)
    assert mt.send({'packet_id': 'p4'}, 'uav0')['status'] == 'LINK_DROP'


def t_control_panel():
    journal = OUT / 'independent_panel.jsonl'
    journal.unlink(missing_ok=True)
    cp = panel.ControlPanel({'uav1': (0, 0), 'uav2': (80, 0), 'GCS': (160, 0)}, str(journal))
    cp.set_relay('uav2')
    cp.set_ber(0.2)
    cp.fail_uav('uav2')
    assert 'uav2' not in cp.simulation_inputs()['nodes']
    cp.recover_uav('uav2')
    assert 'uav2' in cp.simulation_inputs()['nodes'] and cp.snapshot()['ber'] == 0.2


def t_receiver_local_loopback():
    journal = OUT / 'independent_gcs.jsonl'
    journal.unlink(missing_ok=True)
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    proc = mp.Process(target=gcs.GcsReceiver('127.0.0.1', port, str(journal), 6,
                                             'LOCAL_LOOPBACK', transport='udp').serve)
    proc.start()
    time.sleep(0.4)
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender.bind(('127.0.0.1', 0))
    sender.settimeout(2.0)
    image = b'SYNTHETIC_IMAGE_FIXTURE_NOT_MISSION_EVIDENCE'
    payload = {'image_b64': base64.b64encode(image).decode(),
               'image_sha256': hashlib.sha256(image).hexdigest(),
               'event_id': 'evt-fixture', 'uav_id': 1, 'roi_id': 'roi_fixture',
               'sim_time_s': 10.0, 'wall_time': time.time()}
    packet = {'packet_id': 'pkt-fixture', 'payload': payload,
              'payload_sha256': gcs.packet_digest(payload)}
    try:
        sender.sendto(json.dumps(packet).encode(), ('127.0.0.1', port))
        ack = json.loads(sender.recvfrom(65535)[0].decode())
    finally:
        sender.close()
        proc.join(timeout=8)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2)
    assert ack['ack_id'] == 'pkt-fixture'
    assert ack['image_sha256'] == hashlib.sha256(image).hexdigest()
    lines = [json.loads(line) for line in journal.read_text().splitlines()]
    receipt = [r for r in lines if r['type'] == 'GCS_RECEIPT'][0]
    assert receipt['payload_valid'] and receipt['image_valid']
    assert receipt['label'] == 'LOCAL_LOOPBACK'


def t_battery_freshness():
    now = time.time()
    assert mc.fresh_value({1: (0.9, now), 2: (0.5, now - 60)}, 1, now=now) == 0.9
    assert mc.fresh_value({2: (0.5, now - 60)}, 2, now=now) is None
    assert mc.battery_state(0.05) == 'LANDING_REQUIRED'


for name, fn in [
    ('mesh_100m_hops', t_mesh_100m),
    ('mesh_no_route_over_100m', t_mesh_too_far),
    ('mesh_duplicate_suppression', t_mesh_duplicate),
    ('mesh_ber_drop', t_ber_drop),
    ('control_panel_failure_and_ber', t_control_panel),
    ('gcs_receiver_local_loopback', t_receiver_local_loopback),
    ('battery_freshness_and_states', t_battery_freshness),
]:
    check(name, fn)
for name, status, err in results:
    print(status, name, err)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
