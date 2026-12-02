#!/usr/bin/env python3
"""SS-owned localhost TCP relay node for genuine process-to-process fixtures.

This is LOCALHOST_INTEGRATION evidence only. It is not UAV runtime or radio
forwarding. Positions are supplied explicitly for <=100 m hop checks.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import signal
import socket
import struct
import time
from pathlib import Path

from delivery_evidence import TamperEvidentJournal
from transfer_protocol import (MAX_CHUNK_BYTES, MAX_CHUNKS, MAX_IMAGE_BYTES,
                               SCHEMA, STRICT_SCHEMA, StrictTransferTracker,
                               payload_digest, sha256_bytes)

END_SCHEMA = "SS_IMAGE_TRANSFER_END_V1"
STRICT_END_SCHEMA = "SS_IMAGE_TRANSFER_END_V2"
LOCALHOST_INTEGRATION = "LOCALHOST_INTEGRATION"


def _fsync_directory(path):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _recv_exact(sock, size, deadline):
    data = b""
    while len(data) < size:
        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0:
            raise TimeoutError("relay frame deadline exceeded")
        sock.settimeout(min(getattr(sock, "gettimeout", lambda: None)() or remaining_s,
                           remaining_s))
        part = sock.recv(size - len(data))
        if not part:
            return None
        data += part
    return data


def _read_framed(sock, deadline, max_bytes=32 * 1024 * 1024):
    header = _recv_exact(sock, 4, deadline)
    if header is None:
        return None
    size = struct.unpack(">I", header)[0]
    if size <= 0 or size > max_bytes:
        raise ValueError("invalid relay frame size")
    body = _recv_exact(sock, size, deadline)
    if body is None:
        return None
    return body


def _send_framed(sock, body):
    sock.sendall(struct.pack(">I", len(body)) + body)


def _identity(packet):
    pid = packet.get("packet_id")
    transfer_id = packet.get("transfer_id")
    source_node = packet.get("source_node") or packet.get("metadata", {}).get("source_node")
    observation_id = packet.get("observation_id") or packet.get("metadata", {}).get("observation_id")
    if not pid or transfer_id != pid or not source_node or not observation_id:
        raise ValueError("missing relay identity")
    return pid, transfer_id, source_node, observation_id


def _validate_chunk(packet, now):
    if packet.get("schema") != SCHEMA:
        raise ValueError("not a chunk frame")
    pid, transfer_id, source_node, observation_id = _identity(packet)
    idx = packet["chunk_index"]
    count = packet["chunk_count"]
    if (not isinstance(idx, int) or isinstance(idx, bool)
            or not isinstance(count, int) or isinstance(count, bool)
            or idx < 0 or count <= 0 or count > MAX_CHUNKS or idx >= count):
        raise ValueError("invalid chunk index/count")
    if packet.get("chunk_id") != "%s:chunk:%d" % (pid, idx):
        raise ValueError("chunk ID mismatch")
    chunk = base64.b64decode(packet["image_chunk_b64"], validate=True)
    if len(chunk) > MAX_CHUNK_BYTES:
        raise ValueError("chunk exceeds maximum size")
    if sha256_bytes(chunk) != packet.get("chunk_sha256"):
        raise ValueError("chunk hash mismatch")
    metadata = packet.get("metadata")
    if not isinstance(metadata, dict) or payload_digest(metadata) != packet.get("payload_sha256"):
        raise ValueError("payload hash mismatch")
    if metadata.get("observation_id") != observation_id:
        raise ValueError("observation mismatch")
    created = float(packet["created_time"])
    expires = float(packet["expires_time"])
    if (not math.isfinite(created) or not math.isfinite(expires)
            or expires <= created):
        raise ValueError("invalid transfer timestamps")
    if not isinstance(packet.get("clock_source"), str) or not packet.get("clock_source"):
        raise ValueError("clock source missing")
    nonce = packet.get("attempt_nonce")
    if nonce is not None and (not isinstance(nonce, str) or not nonce):
        raise ValueError("invalid attempt nonce")
    if now >= expires:
        raise ValueError("packet expired")
    return {"packet_id": pid, "transfer_id": transfer_id,
            "chunk_id": packet.get("chunk_id"), "observation_id": observation_id,
            "source_node": source_node}


class RelayNode:
    def __init__(self, node_id: str, host: str, port: int,
                 next_host: str, next_port: int, next_node: str,
                 positions: dict, journal: str, timeout_s: float = 30.0,
                 label: str = LOCALHOST_INTEGRATION, ready_event=None,
                 idle_timeout_s: float = 10.0,
                 connection_max_lifetime_s: float = 30.0,
                 ack_timeout_s: float = 10.0,
                 ack_max_age_s: float = 5.0,
                 expected_receiver_id: str | None = None,
                 expected_destination_id: str | None = None):
        self.node_id = node_id
        self.host = host
        self.port = int(port)
        self.next_host = next_host
        self.next_port = int(next_port)
        self.next_node = next_node
        self.positions = {k: (float(v[0]), float(v[1])) for k, v in positions.items()}
        if any(not all(math.isfinite(c) for c in p) for p in self.positions.values()):
            raise ValueError("relay positions must be finite")
        if node_id not in self.positions or next_node not in self.positions:
            raise ValueError("relay and next-node positions are required")
        if self._distance(node_id, next_node) > 100.0:
            raise ValueError("configured outgoing hop exceeds 100 m")
        if not all(math.isfinite(float(v)) and float(v) > 0 for v in
                   (timeout_s, idle_timeout_s, connection_max_lifetime_s,
                    ack_timeout_s, ack_max_age_s)):
            raise ValueError("relay timeouts must be finite and positive")
        self.journal = journal
        self.timeout_s = float(timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)
        self.connection_max_lifetime_s = float(connection_max_lifetime_s)
        self.ack_timeout_s = float(ack_timeout_s)
        self.ack_max_age_s = float(ack_max_age_s)
        self.expected_receiver_id = expected_receiver_id
        self.expected_destination_id = expected_destination_id
        self.label = label
        self.ready_event = ready_event
        self.sock = None
        self._active_connections = set()
        self._stop = False
        self.had_errors = False
        self.evidence_journal = TamperEvidentJournal(self.journal)

    def _distance(self, a, b):
        if a not in self.positions or b not in self.positions:
            raise ValueError("missing relay position")
        return math.hypot(self.positions[a][0] - self.positions[b][0],
                          self.positions[a][1] - self.positions[b][1])

    def _write(self, record):
        record.setdefault("label", self.label)
        record.setdefault("relay_node", self.node_id)
        record["wall_time"] = time.time()
        Path(self.journal).parent.mkdir(parents=True, exist_ok=True)
        if self.evidence_journal.integrity == "LEGACY_UNCHAINED":
            with open(self.journal, "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
        else:
            self.evidence_journal.append(record)
        _fsync_directory(Path(self.journal).parent)

    def _handle_signal(self, signum, frame):
        self._stop = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        for conn in list(self._active_connections):
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        self._active_connections.clear()

    @staticmethod
    def _listener_socket(host, port):
        infos = socket.getaddrinfo(host, int(port), socket.AF_UNSPEC,
                                   socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
        if not infos:
            raise OSError("relay address did not resolve")
        family, kind, proto, _, address = infos[0]
        sock = socket.socket(family, kind, proto)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
        return sock

    def serve(self):
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        self.sock = self._listener_socket(self.host, self.port)
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self._write({"type": "RELAY_READY", "pid": os.getpid(),
                     "journal_integrity": self.evidence_journal.integrity,
                     "idle_timeout_s": self.idle_timeout_s,
                     "connection_max_lifetime_s": self.connection_max_lifetime_s,
                     "next_node": self.next_node,
                     "next_endpoint": "%s:%d" % (self.next_host, self.next_port)})
        if self.ready_event is not None:
            self.ready_event.set()
        end = time.monotonic() + self.timeout_s
        while not self._stop and time.monotonic() < end:
            try:
                downstream, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._active_connections.add(downstream)
            try:
                with downstream:
                    downstream.settimeout(self.idle_timeout_s)
                    try:
                        with socket.create_connection((self.next_host, self.next_port),
                                                      timeout=self.idle_timeout_s) as upstream:
                            self._active_connections.add(upstream)
                            upstream.settimeout(self.idle_timeout_s)
                            try:
                                self._forward_connection(downstream, upstream, addr)
                            finally:
                                self._active_connections.discard(upstream)
                    except Exception as exc:
                        self.had_errors = True
                        self._write({"type": "RELAY_CONNECTION_ERROR", "error": repr(exc),
                                     "source_addr": list(addr)})
            finally:
                self._active_connections.discard(downstream)
        if self.sock:
            self.sock.close()
        self._write({"type": "RELAY_STOPPED", "had_errors": self.had_errors,
                     "reason": "SIGNAL" if self._stop else "DURATION"})
        if self.had_errors:
            raise RuntimeError("relay encountered forwarding errors")

    def _forward_connection(self, downstream, upstream, addr):
        max_deadline = time.monotonic() + self.connection_max_lifetime_s
        idle_deadline = time.monotonic() + self.idle_timeout_s
        tracker = StrictTransferTracker()
        while True:
            body = _read_framed(downstream, min(max_deadline, idle_deadline))
            if body is None:
                if tracker.active:
                    self._write({"type": "RELAY_TRUNCATED_TRANSFER",
                                 "packet_ids": sorted(tracker.active)})
                    self.had_errors = True
                return
            packet = json.loads(body.decode())
            if not isinstance(packet, dict):
                raise ValueError("relay packet is not an object")
            now = time.time()
            if packet.get("schema") == STRICT_END_SCHEMA:
                result = tracker.end(packet)
                if result.get("status") != "COMPLETE":
                    self._write({"type": "RELAY_END_REJECTED",
                                 "packet_id": packet.get("packet_id"),
                                 "status": result.get("status"),
                                 "reason": result.get("reason")})
                    raise ValueError("strict END validation failed")
                state = result["state"]
                header = state["header"]
                pid = header["packet_id"]
                source_node = packet.get("source_node") or header["origin_source_node"]
                observation_id = header["observation_id"]
                distance = self._distance(source_node, self.node_id)
                if distance > 100.0:
                    raise ValueError("incoming hop exceeds 100 m")
                evidence = {
                    "packet_id": pid, "transfer_id": pid,
                    "chunk_count": header["chunk_count"],
                    "observation_id": observation_id, "event_id": header["event_id"],
                    "attempt_nonce": header["attempt_nonce"],
                    "observation_provenance_sha256": header["observation_provenance_sha256"],
                    "transfer_fingerprint": header["transfer_fingerprint"],
                    "chunk_manifest_sha256": state["chunk_manifest_sha256"],
                    "image_sha256": header["image_sha256"],
                    "payload_sha256": header["payload_sha256"],
                    "origin_source_node": header["origin_source_node"],
                }
                self._write({"type": "RELAY_RECEIVED_END", **evidence,
                             "source_node": source_node, "receiver_node": self.node_id,
                             "hop_distance_m": distance, "source_addr": list(addr),
                             "received_frame_sha256": hashlib.sha256(body).hexdigest()})
                forwarded = dict(packet)
                forwarded["origin_source_node"] = header["origin_source_node"]
                forwarded["source_node"] = self.node_id
                forwarded_body = json.dumps(forwarded, sort_keys=True).encode()
                _send_framed(upstream, forwarded_body)
                self._write({"type": "RELAY_FORWARDED_END", **evidence,
                             "sender_node": self.node_id,
                             "receiver_node": self.next_node,
                             "hop_distance_m": self._distance(self.node_id, self.next_node),
                             "forwarded_frame_sha256": hashlib.sha256(forwarded_body).hexdigest(),
                             "forwarded_at": time.time()})
                ack_body = _read_framed(upstream, time.monotonic() + self.ack_timeout_s,
                                        max_bytes=65535)
                if ack_body is None:
                    raise TimeoutError("missing upstream ACK")
                ack = json.loads(ack_body.decode())
                valid = isinstance(ack, dict)
                if valid:
                    for key in ("ack_id", "transfer_id", "event_id", "observation_id",
                                "attempt_nonce", "observation_provenance_sha256",
                                "transfer_fingerprint", "chunk_manifest_sha256",
                                "payload_sha256", "image_sha256"):
                        expected = pid if key in ("ack_id", "transfer_id") else header.get(key)
                        if ack.get(key) != expected:
                            valid = False
                            break
                if valid:
                    valid = (ack.get("state") == "RECEIVED_BY_GCS"
                             and ack.get("image_valid") is True
                             and ack.get("chunk_count") == header["chunk_count"]
                             and isinstance(ack.get("receiver_id"), str) and bool(ack["receiver_id"])
                             and isinstance(ack.get("destination_id"), str) and bool(ack["destination_id"])
                             and (not self.expected_receiver_id or ack.get("receiver_id") == self.expected_receiver_id)
                             and (not self.expected_destination_id or ack.get("destination_id") == self.expected_destination_id)
                             and (ack.get("receiver_evidence_class") == "EXTERNAL_ENDPOINT_PENDING"
                                  or (self.label == LOCALHOST_INTEGRATION
                                      and ack.get("receiver_evidence_class") in ("LOCALHOST_TESTED", "CONTAINER_TESTED")))
                             and isinstance(ack.get("receipt_evidence_hash"), str)
                             and bool(ack["receipt_evidence_hash"]))
                if valid:
                    if (self.label != LOCALHOST_INTEGRATION
                            and (packet.get("clock_offset_s") is None
                                 or packet.get("clock_uncertainty_s") is None)):
                        valid = False
                if valid:
                    try:
                        offset = float(packet.get("clock_offset_s") or 0.0)
                        uncertainty = float(packet.get("clock_uncertainty_s") or 0.0)
                        reassembled = float(ack["reassembled_wall_time"])
                        validated = float(ack["validated_wall_time"])
                        received = float(ack["gcs_received_wall_time"])
                        persisted = float(ack["persisted_wall_time"])
                        ack_sent = float(ack["ack_sent_wall_time"])
                        corrected_ack = ack_sent - offset
                        valid = (all(math.isfinite(value) for value in (
                                    offset, uncertainty, reassembled, validated, received,
                                    persisted, ack_sent))
                                 and reassembled <= validated <= received <= persisted <= ack_sent
                                 and corrected_ack <= time.time() + 1.0 + uncertainty
                                 and time.time() - corrected_ack <= self.ack_max_age_s + uncertainty)
                    except (KeyError, TypeError, ValueError):
                        valid = False
                if not valid:
                    self._write({"type": "RELAY_ACK_REJECTED", "packet_id": pid,
                                 "reason": "identity_nonce_hash_identity_or_freshness"})
                    raise ValueError("upstream ACK validation failed")
                _send_framed(downstream, ack_body)
                self._write({"type": "ACK_FORWARDED", **evidence,
                             "ack": ack, "sender_node": self.next_node,
                             "receiver_node": self.node_id,
                             "forwarded_at": time.time(),
                             "ack_frame_sha256": hashlib.sha256(ack_body).hexdigest()})
                return
            if packet.get("schema") != STRICT_SCHEMA:
                self._write({"type": "RELAY_CHUNK_REJECTED",
                             "packet_id": packet.get("packet_id"),
                             "status": "STRICT_SCHEMA_REQUIRED"})
                raise ValueError("relay requires strict V2 chunks")
            validation = tracker.add(packet, now)
            if validation.get("status") == "DUPLICATE_CHUNK":
                self._write({"type": "RELAY_DUPLICATE_CHUNK",
                             "packet_id": validation.get("packet_id"),
                             "chunk_id": packet.get("chunk_id"),
                             "chunk_sha256": packet.get("chunk_sha256")})
                idle_deadline = time.monotonic() + self.idle_timeout_s
                continue
            if validation.get("status") != "ACCEPTED":
                self._write({"type": "RELAY_CHUNK_REJECTED",
                             "packet_id": validation.get("packet_id"),
                             "chunk_id": packet.get("chunk_id"),
                             "status": validation.get("status"),
                             "reason": validation.get("reason")})
                raise ValueError("strict relay chunk validation failed")
            header = validation["state"]["header"]
            pid = header["packet_id"]
            source_node = packet.get("source_node") or header["origin_source_node"]
            distance = self._distance(source_node, self.node_id)
            if distance > 100.0:
                raise ValueError("incoming hop exceeds 100 m")
            evidence = {
                "packet_id": pid, "transfer_id": pid,
                "chunk_id": packet["chunk_id"], "chunk_index": packet["chunk_index"],
                "chunk_count": packet["chunk_count"],
                "observation_id": header["observation_id"], "event_id": header["event_id"],
                "attempt_nonce": header["attempt_nonce"],
                "chunk_sha256": packet["chunk_sha256"],
                "payload_sha256": header["payload_sha256"],
                "image_sha256": header["image_sha256"],
                "observation_provenance_sha256": header["observation_provenance_sha256"],
                "transfer_fingerprint": header["transfer_fingerprint"],
                "chunk_manifest_sha256": header["chunk_manifest_sha256"],
                "created_time": header["created_time"], "expires_time": header["expires_time"],
                "clock_source": header["clock_source"],
                "origin_source_node": header["origin_source_node"],
                "chunk_bytes": len(validation["chunk"]),
            }
            self._write({"type": "RELAY_RECEIVED_CHUNK", **evidence,
                         "source_node": source_node, "receiver_node": self.node_id,
                         "hop_distance_m": distance, "source_addr": list(addr),
                         "received_at": now,
                         "received_frame_sha256": hashlib.sha256(body).hexdigest()})
            forwarded = dict(packet)
            forwarded["origin_source_node"] = header["origin_source_node"]
            forwarded["source_node"] = self.node_id
            forwarded_body = json.dumps(forwarded, sort_keys=True).encode()
            _send_framed(upstream, forwarded_body)
            self._write({"type": "RELAY_FORWARDED_CHUNK", **evidence,
                         "sender_node": self.node_id, "receiver_node": self.next_node,
                         "hop_distance_m": self._distance(self.node_id, self.next_node),
                         "forwarded_at": time.time(),
                         "forwarded_frame_sha256": hashlib.sha256(forwarded_body).hexdigest()})
            idle_deadline = time.monotonic() + self.idle_timeout_s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--node-id", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--next-host", required=True)
    ap.add_argument("--next-port", type=int, required=True)
    ap.add_argument("--next-node", required=True)
    ap.add_argument("--positions-json", default=None,
                    help="Optional JSON; otherwise read POSITIONS_JSON from the environment")
    ap.add_argument("--journal", required=True)
    ap.add_argument("--duration", type=int, default=30)
    ap.add_argument("--label", default=LOCALHOST_INTEGRATION)
    ap.add_argument("--idle-timeout", type=float, default=10.0)
    ap.add_argument("--connection-max-lifetime", type=float, default=30.0)
    ap.add_argument("--ack-timeout", type=float, default=10.0)
    ap.add_argument("--ack-max-age", type=float, default=5.0)
    ap.add_argument("--expected-receiver-id", default=None)
    ap.add_argument("--expected-destination-id", default=None)
    args = ap.parse_args()
    raw_positions = args.positions_json
    if raw_positions is None:
        raw_positions = os.environ.get("POSITIONS_JSON")
    encoded_positions = os.environ.get("POSITIONS_JSON_B64")
    if encoded_positions:
        raw_positions = base64.b64decode(encoded_positions, validate=True).decode("utf-8")
    if not raw_positions:
        raise SystemExit("POSITIONS_JSON or --positions-json is required")
    RelayNode(args.node_id, args.host, args.port, args.next_host, args.next_port,
              args.next_node, json.loads(raw_positions), args.journal,
              timeout_s=args.duration, label=args.label,
              idle_timeout_s=args.idle_timeout,
              connection_max_lifetime_s=args.connection_max_lifetime,
              ack_timeout_s=args.ack_timeout, ack_max_age_s=args.ack_max_age,
              expected_receiver_id=args.expected_receiver_id,
              expected_destination_id=args.expected_destination_id).serve()


if __name__ == "__main__":
    main()
