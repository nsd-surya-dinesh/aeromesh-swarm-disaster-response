#!/usr/bin/env python3
"""Offline mesh-model integration tests. No runtime radio delivery is claimed."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mesh_transport as mesh
from transfer_protocol import TransferReassembler, encode_transfer

BASE = Path('/home/surya/pushpak_native/final_evidence/ss_detect8_20261125T144456Z/genuine_detection')
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_mesh_transport_offline_20261126_r2_blocker_closure')
OUT.mkdir(parents=True, exist_ok=True)
raw = (BASE / 'original_frame.raw').read_bytes()
obs = json.loads((BASE / 'genuine_observation_roi_8.json').read_text())


def test_genuine_chunks_two_hops():
    frames = encode_transfer('pkt-mesh-genuine', raw,
                             {'observation_id': obs['event_id'], 'roi_id': obs['roi_id']},
                             chunk_bytes=32768)
    model = mesh.MeshTransport({'uav0': (0, 0), 'uav1': (90, 0), 'GCS': (180, 0)},
                               {'uav1': 'RELAY'}, ber=0, max_hop_m=100)
    reassembler = TransferReassembler()
    for frame in frames:
        result = model.send(frame, 'uav0', 'GCS')
        assert result['status'] == 'MODEL_DELIVERED', result
        assert result['classification'] == 'SIMULATOR_MODEL'
        assert result['runtime_forwarding_verified'] is False
        assert result['hops_m'] == [90.0, 90.0]
        assert [(e['sender'], e['receiver']) for e in result['hop_events']] == [
            ('uav0', 'uav1'), ('uav1', 'GCS')]
        assert all(e['hop_distance_m'] <= 100 for e in result['hop_events'])
        assert all(e['measurement_class'] == 'SIMULATOR_MODEL' for e in result['hop_events'])
        reassembler.add(result['packet'])
    complete = reassembler.completed['pkt-mesh-genuine']
    assert complete['image'] == raw
    return {'status': 'PASS', 'chunks': len(frames), 'hops_per_chunk': 2,
            'max_hop_m': 90.0, 'image_sha256': complete['image_sha256'],
            'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_duplicate_and_conflicting_chunk():
    frames = encode_transfer('pkt-dup', b'x' * 1000, {}, chunk_bytes=256)
    model = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (50, 0)})
    assert model.send(frames[0], 'uav0')['status'] == 'MODEL_DELIVERED'
    assert model.send(frames[0], 'uav0')['status'] == 'DUPLICATE'
    assert model.send(frames[1], 'uav0')['status'] == 'MODEL_DELIVERED'
    other = encode_transfer('pkt-dup', b'y' * 1000, {}, chunk_bytes=256)[0]
    assert model.send(other, 'uav0')['status'] == 'CONFLICT'
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_relay_failure_same_transfer():
    nodes = {'uav0': (0, 0), 'relay1': (90, 0), 'GCS': (90, 90)}
    model = mesh.MeshTransport(nodes, {'relay1': 'RELAY'}, ber=1.0, seed=3)
    packet = {'packet_id': 'pkt-failover', 'transfer_id': 'pkt-failover',
              'chunk_id': 'pkt-failover:chunk:0', 'observation_id': 'obs',
              'payload': {'observation_id': 'obs'}}
    first = model.send(packet, 'uav0')
    assert first['status'] == 'LINK_DROP' and first['path'] == ['uav0', 'relay1', 'GCS'], first
    model.fail_node('relay1')
    model.update_topology({**nodes, 'scout2': (0, 90)},
                          {'relay1': 'FAILED', 'scout2': 'SURVEYOR'}, ber=0.0)
    model.set_role('scout2', 'RELAY')
    second = model.send(packet, 'uav0', attempt=2)
    assert second['status'] == 'MODEL_DELIVERED', second
    assert second['path'] == ['uav0', 'scout2', 'GCS']
    assert second['packet']['packet_id'] == packet['packet_id']
    assert second['packet']['chunk_id'] == packet['chunk_id']
    assert second['packet']['observation_id'] == 'obs'
    model.recover_node('relay1')
    assert model.roles['relay1'] == 'RELAY'
    return {'status': 'PASS', 'initial_path': first['path'],
            'alternate_path': second['path'], 'same_transfer': True,
            'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_ber_retry_fixed_vector():
    model = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (50, 0)}, ber=0.5, seed=7)
    key = None
    for i in range(1000):
        candidate = 'pkt-retry-%d' % i
        link = '%s|uav0|GCS' % candidate
        if model._ber_decision(link, 1)[1] and not model._ber_decision(link, 2)[1]:
            key = candidate
            break
    assert key is not None
    result = model.send_with_retry({'packet_id': key}, 'uav0', max_retries=2)
    assert result['status'] == 'MODEL_DELIVERED' and result['attempts'] == 2, result
    return {'status': 'PASS', 'attempts': result['attempts'],
            'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_hop_limit_clamped():
    model = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (150, 0)}, max_hop_m=1000)
    assert model.max_hop_m == 100.0
    assert model.send({'packet_id': 'pkt-too-far'}, 'uav0')['status'] == 'NO_ROUTE'
    return {'status': 'PASS', 'max_hop_m': model.max_hop_m,
            'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_packet_expiry():
    frame = encode_transfer('pkt-expiry', b'x', {}, created_time=100.0,
                            expires_time=101.0)[0]
    before = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (10, 0)}, clock=lambda: 100.5)
    assert before.send(frame, 'uav0')['status'] == 'MODEL_DELIVERED'
    after = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (10, 0)}, clock=lambda: 101.0)
    assert after.send(frame, 'uav0')['status'] == 'EXPIRED'
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_distinct_modeled_hop_times():
    values = iter([0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5])
    model = mesh.MeshTransport({'uav0': (0, 0), 'uav1': (90, 0), 'GCS': (180, 0)},
                               clock=lambda: next(values),
                               clock_source='FIXTURE_SIM_MODEL_CLOCK')
    result = model.send({'packet_id': 'pkt-times'}, 'uav0')
    events = result['hop_events']
    assert len(events) == 2
    assert events[0]['sent_at'] == 1.0 and events[0]['received_at'] == 1.1
    assert events[0]['forwarded_at'] == 1.2 and events[1]['sent_at'] == 1.3
    assert events[1]['received_at'] == 1.4 and events[1]['forwarded_at'] == 1.5
    assert len({e['hop_event_id'] for e in events}) == 2
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_per_link_disturbance_and_stats():
    model = mesh.MeshTransport({'uav0': (0, 0), 'uav1': (90, 0), 'GCS': (180, 0)}, ber=0.0)
    model.set_link_disturbance('uav0', 'uav1', 1.0, 'FIXTURE')
    frame = encode_transfer('pkt-link', b'x', {})[0]
    first = model.send(frame, 'uav0')
    assert first['status'] == 'LINK_DROP'
    stats = model.snapshot()['link_stats']
    assert stats['uav0->uav1']['attempts'] == 1
    assert 'uav1->GCS' not in stats
    model.set_link_disturbance('uav0', 'uav1', 0.0, 'FIXTURE_RECOVERY')
    second = model.send(frame, 'uav0', attempt=2)
    assert second['status'] == 'MODEL_DELIVERED'
    assert model.snapshot()['link_stats']['uav0->uav1']['successes'] == 1
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_stale_route_token():
    nodes = {'uav0': (0, 0), 'relay1': (90, 0), 'relay2': (0, 90), 'GCS': (90, 90)}
    model = mesh.MeshTransport(nodes)
    token = model.make_route_token('uav0', 'GCS')
    model.fail_node('relay1')
    result = model.send({'packet_id': 'pkt-stale-route'}, 'uav0', route_token=token)
    assert result['status'] == 'STALE_ROUTE', result
    current = model.make_route_token('uav0', 'GCS')
    assert model.send({'packet_id': 'pkt-current-route'}, 'uav0',
                      route_token=current)['status'] == 'MODEL_DELIVERED'
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


def test_clock_regression_and_domain():
    values = iter([1.0, 2.0, 1.5])
    model = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (10, 0)}, clock=lambda: next(values))
    result = model.send({'packet_id': 'pkt-clock-regression'}, 'uav0')
    assert result['status'] == 'CLOCK_REGRESSION'
    assert model.trace == [] and model.seen == {}
    wrong = mesh.MeshTransport({'uav0': (0, 0), 'GCS': (10, 0)},
                               clock_source='MONOTONIC')
    frame = encode_transfer('pkt-domain', b'x', {})[0]
    assert wrong.send(frame, 'uav0')['status'] == 'CLOCK_DOMAIN_MISMATCH'
    return {'status': 'PASS', 'classification': 'SIMULATOR_MODEL_OFFLINE'}


results = [test_genuine_chunks_two_hops(), test_duplicate_and_conflicting_chunk(),
           test_relay_failure_same_transfer(), test_ber_retry_fixed_vector(),
           test_hop_limit_clamped(), test_packet_expiry(),
           test_distinct_modeled_hop_times(), test_per_link_disturbance_and_stats(),
           test_stale_route_token(), test_clock_regression_and_domain()]
(OUT / 'result.json').write_text(json.dumps({'tests': results,
    'runtime_forwarding_verified': False}, indent=2, sort_keys=True))
print(json.dumps({'tests': results, 'runtime_forwarding_verified': False}, indent=2))
print('TOTAL 10 PASS 10 FAIL 0')
