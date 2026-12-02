#!/usr/bin/env python3
"""SS-owned independent GCS TCP/UDP receiver with chunked image transfer.

A local-loopback run is explicitly labelled LOCALHOST_GCS and is not external
GCS evidence. The receiver validates chunk/payload/image SHA256 values,
persists verified original bytes, and ACKs the exact transfer and observation.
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

from delivery_evidence import (CONTAINER_TESTED, EXTERNAL_ENDPOINT_CONNECTED,
                               EXTERNAL_ENDPOINT_PENDING, LOCALHOST_TESTED,
                               TamperEvidentJournal)
from gcs_config import TrustPolicy, is_loopback_host, load_json_object
from transfer_protocol import (SCHEMA, STRICT_SCHEMA, TransferReassembler,
                               chunk_manifest_digest, observation_provenance_digest,
                               payload_digest, sha256_bytes)

CREATED = "CREATED"
QUEUED = "QUEUED"
TRANSMITTED = "TRANSMITTED"
RECEIVED_BY_GCS = "RECEIVED_BY_GCS"
ACK_SENT = "ACK_SENT"
ACK_CORRELATED = "ACK_CORRELATED"
LOCALHOST_GCS = "LOCALHOST_GCS"
EXTERNAL_GCS = "EXTERNAL_GCS"
END_SCHEMA = "SS_IMAGE_TRANSFER_END_V1"
STRICT_END_SCHEMA = "SS_IMAGE_TRANSFER_END_V2"


def packet_digest(packet: dict) -> str:
    """Compatibility alias using the shared canonical payload digest."""
    return payload_digest(packet)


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


def validate_image_metadata(metadata: dict, image: bytes, packet_id: str,
                            strict: bool = True) -> list[str]:
    """Return fail-closed metadata errors for an original-image receipt."""
    errors = []
    if not isinstance(metadata, dict):
        return ["METADATA_NOT_OBJECT"]
    observation_id = metadata.get("observation_id")
    if not isinstance(observation_id, str) or not observation_id:
        errors.append("OBSERVATION_ID_MISSING")
    if metadata.get("event_id") != observation_id:
        errors.append("EVENT_OBSERVATION_MISMATCH")
    if metadata.get("uav_id") is None:
        errors.append("UAV_ID_MISSING")
    if metadata.get("roi_id") is None or metadata.get("aruco_id") is None:
        errors.append("POI_IDENTITY_MISSING")
    gps = metadata.get("gps")
    if not isinstance(gps, dict):
        errors.append("GPS_MISSING")
    else:
        for key in ("lat", "lon", "alt"):
            try:
                value = float(gps[key])
            except (KeyError, TypeError, ValueError):
                errors.append("GPS_%s_MISSING" % key.upper())
                continue
            if not math.isfinite(value):
                errors.append("GPS_%s_NOT_FINITE" % key.upper())
    try:
        captured = float(metadata.get("wall_time"))
    except (TypeError, ValueError):
        errors.append("CAMERA_TIMESTAMP_MISSING")
    else:
        if not math.isfinite(captured):
            errors.append("CAMERA_TIMESTAMP_NOT_FINITE")
    if metadata.get("image_sha256") != sha256_bytes(image):
        errors.append("IMAGE_HASH_METADATA_MISMATCH")
    if metadata.get("raw_observation_sha256") not in (None, sha256_bytes(image)):
        errors.append("RAW_OBSERVATION_HASH_MISMATCH")
    if strict:
        if metadata.get("packet_id") != packet_id:
            errors.append("PACKET_ID_METADATA_MISMATCH")
        if metadata.get("transfer_id") != packet_id:
            errors.append("TRANSFER_ID_METADATA_MISMATCH")
        if metadata.get("clock_domain") != "WALL_TIME":
            errors.append("CLOCK_DOMAIN_METADATA_MISMATCH")
        for key in ("detection_completed_wall_time", "detection_monotonic"):
            try:
                value = float(metadata.get(key))
            except (TypeError, ValueError):
                errors.append(key.upper() + "_MISSING")
                continue
            if not math.isfinite(value):
                errors.append(key.upper() + "_NOT_FINITE")
        if not isinstance(metadata.get("source_node"), str) or not metadata.get("source_node"):
            errors.append("SOURCE_NODE_MISSING")
        image_bytes = metadata.get("image_bytes")
        if (not isinstance(image_bytes, int) or isinstance(image_bytes, bool)
                or image_bytes != len(image)):
            errors.append("IMAGE_LENGTH_MISMATCH")
        if not isinstance(metadata.get("image_format"), str) or not metadata.get("image_format"):
            errors.append("IMAGE_FORMAT_MISSING")
        for key in ("image_width", "image_height"):
            value = metadata.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                errors.append(key.upper() + "_INVALID")
        encoding = str(metadata.get("image_format", "")).lower()
        channels = {"rgb8": 3, "bgr8": 3, "mono8": 1}.get(encoding)
        width, height = metadata.get("image_width"), metadata.get("image_height")
        if (channels is not None and isinstance(width, int) and isinstance(height, int)
                and not isinstance(width, bool) and not isinstance(height, bool)
                and width > 0 and height > 0
                and len(image) != width * height * channels):
            errors.append("RAW_IMAGE_DIMENSION_LENGTH_MISMATCH")
    return errors


class GcsReceiver:
    def __init__(self, host: str, port: int, journal: str, timeout_s: float = 60.0,
                 label: str | None = None, image_dir: str | None = None,
                 reassembly_timeout_s: float = 30.0, ready_event=None,
                 transport: str = "tcp", connection_timeout_s: float = 10.0,
                 idle_timeout_s: float | None = None,
                 connection_max_lifetime_s: float = 30.0,
                 receiver_id: str | None = None,
                 destination_id: str | None = None,
                 trust_policy: TrustPolicy | dict | None = None,
                 require_evidence_chain: bool | None = None,
                 independent_verifier_evidence: dict | None = None):
        if (timeout_s <= 0 or reassembly_timeout_s <= 0 or connection_timeout_s <= 0
                or connection_max_lifetime_s <= 0
                or (idle_timeout_s is not None and idle_timeout_s <= 0)):
            raise ValueError("timeouts must be positive")
        if not all(math.isfinite(float(v)) for v in
                   (timeout_s, reassembly_timeout_s, connection_timeout_s,
                    connection_max_lifetime_s, idle_timeout_s or connection_timeout_s)):
            raise ValueError("timeouts must be finite")
        self.host = host
        self.port = int(port)
        if not 0 <= self.port <= 65535:
            raise ValueError("receiver port must be in [0,65535]")
        self.journal = journal
        self.timeout_s = float(timeout_s)
        self.connection_timeout_s = float(connection_timeout_s)
        self.idle_timeout_s = float(idle_timeout_s if idle_timeout_s is not None
                                    else connection_timeout_s)
        self.connection_max_lifetime_s = float(connection_max_lifetime_s)
        loopback = is_loopback_host(host)
        container_fixture = label in (CONTAINER_TESTED, "CONTAINER_INTEGRATION")
        self.label = label or (LOCALHOST_GCS if loopback else EXTERNAL_ENDPOINT_PENDING)
        if self.label == EXTERNAL_GCS:
            raise ValueError("EXTERNAL_GCS self-labeling is not permitted; keep endpoint pending")
        self.external_pending = not loopback and not container_fixture
        if isinstance(trust_policy, dict):
            trust_policy = TrustPolicy.from_dict(trust_policy)
        if self.external_pending:
            if not isinstance(trust_policy, TrustPolicy) or not trust_policy.is_valid():
                raise ValueError("external receiver requires valid explicit trust policy")
            if not receiver_id or not destination_id:
                raise ValueError("external receiver requires receiver_id and destination_id")
            if self.port == 0:
                raise ValueError("external receiver requires a concrete port")
        self.trust_policy = trust_policy or (TrustPolicy.fixture(
            CONTAINER_TESTED if container_fixture else LOCALHOST_TESTED))
        self.receiver_id = receiver_id or ("SS_%s_RECEIVER" % self.label)
        self.destination_id = destination_id or ("SS_%s_DESTINATION" % self.label)
        self.require_evidence_chain = (True if self.external_pending
                                       else bool(require_evidence_chain))
        self.evidence_class = (EXTERNAL_ENDPOINT_PENDING if self.external_pending
                               else CONTAINER_TESTED if container_fixture else LOCALHOST_TESTED)
        self.image_dir = Path(image_dir) if image_dir else Path(journal).parent / "received_images"
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self.reassembler = TransferReassembler(timeout_s=reassembly_timeout_s,
                                               strict=self.external_pending)
        self.ready_event = ready_event
        self.transport = transport.lower()
        if self.transport not in ("udp", "tcp"):
            raise ValueError("transport must be udp or tcp")
        self.completed: dict[str, dict] = {}
        self.legacy_seen: dict[str, str] = {}
        self.sock = None
        self._active_connections = set()
        self._stop = False
        self.had_errors = False
        self.evidence_journal = TamperEvidentJournal(self.journal)
        if self.require_evidence_chain and self.evidence_journal.integrity not in ("EMPTY", "VERIFIED"):
            raise ValueError("external receiver requires tamper-evident journal")
        self._load_journal()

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
    def _listener_socket(host, port, socktype):
        infos = socket.getaddrinfo(host, int(port), socket.AF_UNSPEC, socktype,
                                   flags=socket.AI_PASSIVE)
        if not infos:
            raise OSError("receiver address did not resolve")
        family, kind, proto, _, address = infos[0]
        sock = socket.socket(family, kind, proto)
        if socktype == socket.SOCK_STREAM:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        sock.bind(address)
        return sock

    def serve(self):
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        if self.transport == "tcp":
            return self.serve_tcp()
        self.sock = self._listener_socket(self.host, self.port, socket.SOCK_DGRAM)
        self.sock.settimeout(0.5)
        self._write({"type": "RECEIVER_READY", "label": self.label,
                     "host": self.host, "port": self.port,
                     "receiver_id": self.receiver_id,
                     "destination_id": self.destination_id,
                     "evidence_class": self.evidence_class, "trust_policy": self.trust_policy.to_dict(),
                     "journal_integrity": self.evidence_journal.integrity,
                     "pid": os.getpid(), "wall_time": time.time()})
        if self.ready_event is not None:
            self.ready_event.set()
        end = time.monotonic() + self.timeout_s
        while not self._stop and time.monotonic() < end:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                packet = json.loads(data.decode())
            except Exception:
                self._write({"type": "INVALID_JSON", "bytes": len(data),
                             "source_addr": list(addr), "wall_time": time.time()})
                continue
            if not isinstance(packet, dict):
                self._write({"type": "INVALID_PACKET", "source_addr": list(addr),
                             "wall_time": time.time()})
                continue
            try:
                if packet.get("schema") in (SCHEMA, STRICT_SCHEMA):
                    self._handle_chunk(packet, addr)
                elif packet.get("schema") in (END_SCHEMA, STRICT_END_SCHEMA):
                    self._handle_udp_end(packet, addr)
                elif self.external_pending:
                    self._write({"type": "EXTERNAL_LEGACY_REJECTED",
                                 "source_addr": list(addr), "wall_time": time.time()})
                else:
                    self._handle_legacy(packet, addr)
            except Exception as exc:
                self.had_errors = True
                self._write({"type": "HANDLER_ERROR", "error": repr(exc),
                             "packet_id": packet.get("packet_id"),
                             "source_addr": list(addr), "wall_time": time.time()})
        if self.sock:
            self.sock.close()
        self._write({"type": "RECEIVER_STOPPED", "had_errors": self.had_errors,
                     "reason": "SIGNAL" if self._stop else "DURATION"})
        if self.had_errors:
            raise RuntimeError("GCS receiver encountered handler errors")

    @staticmethod
    def _recv_exact(sock, size, deadline=None):
        chunks = []
        remaining = size
        while remaining:
            if deadline is not None:
                remaining_s = deadline - time.monotonic()
                if remaining_s <= 0:
                    raise TimeoutError("absolute receive deadline exceeded")
                sock.settimeout(min(getattr(sock, "gettimeout", lambda: None)() or remaining_s,
                                   remaining_s))
            data = sock.recv(remaining)
            if not data:
                return None
            chunks.append(data)
            remaining -= len(data)
        return b"".join(chunks)

    @staticmethod
    def _send_framed(sock, obj):
        data = json.dumps(obj, sort_keys=True).encode()
        sock.sendall(struct.pack(">I", len(data)) + data)

    def serve_tcp(self):
        self.sock = self._listener_socket(self.host, self.port, socket.SOCK_STREAM)
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self._write({"type": "RECEIVER_READY", "label": self.label,
                     "transport": "tcp", "host": self.host, "port": self.port,
                     "receiver_id": self.receiver_id,
                     "destination_id": self.destination_id,
                     "evidence_class": self.evidence_class, "trust_policy": self.trust_policy.to_dict(),
                     "journal_integrity": self.evidence_journal.integrity,
                     "connection_idle_timeout_s": self.idle_timeout_s,
                     "connection_max_lifetime_s": self.connection_max_lifetime_s,
                     "pid": os.getpid(), "wall_time": time.time()})
        if self.ready_event is not None:
            self.ready_event.set()
        end = time.monotonic() + self.timeout_s
        while not self._stop and time.monotonic() < end:
            try:
                conn, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._active_connections.add(conn)
            try:
                with conn:
                    max_deadline = time.monotonic() + self.connection_max_lifetime_s
                    idle_deadline = time.monotonic() + self.idle_timeout_s
                    connection_transfers = {}
                    while not self._stop:
                        deadline = min(max_deadline, idle_deadline)
                        try:
                            header = self._recv_exact(conn, 4, deadline=deadline)
                        except TimeoutError:
                            self._write({"type": "CONNECTION_IDLE_OR_LIFETIME_TIMEOUT",
                                         "source_addr": list(addr), "wall_time": time.time()})
                            break
                        if header is None:
                            break
                        size = struct.unpack(">I", header)[0]
                        if size <= 0 or size > 32 * 1024 * 1024:
                            self._write({"type": "INVALID_TCP_FRAME", "size": size,
                                         "source_addr": list(addr), "wall_time": time.time()})
                            break
                        try:
                            raw = self._recv_exact(conn, size, deadline=deadline)
                        except TimeoutError:
                            self._write({"type": "CONNECTION_IDLE_OR_LIFETIME_TIMEOUT",
                                         "source_addr": list(addr), "wall_time": time.time()})
                            break
                        if raw is None:
                            break
                        packet = json.loads(raw.decode())
                        if not isinstance(packet, dict):
                            raise ValueError("packet is not an object")
                        if packet.get("schema") in (END_SCHEMA, STRICT_END_SCHEMA):
                            pid = packet.get("packet_id")
                            receipt = self.completed.get(pid)
                            state = connection_transfers.get(pid)
                            strict_end = packet.get("schema") == STRICT_END_SCHEMA
                            valid_end = bool(
                                receipt and isinstance(pid, str) and pid
                                and packet.get("transfer_id") == pid
                                and packet.get("observation_id") == receipt.get("observation_id")
                                and packet.get("event_id") == receipt.get("event_id")
                                and packet.get("chunk_count") == receipt.get("chunk_count")
                                and isinstance(packet.get("attempt_nonce"), str)
                                and packet.get("attempt_nonce"))
                            if valid_end and strict_end:
                                valid_end = (
                                    packet.get("observation_provenance_sha256") == receipt.get("observation_provenance_sha256")
                                    and packet.get("transfer_fingerprint") == receipt.get("transfer_fingerprint")
                                    and packet.get("chunk_manifest_sha256") == receipt.get("chunk_manifest_sha256")
                                    and packet.get("attempt_nonce") == self.reassembler.latest_nonce.get(pid))
                            elif valid_end:
                                valid_end = ((state and state.get("attempt_nonce") == packet.get("attempt_nonce"))
                                             or receipt.get("attempt_nonce") == packet.get("attempt_nonce"))
                            if not valid_end:
                                self.had_errors = True
                                self._write({"type": "END_REJECTED", "packet_id": pid,
                                             "reason": "identity_nonce_or_chunk_count",
                                             "source_addr": list(addr), "wall_time": time.time()})
                                break
                            ack = self._ack_dict(receipt, packet.get("attempt_nonce"))
                            self._send_framed(conn, ack)
                            self._write({"type": ACK_SENT, "label": self.label,
                                         "packet_id": pid, "transport": "tcp", "ack": ack,
                                         "receipt_evidence_hash": receipt.get("evidence_record_hash"),
                                         "state": ACK_SENT,
                                         "source_addr": list(addr), "wall_time": time.time()})
                            break
                        if packet.get("schema") in (SCHEMA, STRICT_SCHEMA):
                            status = self._handle_tcp_chunk(packet, addr)
                            if status in ("COMPLETE", "DUPLICATE", "PENDING", None):
                                pid = packet.get("packet_id")
                                if isinstance(pid, str) and pid:
                                    connection_transfers[pid] = {
                                        "attempt_nonce": packet.get("attempt_nonce"),
                                        "chunk_count": packet.get("chunk_count"),
                                        "observation_id": packet.get("observation_id")}
                            if status == "REJECTED":
                                self.had_errors = True
                                break
                        elif self.external_pending:
                            self._write({"type": "EXTERNAL_LEGACY_REJECTED",
                                         "source_addr": list(addr), "wall_time": time.time()})
                            break
                        else:
                            self._handle_tcp_packet(packet, addr, conn)
                            break
                        idle_deadline = time.monotonic() + self.idle_timeout_s
            except Exception as exc:
                self.had_errors = True
                self._write({"type": "TCP_HANDLER_ERROR", "error": repr(exc),
                             "source_addr": list(addr), "wall_time": time.time()})
            finally:
                self._active_connections.discard(conn)
        if self.sock:
            self.sock.close()
        self._write({"type": "RECEIVER_STOPPED", "had_errors": self.had_errors,
                     "reason": "SIGNAL" if self._stop else "DURATION"})
        if self.had_errors:
            raise RuntimeError("GCS receiver encountered handler errors")

    def _record_progress(self, frame, result):
        status = result.get("status")
        if status not in ("PENDING", "DUPLICATE_CHUNK", "COMPLETE", "DUPLICATE"):
            return
        pid = result.get("packet_id") or frame.get("packet_id")
        received = result.get("received")
        expected = result.get("expected") or result.get("chunk_count")
        if status == "COMPLETE":
            received = expected = result.get("chunk_count")
        self._write({"type": "TRANSFER_PROGRESS", "packet_id": pid,
                     "transfer_id": frame.get("transfer_id"),
                     "chunk_id": frame.get("chunk_id"),
                     "observation_id": frame.get("observation_id"),
                     "status": status, "received": received, "expected": expected,
                     "missing_indices": self.reassembler.missing(pid),
                     "clock_source": frame.get("clock_source"),
                     "wall_time": time.time(), "label": self.label})

    def _handle_tcp_chunk(self, frame: dict, addr) -> str | None:
        result = self.reassembler.add(frame)
        self._record_progress(frame, result)
        status = result.get("status")
        pid = result.get("packet_id") or frame.get("packet_id")
        if status == "COMPLETE":
            receipt = self._accept_completed(result, addr, frame, send_ack=False,
                                             strict_metadata=frame.get("schema") == STRICT_SCHEMA)
            return "COMPLETE" if receipt is not None else "REJECTED"
        if status == "DUPLICATE":
            receipt = self.completed.get(pid)
            if result.get("fresh_attempt"):
                self._write({"type": "DUPLICATE_REACK", "packet_id": pid,
                             "transport": "tcp", "source_addr": list(addr),
                             "receipt_nonce": receipt.get("attempt_nonce") if receipt else None,
                             "ack_nonce": frame.get("attempt_nonce"),
                             "receipt_evidence_hash": receipt.get("evidence_record_hash") if receipt else None,
                             "wall_time": time.time()})
                return "DUPLICATE"
            if result.get("replay") and not self.external_pending:
                self._write({"type": "DUPLICATE_PACKET", "packet_id": pid,
                             "transport": "tcp", "source_addr": list(addr),
                             "wall_time": time.time()})
                return "DUPLICATE"
            self._write({"type": "REPLAY_REJECTED", "packet_id": pid,
                         "transport": "tcp", "source_addr": list(addr),
                         "wall_time": time.time()})
            return "REJECTED"
        if status in ("CORRUPT_CHUNK", "CORRUPT_IMAGE", "CORRUPT_PAYLOAD",
                      "CONFLICT", "INVALID_FRAME", "OVERSIZE", "CAPACITY",
                      "INVALID_METADATA", "EXPIRED", "CLOCK_DOMAIN_MISMATCH",
                      "STALE_ATTEMPT", "STRICT_SCHEMA_REQUIRED"):
            self._write({"type": "TRANSFER_REJECTED", "packet_id": pid,
                         "status": status, "transport": "tcp",
                         "source_addr": list(addr), "wall_time": time.time()})
            return "REJECTED"
        return None

    def _handle_tcp_packet(self, packet: dict, addr, conn):
        pid = packet.get("packet_id")
        if not pid:
            self._write({"type": "NO_PACKET_ID", "transport": "tcp",
                         "source_addr": list(addr), "wall_time": time.time()})
            return
        payload = packet.get("payload")
        if not isinstance(payload, dict):
            self._write({"type": "INVALID_PAYLOAD", "packet_id": pid,
                         "transport": "tcp", "wall_time": time.time()})
            return
        actual = payload_digest(payload)
        claimed = packet.get("payload_sha256")
        try:
            image = base64.b64decode(payload.get("image_b64", ""), validate=True)
        except Exception:
            image = b""
        image_sha = sha256_bytes(image) if image else None
        claimed_image = payload.get("image_sha256")
        if pid in self.completed:
            existing = self.completed[pid]
            if (existing["payload_sha256_computed"] != actual
                    or existing["image_sha256_computed"] != image_sha):
                self._write({"type": "PACKET_ID_CONFLICT", "packet_id": pid,
                             "transport": "tcp", "source_addr": list(addr),
                             "wall_time": time.time()})
                return
            ack = self._ack_dict(existing, packet.get("attempt_nonce"))
            self._send_framed(conn, ack)
            self._write({"type": "DUPLICATE_PACKET", "packet_id": pid,
                         "transport": "tcp", "ack": ack,
                         "source_addr": list(addr), "wall_time": time.time()})
            return
        if claimed != actual or not claimed_image or claimed_image != image_sha:
            self._write({"type": "TRANSFER_REJECTED", "packet_id": pid,
                         "status": "INTEGRITY_FAILED", "transport": "tcp",
                         "payload_valid": claimed == actual,
                         "image_valid": claimed_image == image_sha if claimed_image else False,
                         "wall_time": time.time()})
            return
        result = {"status": "COMPLETE", "packet_id": pid,
                  "observation_id": payload.get("observation_id"),
                  "image": image, "image_sha256": image_sha,
                  "payload_sha256": actual, "metadata": payload,
                  "chunk_count": 1}
        # Reuse the verified receipt/image persistence path. Legacy whole-frame
        # packets retain compatibility but still require observation/GPS/time.
        receipt = self._accept_completed(result, addr, packet, send_ack=False,
                                         strict_metadata=False)
        if receipt is None:
            return
        ack = self._ack_dict(receipt, packet.get("attempt_nonce"))
        self._send_framed(conn, ack)
        self._write({"type": ACK_SENT, "label": self.label,
                     "packet_id": pid, "transport": "tcp", "ack": ack,
                     "state": ACK_SENT, "source_addr": list(addr),
                     "wall_time": time.time()})

    def _ack_dict(self, receipt: dict, attempt_nonce: str | None = None):
        return {"ack_id": receipt["packet_id"],
                "transfer_id": receipt["packet_id"],
                "attempt_nonce": attempt_nonce,
                "receiver_id": self.receiver_id,
                "destination_id": self.destination_id,
                "receiver_evidence_class": self.evidence_class,
                "event_id": receipt.get("event_id"),
                "observation_id": receipt.get("observation_id"),
                "uav_id": receipt.get("uav_id"),
                "source_node": (receipt.get("source_node")
                                or (receipt.get("metadata") or {}).get("source_node")),
                "origin_source_node": (receipt.get("origin_source_node")
                                       or (receipt.get("metadata") or {}).get("origin_source_node")),
                "payload_sha256": receipt["payload_sha256_computed"],
                "image_sha256": receipt["image_sha256_computed"],
                "image_valid": receipt["image_valid"],
                "receipt_evidence_hash": receipt.get("evidence_record_hash"),
                "receipt_nonce": receipt.get("attempt_nonce"),
                "observation_provenance_sha256": receipt.get("observation_provenance_sha256"),
                "transfer_fingerprint": receipt.get("transfer_fingerprint"),
                "chunk_manifest_sha256": receipt.get("chunk_manifest_sha256"),
                "chunk_count": receipt.get("chunk_count"),
                "clock_evidence_id": receipt.get("clock_evidence_id"),
                "state": RECEIVED_BY_GCS,
                "reassembled_wall_time": receipt.get("reassembled_wall_time",
                                                       receipt["receiver_wall_time"]),
                "gcs_received_wall_time": receipt["receiver_wall_time"],
                "persisted_wall_time": receipt.get("persisted_wall_time",
                                                   receipt["receiver_wall_time"]),
                "validated_wall_time": receipt.get("validated_wall_time",
                                                    receipt["receiver_wall_time"]),
                "ack_sent_wall_time": time.time()}

    def _handle_chunk(self, frame: dict, addr):
        result = self.reassembler.add(frame)
        self._record_progress(frame, result)
        status = result.get("status")
        pid = result.get("packet_id") or frame.get("packet_id")
        if status == "COMPLETE":
            self._accept_completed(result, addr, frame,
                                   send_ack=not self.external_pending,
                                   strict_metadata=frame.get("schema") == STRICT_SCHEMA)
        elif status == "DUPLICATE":
            receipt = self.completed.get(pid)
            if result.get("fresh_attempt"):
                self._write({"type": "DUPLICATE_REACK", "packet_id": pid,
                             "label": self.label, "source_addr": list(addr),
                             "receipt_nonce": receipt.get("attempt_nonce") if receipt else None,
                             "ack_nonce": frame.get("attempt_nonce"),
                             "receipt_evidence_hash": receipt.get("evidence_record_hash") if receipt else None,
                             "wall_time": time.time()})
                if not self.external_pending:
                    self._ack_completed(receipt, addr, frame.get("attempt_nonce"))
            elif result.get("replay") and self.external_pending:
                self._write({"type": "REPLAY_REJECTED", "packet_id": pid,
                             "label": self.label, "source_addr": list(addr),
                             "wall_time": time.time()})
            else:
                self._write({"type": "DUPLICATE_PACKET", "packet_id": pid,
                             "label": self.label, "source_addr": list(addr),
                             "wall_time": time.time()})
                self._ack_completed(receipt, addr, frame.get("attempt_nonce"))
        elif status in ("CORRUPT_CHUNK", "CORRUPT_IMAGE", "CORRUPT_PAYLOAD",
                        "CONFLICT", "INVALID_FRAME", "OVERSIZE", "CAPACITY",
                        "INVALID_METADATA", "EXPIRED", "CLOCK_DOMAIN_MISMATCH",
                        "STALE_ATTEMPT", "STRICT_SCHEMA_REQUIRED"):
            self._write({"type": "TRANSFER_REJECTED", "packet_id": pid,
                         "status": status, "label": self.label,
                         "source_addr": list(addr), "wall_time": time.time()})

    def _handle_udp_end(self, packet: dict, addr):
        pid = packet.get("packet_id")
        receipt = self.completed.get(pid)
        strict_end = packet.get("schema") == STRICT_END_SCHEMA
        valid = bool(receipt and packet.get("transfer_id") == pid
                     and packet.get("observation_id") == receipt.get("observation_id")
                     and packet.get("event_id") == receipt.get("event_id")
                     and packet.get("chunk_count") == receipt.get("chunk_count")
                     and isinstance(packet.get("attempt_nonce"), str)
                     and packet.get("attempt_nonce"))
        if valid and strict_end:
            valid = (packet.get("observation_provenance_sha256") == receipt.get("observation_provenance_sha256")
                     and packet.get("transfer_fingerprint") == receipt.get("transfer_fingerprint")
                     and packet.get("chunk_manifest_sha256") == receipt.get("chunk_manifest_sha256")
                     and packet.get("attempt_nonce") == self.reassembler.latest_nonce.get(pid))
        elif valid:
            valid = packet.get("attempt_nonce") == receipt.get("attempt_nonce")
        if not valid:
            self.had_errors = True
            self._write({"type": "END_REJECTED", "packet_id": pid,
                         "reason": "identity_nonce_or_chunk_count",
                         "source_addr": list(addr), "wall_time": time.time()})
            return
        self._ack_completed(receipt, addr, packet.get("attempt_nonce"))

    def _accept_completed(self, result: dict, addr, frame: dict, send_ack=True,
                          strict_metadata=True):
        pid = result["packet_id"]
        metadata = result["metadata"]
        image = result["image"]
        computed_payload = payload_digest(metadata)
        computed_image = sha256_bytes(image)
        payload_valid = computed_payload == result["payload_sha256"]
        image_valid = computed_image == result["image_sha256"]
        metadata_errors = validate_image_metadata(metadata, image, pid,
                                                  strict=strict_metadata)
        if frame.get("schema") == STRICT_SCHEMA:
            expected_provenance = observation_provenance_digest(
                metadata, computed_image, pid, pid)
            expected_manifest = chunk_manifest_digest(
                [result["chunk_hashes"][index] for index in range(result["chunk_count"])])
            if (result.get("observation_provenance_sha256") != expected_provenance
                    or frame.get("observation_provenance_sha256") != expected_provenance
                    or result.get("transfer_fingerprint") != frame.get("transfer_fingerprint")
                    or result.get("chunk_manifest_sha256") != expected_manifest
                    or frame.get("chunk_manifest_sha256") != expected_manifest):
                metadata_errors.append("STRICT_PROVENANCE_OR_MANIFEST_MISMATCH")
        if not payload_valid or not image_valid or metadata_errors:
            self._write({"type": "TRANSFER_REJECTED", "packet_id": pid,
                         "status": "INTEGRITY_OR_METADATA_FAILED",
                         "payload_valid": payload_valid,
                         "image_valid": image_valid,
                         "metadata_errors": metadata_errors,
                         "wall_time": time.time()})
            return None
        if pid in self.completed:
            existing = self.completed[pid]
            if (existing.get("payload_sha256_computed") != computed_payload
                    or existing.get("image_sha256_computed") != computed_image
                    or existing.get("observation_id") != metadata.get("observation_id")
                    or existing.get("observation_provenance_sha256") != result.get("observation_provenance_sha256")
                    or existing.get("transfer_fingerprint") != result.get("transfer_fingerprint")):
                self._write({"type": "PACKET_ID_CONFLICT", "packet_id": pid,
                             "source_addr": list(addr), "wall_time": time.time()})
                return None
            if not existing.get("chunk_hashes") and result.get("chunk_hashes"):
                existing = dict(existing)
                existing["chunk_hashes"] = dict(result["chunk_hashes"])
                existing["attempt_nonce"] = result.get("attempt_nonce") or frame.get("attempt_nonce")
                self.completed[pid] = existing
                self._write({"type": "RESTORED_CHUNK_FINGERPRINTS",
                             "packet_id": pid, "chunk_count": result.get("chunk_count"),
                             "wall_time": time.time()})
            return existing
        validated_at = time.time()
        reassembled_at = result.get("completed_time") or validated_at
        image_path = self.image_dir / (pid.replace("/", "_") + ".raw")
        temp_path = image_path.with_suffix(".tmp")
        try:
            with temp_path.open("wb") as f:
                f.write(image)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, image_path)
            _fsync_directory(self.image_dir)
        except Exception:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        persisted_at = time.time()
        event_id = metadata.get("event_id") or metadata.get("observation_id")
        receipt = {
            "type": "GCS_RECEIPT", "label": self.label,
            "packet_id": pid, "transfer_id": pid, "event_id": event_id,
            "receiver_id": self.receiver_id,
            "destination_id": self.destination_id,
            "receiver_evidence_class": self.evidence_class,
            "evidence_state": (EXTERNAL_ENDPOINT_CONNECTED if self.external_pending
                               else self.evidence_class),
            "attempt_nonce": result.get("attempt_nonce") or frame.get("attempt_nonce"),
            "observation_provenance_sha256": result.get("observation_provenance_sha256"),
            "transfer_fingerprint": result.get("transfer_fingerprint"),
            "chunk_manifest_sha256": result.get("chunk_manifest_sha256"),
            "trust_policy": self.trust_policy.to_dict(),
            "clock_evidence_id": metadata.get("clock_evidence_id"),
            "clock_evidence_ref": metadata.get("clock_evidence_ref"),
            "clock_domain": metadata.get("clock_domain"),
            "chunk_hashes": dict(result.get("chunk_hashes", {})),
            "observation_id": metadata.get("observation_id"),
            "metadata": metadata,
            "created_time": result.get("created_time"),
            "expires_time": result.get("expires_time"),
            "clock_source": result.get("clock_source"),
            "uav_id": metadata.get("uav_id"), "roi_id": metadata.get("roi_id"),
            "source_node": metadata.get("source_node"),
            "origin_source_node": (result.get("origin_source_node")
                                   or metadata.get("origin_source_node")
                                   or metadata.get("source_node")),
            "aruco_id": metadata.get("aruco_id"), "gps": metadata.get("gps"),
            "hops": metadata.get("hops", frame.get("hops", [])),
            "hop_distances_m": metadata.get("hop_distances_m", []),
            "sim_time_s": metadata.get("sim_time_s"),
            "detection_wall_time": metadata.get("wall_time"),
            "reassembled_wall_time": reassembled_at,
            "validated_wall_time": validated_at,
            "persisted_wall_time": persisted_at,
            "receiver_wall_time": persisted_at,
            "payload_sha256_claimed": result["payload_sha256"],
            "payload_sha256_computed": computed_payload,
            "payload_valid": True,
            "image_sha256_claimed": result["image_sha256"],
            "image_sha256_computed": computed_image,
            "image_valid": True,
            "image_path": str(image_path), "image_bytes": len(image),
            "chunk_count": result["chunk_count"],
            "source_addr": list(addr), "state": RECEIVED_BY_GCS,
        }
        receipt["latency_s"] = (
            receipt["receiver_wall_time"] - receipt["detection_wall_time"]
            if receipt["detection_wall_time"] is not None else None)
        # Durable evidence must exist before the receipt can be ACKed or reused.
        chained = self._write(receipt)
        for key in ("evidence_chain_id", "evidence_seq", "evidence_prev_hash",
                    "evidence_record_hash"):
            receipt[key] = chained[key]
        self.completed[pid] = receipt
        if send_ack:
            self._ack_completed(receipt, addr,
                                result.get("attempt_nonce") or frame.get("attempt_nonce"))
        return receipt

    def _ack_completed(self, receipt: dict | None, addr,
                       attempt_nonce: str | None = None):
        if receipt is None:
            return
        ack = self._ack_dict(receipt, attempt_nonce)
        try:
            self.sock.sendto(json.dumps(ack, sort_keys=True).encode(), addr)
            self._write({"type": ACK_SENT, "label": self.label,
                         "packet_id": receipt["packet_id"], "ack": ack,
                         "receipt_evidence_hash": receipt.get("evidence_record_hash"),
                         "receipt_nonce": receipt.get("attempt_nonce"),
                         "ack_nonce": attempt_nonce,
                         "state": ACK_SENT, "source_addr": list(addr)})
        except Exception as exc:
            self._write({"type": "ACK_SEND_FAILED", "packet_id": receipt["packet_id"],
                         "error": repr(exc)})

    def _handle_legacy(self, packet: dict, addr):
        """Compatibility path for small legacy packets; not used for images."""
        if self.external_pending:
            self._write({"type": "EXTERNAL_LEGACY_REJECTED",
                         "source_addr": list(addr), "wall_time": time.time()})
            return
        pid = packet.get("packet_id") or packet.get("id")
        if not pid:
            self._write({"type": "NO_PACKET_ID", "source_addr": list(addr),
                         "wall_time": time.time()})
            return
        payload = packet.get("payload", packet)
        actual = payload_digest(payload)
        claimed = packet.get("payload_sha256")
        image_b64 = payload.get("image_b64", packet.get("image_b64", ""))
        try:
            image = base64.b64decode(image_b64) if image_b64 else b""
        except Exception:
            image = b""
        image_sha = sha256_bytes(image) if image else None
        claimed_image = payload.get("image_sha256", packet.get("image_sha256"))
        content_key = "%s|%s|%s" % (actual, image_sha, pid)
        if pid in self.completed:
            existing = self.completed[pid]
            if (existing.get("payload_sha256_computed") != actual
                    or existing.get("image_sha256_computed") != image_sha
                    or existing.get("event_id") != packet.get("event_id", payload.get("event_id"))):
                self._write({"type": "PACKET_ID_CONFLICT", "packet_id": pid,
                             "source_addr": list(addr), "wall_time": time.time()})
                return
            self._ack_completed(existing, addr, packet.get("attempt_nonce"))
            return
        if pid in self.legacy_seen:
            if self.legacy_seen[pid] == content_key:
                self._ack_completed(self.completed.get(pid), addr)
            else:
                self._write({"type": "PACKET_ID_CONFLICT", "packet_id": pid,
                             "wall_time": time.time()})
            return
        receipt = {
            "type": "GCS_RECEIPT", "label": self.label, "packet_id": pid,
            "event_id": packet.get("event_id", payload.get("event_id")),
            "uav_id": packet.get("uav_id", payload.get("uav_id")),
            "roi_id": packet.get("roi_id", payload.get("roi_id")),
            "sim_time_s": packet.get("sim_time_s", payload.get("sim_time_s")),
            "detection_wall_time": packet.get("wall_time", payload.get("wall_time")),
            "receiver_wall_time": time.time(),
            "payload_sha256_claimed": claimed,
            "payload_sha256_computed": actual,
            "payload_valid": claimed == actual if claimed else False,
            "image_sha256_claimed": claimed_image,
            "image_sha256_computed": image_sha,
            "image_valid": claimed_image == image_sha if claimed_image else None,
            "source_addr": list(addr), "state": RECEIVED_BY_GCS,
        }
        receipt["latency_s"] = (
            receipt["receiver_wall_time"] - receipt["detection_wall_time"]
            if receipt["detection_wall_time"] is not None else None)
        if receipt["payload_valid"] and receipt["image_valid"] is not False:
            self.legacy_seen[pid] = content_key
            self.completed[pid] = receipt
            self._write(receipt)
            self._ack_completed(receipt, addr, packet.get("attempt_nonce"))
        else:
            receipt["state"] = "REJECTED"
            self._write(receipt)

    def _load_journal(self):
        retired_nonces: dict[str, list[str]] = {}
        for record in self.evidence_journal.records:
            if record.get("type") == "DUPLICATE_REACK" and record.get("ack_nonce"):
                retired_nonces.setdefault(record["packet_id"], []).append(record["ack_nonce"])
        for record in self.evidence_journal.records:
            if not isinstance(record, dict):
                continue
            if (record.get("type") != "GCS_RECEIPT"
                    or record.get("payload_valid") is not True
                    or record.get("image_valid") is not True
                    or not record.get("packet_id")):
                continue
            image_path = record.get("image_path")
            if not image_path:
                continue
            try:
                image_data = Path(image_path).read_bytes()
                actual = sha256_bytes(image_data)
            except OSError:
                continue
            if actual != record.get("image_sha256_computed"):
                continue
            if record.get("image_bytes") != len(image_data):
                continue
            metadata = record.get("metadata")
            if not isinstance(metadata, dict):
                continue
            if payload_digest(metadata) != record.get("payload_sha256_computed"):
                continue
            if metadata.get("image_sha256") != actual:
                continue
            pid = record["packet_id"]
            if pid in self.completed:
                existing = self.completed[pid]
                if (existing.get("payload_sha256_computed") != record.get("payload_sha256_computed")
                        or existing.get("image_sha256_computed") != actual):
                    raise ValueError("conflicting persisted packet identity: %s" % pid)
                continue
            self.completed[pid] = record
            chunk_hashes = record.get("chunk_hashes")
            if isinstance(chunk_hashes, dict) and chunk_hashes:
                restored = {
                    "status": "COMPLETE", "packet_id": pid,
                    "transfer_id": record.get("transfer_id"),
                    "observation_id": record.get("observation_id"),
                    "event_id": record.get("event_id"),
                    "observation_provenance_sha256": record.get("observation_provenance_sha256"),
                    "transfer_fingerprint": record.get("transfer_fingerprint"),
                    "chunk_manifest_sha256": record.get("chunk_manifest_sha256"),
                    "origin_source_node": record.get("metadata", {}).get("source_node"),
                    "image": image_data, "image_sha256": actual,
                    "payload_sha256": record.get("payload_sha256_computed"),
                    "metadata": metadata,
                    "chunk_count": record.get("chunk_count"),
                    "chunk_hashes": {int(k): v for k, v in chunk_hashes.items()},
                    "created_time": record.get("created_time"),
                    "expires_time": record.get("expires_time"),
                    "clock_source": record.get("clock_source"),
                    "attempt_nonce": record.get("attempt_nonce"),
                }
                self.reassembler.restore_completed(
                    restored, retired_nonces.get(pid, []))
                if retired_nonces.get(pid):
                    self.reassembler.latest_nonce[pid] = retired_nonces[pid][-1]

    def _write(self, record):
        Path(self.journal).parent.mkdir(parents=True, exist_ok=True)
        if self.evidence_journal.integrity == "LEGACY_UNCHAINED" and not self.require_evidence_chain:
            with open(self.journal, "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
            _fsync_directory(Path(self.journal).parent)
            return record
        chained = self.evidence_journal.append(record)
        _fsync_directory(Path(self.journal).parent)
        return chained


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--journal", required=True)
    ap.add_argument("--duration", type=int, default=60)
    ap.add_argument("--label", default=None)
    ap.add_argument("--image-dir", default=None)
    ap.add_argument("--transport", choices=["udp", "tcp"], default="tcp")
    ap.add_argument("--connection-timeout", type=float, default=10.0)
    ap.add_argument("--idle-timeout", type=float, default=None)
    ap.add_argument("--connection-max-lifetime", type=float, default=30.0)
    ap.add_argument("--receiver-id", default=None)
    ap.add_argument("--destination-id", default=None)
    ap.add_argument("--trust-policy-json", default=None)
    ap.add_argument("--trust-policy-path", default=None)
    ap.add_argument("--require-evidence-chain", action="store_true")
    args = ap.parse_args()
    trust = load_json_object(args.trust_policy_json, args.trust_policy_path)
    GcsReceiver(args.host, args.port, args.journal, args.duration, args.label,
                image_dir=args.image_dir, transport=args.transport,
                connection_timeout_s=args.connection_timeout,
                idle_timeout_s=args.idle_timeout,
                connection_max_lifetime_s=args.connection_max_lifetime,
                receiver_id=args.receiver_id, destination_id=args.destination_id,
                trust_policy=TrustPolicy.from_dict(trust) if trust else None,
                require_evidence_chain=True if args.require_evidence_chain else None).serve()


if __name__ == "__main__":
    main()
