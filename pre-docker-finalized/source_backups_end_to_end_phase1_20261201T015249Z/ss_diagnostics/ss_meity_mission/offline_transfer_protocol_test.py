#!/usr/bin/env python3
"""Offline tests for SS chunked image transfer. No network/runtime claims."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_protocol as tp

results = []


def check(name, fn):
    try:
        fn()
        results.append((name, "PASS", ""))
    except Exception as exc:
        results.append((name, "FAIL", repr(exc)))


def fixture(size=921600):
    return bytes((i * 37 + 11) % 256 for i in range(size))


def t_roundtrip_and_datagram_limit():
    image = fixture()
    frames = tp.encode_transfer("pkt-roundtrip", image, {"observation_id": "obs-1"})
    assert len(frames) == 2400
    assert len({f["chunk_id"] for f in frames}) == 2400
    assert all(f["transfer_id"] == "pkt-roundtrip" for f in frames)
    assert all(len(json.dumps(f).encode()) <= 1400 for f in frames)
    r = tp.TransferReassembler()
    out = None
    for f in frames:
        out = r.add(f)
    assert out["status"] == "COMPLETE" and out["image"] == image
    assert out["image_sha256"] == tp.sha256_bytes(image)


def t_duplicate_chunk():
    frames = tp.encode_transfer("pkt-dup-chunk", fixture(100000), {})
    r = tp.TransferReassembler()
    assert r.add(frames[0])["status"] == "PENDING"
    assert r.add(frames[0])["status"] == "DUPLICATE_CHUNK"


def t_corrupt_chunk():
    frames = tp.encode_transfer("pkt-corrupt", fixture(100000), {})
    frames[0]["chunk_sha256"] = "0" * 64
    r = tp.TransferReassembler()
    assert r.add(frames[0])["status"] == "CORRUPT_CHUNK"


def t_missing_chunks():
    frames = tp.encode_transfer("pkt-missing", fixture(100000), {})
    r = tp.TransferReassembler()
    r.add(frames[0])
    missing = r.missing("pkt-missing")
    assert missing[:3] == [1, 2, 3] and len(missing) > 3


def t_conflicting_metadata():
    frames = tp.encode_transfer("pkt-conflict", fixture(100000), {"observation_id": "a"})
    r = tp.TransferReassembler()
    r.add(frames[0])
    frames[1]["metadata"] = {"observation_id": "b"}
    frames[1]["payload_sha256"] = tp.payload_digest(frames[1]["metadata"])
    assert r.add(frames[1])["status"] == "CONFLICT"


def t_timeout():
    frames = tp.encode_transfer("pkt-timeout", fixture(100000), {})
    r = tp.TransferReassembler(timeout_s=5)
    r.add(frames[0], now=100.0)
    r.add(frames[1], now=106.0)
    assert any(e["status"] == "TIMEOUT" for e in r.errors)


def t_oversize_rejected():
    try:
        tp.encode_transfer("pkt-big", b"x" * (tp.MAX_IMAGE_BYTES + 1), {})
    except ValueError:
        return
    raise AssertionError("oversize image accepted")


def t_duplicate_complete_packet():
    image = fixture(1000)
    frames = tp.encode_transfer("pkt-done", image, {})
    r = tp.TransferReassembler()
    for frame in frames:
        assert r.add(frame)["status"] in ("PENDING", "COMPLETE")
    assert r.add(frames[0])["status"] == "DUPLICATE"
    corrupt = dict(frames[0])
    corrupt["image_chunk_b64"] = __import__("base64").b64encode(b"corrupt").decode()
    assert r.add(corrupt)["status"] == "CORRUPT_CHUNK"


def t_clock_domain_and_nan_rejected():
    frame = tp.encode_transfer("pkt-clock", b"x", {})[0]
    r = tp.TransferReassembler(clock_source="MONOTONIC")
    assert r.add(frame)["status"] == "CLOCK_DOMAIN_MISMATCH"
    try:
        tp.TransferReassembler().add(frame, now=float("nan"))
    except ValueError:
        return {"status": "PASS"}
    raise AssertionError("NaN clock accepted")


def t_reordered_chunks_within_ttl():
    image = fixture(1000)
    frames = tp.encode_transfer("pkt-reordered", image, {}, chunk_bytes=256,
                                created_time=100.0, expires_time=110.0)
    r = tp.TransferReassembler()
    for idx in (2, 0, 3, 1):
        r.add(frames[idx], now=105.0)
    assert r.completed["pkt-reordered"]["image"] == image
    return {"status": "PASS"}


def t_expired_packet_rejected():
    frame = tp.encode_transfer("pkt-expired", b"x", {}, created_time=100.0,
                               expires_time=101.0)[0]
    r = tp.TransferReassembler()
    assert r.add(frame, now=101.0)["status"] == "EXPIRED"
    return {"status": "PASS"}


def t_completed_id_conflict():
    first = tp.encode_transfer("pkt-conflict", b"a", {})[0]
    second = tp.encode_transfer("pkt-conflict", b"b", {})[0]
    r = tp.TransferReassembler()
    assert r.add(first)["status"] == "COMPLETE"
    assert r.add(second)["status"] == "CONFLICT"
    return {"status": "PASS"}


def t_observation_identity_mismatch():
    frame = tp.encode_transfer("pkt-obs", b"x",
                               {"observation_id": "obs-1", "event_id": "obs-2"})[0]
    r = tp.TransferReassembler()
    assert r.add(frame)["status"] == "CONFLICT"
    return {"status": "PASS"}


for name, fn in [
    ("roundtrip_and_udp_datagram_limit", t_roundtrip_and_datagram_limit),
    ("duplicate_chunk", t_duplicate_chunk),
    ("corrupt_chunk", t_corrupt_chunk),
    ("missing_chunks", t_missing_chunks),
    ("conflicting_metadata", t_conflicting_metadata),
    ("timeout", t_timeout),
    ("oversize_rejected", t_oversize_rejected),
    ("duplicate_complete_packet", t_duplicate_complete_packet),
    ("clock_domain_and_nan_rejected", t_clock_domain_and_nan_rejected),
    ("reordered_chunks_within_ttl", t_reordered_chunks_within_ttl),
    ("expired_packet_rejected", t_expired_packet_rejected),
    ("completed_id_conflict", t_completed_id_conflict),
    ("observation_identity_mismatch", t_observation_identity_mismatch),
]:
    check(name, fn)

for name, status, err in results:
    print(status, name, err)
print("TOTAL {} PASS {} FAIL".format(len(results),
      sum(1 for _, s, _ in results if s == "PASS"),
      sum(1 for _, s, _ in results if s == "FAIL")))
if any(status != "PASS" for _, status, _ in results):
    raise SystemExit(1)
