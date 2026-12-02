#!/usr/bin/env python3
"""Bounded chunked transfer codec for original image packets.

This module is transport-independent.  It does not send network traffic and does
not provide mission/runtime evidence by itself.
"""
from __future__ import annotations

import base64
import copy
import collections
import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any

SCHEMA = "SS_IMAGE_TRANSFER_CHUNK_V1"
STRICT_SCHEMA = "SS_IMAGE_TRANSFER_CHUNK_V2"
# Conservative default for the measured WSL loopback path (~1400-byte UDP
# payload ceiling after JSON/Base64 overhead).  External endpoints may configure
# larger chunks when their MTU supports it.
DEFAULT_CHUNK_BYTES = 384
MAX_CHUNK_BYTES = 32768
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_CHUNKS = 4096
MAX_METADATA_BYTES = 64 * 1024
MAX_ACTIVE_TRANSFERS = 128


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        char in "0123456789abcdefABCDEF" for char in value)


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def payload_digest(payload: dict) -> str:
    return sha256_bytes(canonical_json(payload))


def observation_provenance_digest(metadata: dict, image_sha256: str,
                                  packet_id: str, transfer_id: str) -> str:
    payload = {
        "observation_id": metadata.get("observation_id"),
        "event_id": metadata.get("event_id"),
        "source_node": metadata.get("source_node"),
        "origin_source_node": metadata.get("origin_source_node", metadata.get("source_node")),
        "raw_observation_sha256": metadata.get("raw_observation_sha256"),
        "detection_completed_wall_time": metadata.get("detection_completed_wall_time",
                                                       metadata.get("wall_time")),
        "detection_monotonic": metadata.get("detection_monotonic"),
        "image_sha256": image_sha256,
        "packet_id": packet_id,
        "transfer_id": transfer_id,
    }
    return sha256_bytes(canonical_json(payload))


def transfer_fingerprint(metadata: dict, image_sha256: str, payload_sha256: str,
                         packet_id: str, transfer_id: str, chunk_count: int,
                         created_time: float, expires_time: float,
                         clock_source: str, provenance_sha256: str) -> str:
    return sha256_bytes(canonical_json({
        "schema": STRICT_SCHEMA,
        "packet_id": packet_id, "transfer_id": transfer_id,
        "observation_id": metadata.get("observation_id"),
        "event_id": metadata.get("event_id"),
        "source_node": metadata.get("source_node"),
        "origin_source_node": metadata.get("origin_source_node", metadata.get("source_node")),
        "observation_provenance_sha256": provenance_sha256,
        "image_sha256": image_sha256, "payload_sha256": payload_sha256,
        "chunk_count": chunk_count, "created_time": created_time,
        "expires_time": expires_time, "clock_source": clock_source,
    }))


def chunk_manifest_digest(chunk_hashes: list[str]) -> str:
    return sha256_bytes(canonical_json([
        {"chunk_index": index, "chunk_sha256": digest}
        for index, digest in enumerate(chunk_hashes)
    ]))


def encode_transfer(packet_id: str, image: bytes, metadata: dict | None = None,
                    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
                    created_time: float | None = None,
                    expires_time: float | None = None,
                    clock_source: str = "WALL_TIME",
                    ttl_s: float = 30.0,
                    require_observation_id: bool = False,
                    strict: bool = False) -> list[dict]:
    if not isinstance(packet_id, str) or not packet_id:
        raise ValueError("packet_id must be a non-empty string")
    if not isinstance(image, bytes):
        raise TypeError("image must be bytes")
    if len(image) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds MAX_IMAGE_BYTES")
    if (not isinstance(chunk_bytes, int) or isinstance(chunk_bytes, bool)
            or chunk_bytes <= 0 or chunk_bytes > MAX_CHUNK_BYTES):
        raise ValueError("chunk_bytes must be in (0, 32768]")
    if not math.isfinite(float(ttl_s)) or float(ttl_s) <= 0:
        raise ValueError("ttl_s must be finite and positive")
    metadata = copy.deepcopy(metadata or {})
    metadata_bytes = canonical_json(metadata)
    if len(metadata_bytes) > MAX_METADATA_BYTES:
        raise ValueError("metadata exceeds MAX_METADATA_BYTES")
    if require_observation_id and not metadata.get("observation_id"):
        raise ValueError("observation_id is required for image transfer")
    if strict:
        for key in ("observation_id", "event_id", "source_node"):
            if not isinstance(metadata.get(key), str) or not metadata[key]:
                raise ValueError("strict transfer requires %s" % key)
        if metadata["observation_id"] != metadata["event_id"]:
            raise ValueError("strict transfer observation_id/event_id mismatch")
        for key in ("detection_completed_wall_time", "detection_monotonic"):
            try:
                value = float(metadata[key])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("strict transfer requires %s" % key) from exc
            if not math.isfinite(value):
                raise ValueError("strict transfer requires finite %s" % key)
        claimed_raw = metadata.get("raw_observation_sha256")
        if claimed_raw and claimed_raw != sha256_bytes(image):
            raise ValueError("raw observation hash does not match image bytes")
    created = time.time() if created_time is None else float(created_time)
    expires = created + float(ttl_s) if expires_time is None else float(expires_time)
    if not math.isfinite(created) or not math.isfinite(expires) or expires <= created:
        raise ValueError("created/expires timestamps must be finite and ordered")
    if not isinstance(clock_source, str) or not clock_source:
        raise ValueError("clock_source must be a non-empty string")
    chunks = [image[i:i + chunk_bytes] for i in range(0, len(image), chunk_bytes)] or [b""]
    if len(chunks) > MAX_CHUNKS:
        raise ValueError("chunk count exceeds MAX_CHUNKS")
    image_sha = sha256_bytes(image)
    chunk_hashes = [sha256_bytes(chunk) for chunk in chunks]
    payload_sha = payload_digest(metadata)
    provenance_sha = observation_provenance_digest(
        metadata, image_sha, packet_id, packet_id) if strict else None
    fingerprint = transfer_fingerprint(
        metadata, image_sha, payload_sha, packet_id, packet_id, len(chunks),
        created, expires, clock_source, provenance_sha) if strict else None
    manifest_sha = chunk_manifest_digest(chunk_hashes) if strict else None
    frames = []
    for i, chunk in enumerate(chunks):
        frame = {
            "schema": STRICT_SCHEMA if strict else SCHEMA,
            "packet_id": packet_id,
            "transfer_id": packet_id,
            "chunk_id": "%s:chunk:%d" % (packet_id, i),
            "observation_id": metadata.get("observation_id"),
            "created_time": created,
            "expires_time": expires,
            "clock_source": clock_source,
            "chunk_index": i,
            "chunk_count": len(chunks),
            "image_sha256": image_sha,
            "payload_sha256": payload_sha,
            "chunk_sha256": chunk_hashes[i],
            "metadata": metadata,
            "image_chunk_b64": base64.b64encode(chunk).decode("ascii"),
        }
        if strict:
            frame.update({
                "event_id": metadata["event_id"],
                "origin_source_node": metadata.get("origin_source_node", metadata["source_node"]),
                "observation_provenance_sha256": provenance_sha,
                "transfer_fingerprint": fingerprint,
                "chunk_manifest_sha256": manifest_sha,
            })
        frames.append(frame)
    return frames


@dataclass
class _Transfer:
    packet_id: str
    observation_id: str | None
    chunk_count: int
    image_sha256: str
    payload_sha256: str
    metadata: dict
    created_time: float
    expires_time: float
    clock_source: str
    attempt_nonce: str | None = None
    event_id: str | None = None
    observation_provenance_sha256: str | None = None
    transfer_fingerprint: str | None = None
    chunk_manifest_sha256: str | None = None
    origin_source_node: str | None = None
    chunks: dict[int, bytes] = field(default_factory=dict)
    chunk_hashes: dict[int, str] = field(default_factory=dict)
    received_bytes: int = 0
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


class TransferReassembler:
    """Stateful bounded reassembler for one receiver or relay process."""

    def __init__(self, timeout_s: float = 30.0, max_active: int = MAX_ACTIVE_TRANSFERS,
                 clock_source: str = "WALL_TIME", strict: bool = False):
        if (not math.isfinite(float(timeout_s)) or timeout_s <= 0
                or not isinstance(max_active, int) or isinstance(max_active, bool)
                or max_active <= 0):
            raise ValueError("timeout_s and max_active must be positive")
        if not isinstance(clock_source, str) or not clock_source:
            raise ValueError("clock_source must be a non-empty string")
        self.timeout_s = float(timeout_s)
        self.max_active = int(max_active)
        self.clock_source = clock_source
        self.strict = bool(strict)
        self.transfers: dict[str, _Transfer] = {}
        self.completed: dict[str, dict] = {}
        self.seen_nonces: dict[str, set[str]] = {}
        self.latest_nonce: dict[str, str] = {}
        self.errors = collections.deque(maxlen=1024)

    def _expire(self, now: float):
        expired = [pid for pid, t in self.transfers.items()
                   if now - t.updated > self.timeout_s]
        for pid in expired:
            self.transfers.pop(pid, None)
            self.errors.append({"packet_id": pid, "status": "TIMEOUT",
                                "time": now})

    def add(self, frame: dict, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        if not math.isfinite(now):
            raise ValueError("now must be finite")
        self._expire(now)
        if not isinstance(frame, dict) or frame.get("schema") not in (SCHEMA, STRICT_SCHEMA):
            return {"status": "INVALID_FRAME"}
        strict_frame = frame.get("schema") == STRICT_SCHEMA
        if self.strict and not strict_frame:
            return {"status": "STRICT_SCHEMA_REQUIRED", "packet_id": frame.get("packet_id")}
        if frame.get("clock_source", "UNKNOWN") != self.clock_source:
            return {"status": "CLOCK_DOMAIN_MISMATCH",
                    "expected": self.clock_source,
                    "actual": frame.get("clock_source")}
        packet_id = frame.get("packet_id")
        if not isinstance(packet_id, str) or not packet_id:
            return {"status": "INVALID_FRAME"}
        try:
            created_time = float(frame["created_time"])
            expires_time = float(frame["expires_time"])
        except (KeyError, TypeError, ValueError):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if (not math.isfinite(created_time) or not math.isfinite(expires_time)
                or expires_time <= created_time):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if now >= expires_time:
            return {"status": "EXPIRED", "packet_id": packet_id,
                    "expires_time": expires_time}
        try:
            idx = frame["chunk_index"]
            count = frame["chunk_count"]
            if not isinstance(idx, int) or isinstance(idx, bool):
                raise ValueError
            if not isinstance(count, int) or isinstance(count, bool):
                raise ValueError
            chunk = base64.b64decode(frame["image_chunk_b64"], validate=True)
        except Exception:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if len(chunk) > MAX_CHUNK_BYTES:
            return {"status": "OVERSIZE", "packet_id": packet_id,
                    "reason": "CHUNK_EXCEEDS_MAX"}
        if idx < 0 or count <= 0 or count > MAX_CHUNKS or idx >= count:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if frame.get("transfer_id") != packet_id:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if frame.get("chunk_id") != "%s:chunk:%d" % (packet_id, idx):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if sha256_bytes(chunk) != frame.get("chunk_sha256"):
            return {"status": "CORRUPT_CHUNK", "packet_id": packet_id,
                    "chunk_index": idx}
        metadata = frame.get("metadata")
        if not isinstance(metadata, dict) or len(canonical_json(metadata)) > MAX_METADATA_BYTES:
            return {"status": "INVALID_METADATA", "packet_id": packet_id}
        metadata = copy.deepcopy(metadata)
        if payload_digest(metadata) != frame.get("payload_sha256"):
            return {"status": "CORRUPT_PAYLOAD", "packet_id": packet_id}
        observation_id = frame.get("observation_id")
        if strict_frame:
            event_id = frame.get("event_id")
            if (not isinstance(observation_id, str) or not observation_id
                    or event_id != observation_id
                    or metadata.get("observation_id") != observation_id
                    or metadata.get("event_id") != event_id):
                return {"status": "CONFLICT", "packet_id": packet_id,
                        "reason": "observation_identity_mismatch"}
            for key in ("image_sha256", "payload_sha256", "chunk_sha256",
                        "observation_provenance_sha256", "transfer_fingerprint",
                        "chunk_manifest_sha256"):
                if not is_sha256(frame.get(key)):
                    return {"status": "INVALID_FRAME", "packet_id": packet_id,
                            "reason": "invalid_hash:%s" % key}
            expected_provenance = observation_provenance_digest(
                metadata, frame["image_sha256"], packet_id, packet_id)
            if frame.get("observation_provenance_sha256") != expected_provenance:
                return {"status": "CONFLICT", "packet_id": packet_id,
                        "reason": "observation_provenance_mismatch"}
            expected_fingerprint = transfer_fingerprint(
                metadata, frame["image_sha256"], frame["payload_sha256"],
                packet_id, packet_id, count, created_time, expires_time,
                frame["clock_source"], expected_provenance)
            if frame.get("transfer_fingerprint") != expected_fingerprint:
                return {"status": "CONFLICT", "packet_id": packet_id,
                        "reason": "transfer_fingerprint_mismatch"}
        elif (observation_id is not None
              and (metadata.get("observation_id") != observation_id
                   or ("event_id" in metadata
                       and metadata.get("event_id") != observation_id))):
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "observation_identity_mismatch"}
        nonce = frame.get("attempt_nonce")
        if strict_frame:
            if not isinstance(nonce, str) or not nonce or len(nonce) > 256:
                return {"status": "INVALID_FRAME", "packet_id": packet_id,
                        "reason": "attempt_nonce_required"}
        elif nonce is not None and (not isinstance(nonce, str) or not nonce):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}

        # Completed duplicates are validated only after decoding the chunk and
        # checking its immutable fingerprint. A corrupt replay must never re-ACK.
        if packet_id in self.completed:
            completed = self.completed[packet_id]
            if (count != completed["chunk_count"]
                    or frame.get("image_sha256") != completed["image_sha256"]
                    or frame.get("payload_sha256") != completed["payload_sha256"]
                    or metadata != completed["metadata"]
                    or created_time != completed["created_time"]
                    or expires_time != completed["expires_time"]
                    or frame.get("clock_source", "UNKNOWN") != completed["clock_source"]
                    or frame.get("observation_id") != completed["observation_id"]
                    or completed.get("chunk_hashes", {}).get(idx) != frame.get("chunk_sha256")
                    or (strict_frame and (
                        frame.get("event_id") != completed.get("event_id")
                        or frame.get("observation_provenance_sha256") != completed.get("observation_provenance_sha256")
                        or frame.get("transfer_fingerprint") != completed.get("transfer_fingerprint")
                        or frame.get("chunk_manifest_sha256") != completed.get("chunk_manifest_sha256")))):
                return {"status": "CONFLICT", "packet_id": packet_id,
                        "reason": "completed_transfer_identity_mismatch"}
            if strict_frame:
                seen = self.seen_nonces.setdefault(packet_id, {completed["attempt_nonce"]})
                latest = self.latest_nonce.get(packet_id, completed["attempt_nonce"])
                if nonce == latest:
                    return {"status": "DUPLICATE", "packet_id": packet_id,
                            "result": completed, "replay": True}
                if nonce in seen:
                    return {"status": "STALE_ATTEMPT", "packet_id": packet_id}
                seen.add(nonce)
                self.latest_nonce[packet_id] = nonce
                fresh = dict(completed)
                fresh["fresh_attempt_nonce"] = nonce
                return {"status": "DUPLICATE", "packet_id": packet_id,
                        "result": fresh, "fresh_attempt": True}
            return {"status": "DUPLICATE", "packet_id": packet_id,
                    "result": completed}

        transfer = self.transfers.get(packet_id)
        if transfer is None:
            if len(self.transfers) >= self.max_active:
                return {"status": "CAPACITY", "packet_id": packet_id}
            transfer = _Transfer(packet_id=packet_id,
                                 observation_id=frame.get("observation_id"),
                                 chunk_count=count,
                                 image_sha256=str(frame.get("image_sha256", "")),
                                 payload_sha256=str(frame.get("payload_sha256", "")),
                                 metadata=metadata,
                                 created_time=created_time,
                                 expires_time=expires_time,
                                 clock_source=str(frame.get("clock_source", "UNKNOWN")),
                                 attempt_nonce=nonce,
                                 event_id=frame.get("event_id"),
                                 observation_provenance_sha256=frame.get("observation_provenance_sha256"),
                                 transfer_fingerprint=frame.get("transfer_fingerprint"),
                                 chunk_manifest_sha256=frame.get("chunk_manifest_sha256"),
                                 origin_source_node=frame.get("origin_source_node"))
            self.transfers[packet_id] = transfer
        if (transfer.chunk_count != count
                or transfer.image_sha256 != frame.get("image_sha256")
                or transfer.payload_sha256 != frame.get("payload_sha256")
                or transfer.metadata != metadata
                or transfer.created_time != created_time
                or transfer.expires_time != expires_time
                or transfer.clock_source != frame.get("clock_source", "UNKNOWN")
                or transfer.observation_id != frame.get("observation_id")
                or (strict_frame and (
                    transfer.event_id != frame.get("event_id")
                    or transfer.observation_provenance_sha256 != frame.get("observation_provenance_sha256")
                    or transfer.transfer_fingerprint != frame.get("transfer_fingerprint")
                    or transfer.chunk_manifest_sha256 != frame.get("chunk_manifest_sha256")
                    or transfer.origin_source_node != frame.get("origin_source_node")))):
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "chunk_index": idx}
        if strict_frame and transfer.attempt_nonce != nonce:
            return {"status": "STALE_ATTEMPT", "packet_id": packet_id,
                    "reason": "nonce_changed_within_transfer"}
        if nonce is not None and not strict_frame:
            transfer.attempt_nonce = nonce
        if idx not in transfer.chunks and transfer.received_bytes + len(chunk) > MAX_IMAGE_BYTES:
            self.transfers.pop(packet_id, None)
            return {"status": "OVERSIZE", "packet_id": packet_id,
                    "reason": "CUMULATIVE_IMAGE_EXCEEDS_MAX"}
        if idx in transfer.chunks:
            if transfer.chunk_hashes[idx] == frame.get("chunk_sha256"):
                return {"status": "DUPLICATE_CHUNK", "packet_id": packet_id,
                        "chunk_index": idx, "received": len(transfer.chunks),
                        "expected": count}
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "chunk_index": idx}
        transfer.chunks[idx] = chunk
        transfer.chunk_hashes[idx] = frame.get("chunk_sha256")
        transfer.received_bytes += len(chunk)
        transfer.updated = now
        received = len(transfer.chunks)
        if received < count:
            return {"status": "PENDING", "packet_id": packet_id,
                    "chunk_index": idx, "received": received, "expected": count}

        image = b"".join(transfer.chunks[i] for i in range(count))
        if len(image) > MAX_IMAGE_BYTES:
            self.transfers.pop(packet_id, None)
            return {"status": "OVERSIZE", "packet_id": packet_id}
        image_sha = sha256_bytes(image)
        if image_sha != transfer.image_sha256:
            self.transfers.pop(packet_id, None)
            return {"status": "CORRUPT_IMAGE", "packet_id": packet_id,
                    "expected_sha256": transfer.image_sha256,
                    "actual_sha256": image_sha}
        computed_payload_sha = payload_digest(transfer.metadata)
        if computed_payload_sha != transfer.payload_sha256:
            self.transfers.pop(packet_id, None)
            return {"status": "CORRUPT_PAYLOAD", "packet_id": packet_id,
                    "expected_sha256": transfer.payload_sha256,
                    "actual_sha256": computed_payload_sha}
        if strict_frame:
            computed_manifest = chunk_manifest_digest(
                [transfer.chunk_hashes[index] for index in range(count)])
            if computed_manifest != transfer.chunk_manifest_sha256:
                self.transfers.pop(packet_id, None)
                return {"status": "CONFLICT", "packet_id": packet_id,
                        "reason": "chunk_manifest_mismatch"}
        result = {"status": "COMPLETE", "packet_id": packet_id,
                  "observation_id": transfer.observation_id,
                  "event_id": transfer.event_id,
                  "observation_provenance_sha256": transfer.observation_provenance_sha256,
                  "transfer_fingerprint": transfer.transfer_fingerprint,
                  "chunk_manifest_sha256": transfer.chunk_manifest_sha256,
                  "origin_source_node": transfer.origin_source_node,
                  "image": image, "image_sha256": image_sha,
                  "payload_sha256": transfer.payload_sha256,
                  "metadata": transfer.metadata, "chunk_count": count,
                  "chunk_hashes": dict(transfer.chunk_hashes),
                  "created_time": transfer.created_time,
                  "expires_time": transfer.expires_time,
                  "clock_source": transfer.clock_source,
                  "attempt_nonce": transfer.attempt_nonce,
                  "completed_time": now}
        self.transfers.pop(packet_id, None)
        self.completed[packet_id] = result
        if strict_frame:
            self.seen_nonces[packet_id] = {transfer.attempt_nonce}
            self.latest_nonce[packet_id] = transfer.attempt_nonce
        return result

    def restore_completed(self, result: dict, nonces: list[str] | None = None) -> None:
        """Hydrate completed content and retired attempts from durable evidence."""
        packet_id = result.get("packet_id")
        if not packet_id or not isinstance(result.get("chunk_hashes"), dict):
            raise ValueError("completed transfer evidence is incomplete")
        self.completed[packet_id] = dict(result)
        if result.get("attempt_nonce"):
            retired = {result["attempt_nonce"]}
            retired.update(nonce for nonce in (nonces or []) if isinstance(nonce, str) and nonce)
            self.seen_nonces[packet_id] = retired
            self.latest_nonce[packet_id] = result["attempt_nonce"]

    def missing(self, packet_id: str) -> list[int]:
        transfer = self.transfers.get(packet_id)
        if transfer is None:
            return []
        return [i for i in range(transfer.chunk_count) if i not in transfer.chunks]


class StrictTransferTracker:
    """Streaming V2 integrity/order tracker used by relays without reassembly."""

    def __init__(self, max_active: int = MAX_ACTIVE_TRANSFERS):
        if not isinstance(max_active, int) or isinstance(max_active, bool) or max_active <= 0:
            raise ValueError("max_active must be positive")
        self.max_active = max_active
        self.active: dict[str, dict] = {}
        self.completed: dict[str, dict] = {}

    def add(self, frame: dict, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        if not isinstance(frame, dict) or frame.get("schema") != STRICT_SCHEMA:
            return {"status": "INVALID_FRAME"}
        packet_id = frame.get("packet_id")
        if not isinstance(packet_id, str) or not packet_id or frame.get("transfer_id") != packet_id:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        try:
            idx = frame["chunk_index"]
            count = frame["chunk_count"]
            created = float(frame["created_time"])
            expires = float(frame["expires_time"])
            chunk = base64.b64decode(frame["image_chunk_b64"], validate=True)
        except Exception:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if (not isinstance(idx, int) or isinstance(idx, bool)
                or not isinstance(count, int) or isinstance(count, bool)
                or idx < 0 or count <= 0 or count > MAX_CHUNKS or idx >= count):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if not math.isfinite(created) or not math.isfinite(expires) or expires <= created or now >= expires:
            return {"status": "EXPIRED" if now >= expires else "INVALID_FRAME",
                    "packet_id": packet_id}
        if frame.get("chunk_id") != "%s:chunk:%d" % (packet_id, idx):
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        if len(chunk) > MAX_CHUNK_BYTES or sha256_bytes(chunk) != frame.get("chunk_sha256"):
            return {"status": "CORRUPT_CHUNK", "packet_id": packet_id}
        metadata = frame.get("metadata")
        if not isinstance(metadata, dict) or len(canonical_json(metadata)) > MAX_METADATA_BYTES:
            return {"status": "INVALID_METADATA", "packet_id": packet_id}
        if payload_digest(metadata) != frame.get("payload_sha256"):
            return {"status": "CORRUPT_PAYLOAD", "packet_id": packet_id}
        observation_id = frame.get("observation_id")
        nonce = frame.get("attempt_nonce")
        if (not isinstance(observation_id, str) or not observation_id
                or frame.get("event_id") != observation_id
                or metadata.get("observation_id") != observation_id
                or metadata.get("event_id") != observation_id
                or not isinstance(nonce, str) or not nonce or len(nonce) > 256):
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "identity_or_nonce_mismatch"}
        for key in ("image_sha256", "payload_sha256", "chunk_sha256",
                    "observation_provenance_sha256", "transfer_fingerprint",
                    "chunk_manifest_sha256"):
            if not is_sha256(frame.get(key)):
                return {"status": "INVALID_FRAME", "packet_id": packet_id}
        provenance = observation_provenance_digest(metadata, frame["image_sha256"],
                                                    packet_id, packet_id)
        fingerprint = transfer_fingerprint(metadata, frame["image_sha256"],
                                           frame["payload_sha256"], packet_id, packet_id,
                                           count, created, expires, frame["clock_source"],
                                           provenance)
        if (frame.get("observation_provenance_sha256") != provenance
                or frame.get("transfer_fingerprint") != fingerprint):
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "provenance_or_fingerprint_mismatch"}
        header = {key: frame.get(key) for key in (
            "packet_id", "transfer_id", "observation_id", "event_id", "attempt_nonce",
            "chunk_count", "image_sha256", "payload_sha256", "created_time",
            "expires_time", "clock_source", "origin_source_node",
            "observation_provenance_sha256", "transfer_fingerprint",
            "chunk_manifest_sha256")}
        state = self.active.get(packet_id)
        if state is None:
            if packet_id in self.completed:
                return {"status": "REPLAYED_TRANSFER", "packet_id": packet_id}
            if len(self.active) >= self.max_active:
                return {"status": "CAPACITY", "packet_id": packet_id}
            state = {"header": header, "hashes": {}, "bytes": 0, "next_index": 0}
            self.active[packet_id] = state
        if state["header"] != header:
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "immutable_header_mismatch"}
        if idx < state["next_index"]:
            if state["hashes"].get(idx) == frame["chunk_sha256"]:
                return {"status": "DUPLICATE_CHUNK", "packet_id": packet_id,
                        "chunk_index": idx}
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "duplicate_chunk_hash_mismatch"}
        if idx > state["next_index"]:
            return {"status": "REORDERED", "packet_id": packet_id,
                    "chunk_index": idx, "expected": state["next_index"]}
        state["hashes"][idx] = frame["chunk_sha256"]
        state["bytes"] += len(chunk)
        state["next_index"] += 1
        if state["bytes"] > MAX_IMAGE_BYTES:
            self.active.pop(packet_id, None)
            return {"status": "OVERSIZE", "packet_id": packet_id}
        return {"status": "ACCEPTED", "packet_id": packet_id, "chunk_index": idx,
                "chunk_count": count, "chunk": chunk, "state": state}

    def end(self, frame: dict) -> dict:
        packet_id = frame.get("packet_id") if isinstance(frame, dict) else None
        state = self.active.get(packet_id)
        if state is None:
            return {"status": "INVALID_FRAME", "packet_id": packet_id}
        header = state["header"]
        if (frame.get("schema") != "SS_IMAGE_TRANSFER_END_V2"
                or frame.get("transfer_id") != packet_id
                or frame.get("observation_id") != header["observation_id"]
                or frame.get("event_id") != header["event_id"]
                or frame.get("attempt_nonce") != header["attempt_nonce"]
                or frame.get("chunk_count") != header["chunk_count"]
                or state["next_index"] != header["chunk_count"]):
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "end_identity_or_count_mismatch"}
        manifest = chunk_manifest_digest([state["hashes"][i]
                                          for i in range(header["chunk_count"])])
        if frame.get("chunk_manifest_sha256") != manifest:
            return {"status": "CONFLICT", "packet_id": packet_id,
                    "reason": "chunk_manifest_mismatch"}
        completed = dict(state)
        completed["chunk_manifest_sha256"] = manifest
        self.active.pop(packet_id, None)
        self.completed[packet_id] = completed
        return {"status": "COMPLETE", "packet_id": packet_id, "state": completed}
