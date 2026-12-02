"""SS-owned GCS transports with explicit, non-promoting delivery evidence."""
from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import secrets
import socket
import struct
import threading
import time

from clock_sync import ClockSyncEvidence
from delivery_evidence import (CONTAINER_TESTED, EXTERNAL_ENDPOINT_CONNECTED,
                               LOCALHOST_TESTED, TamperEvidentJournal)
from gcs_config import GcsConfig, TrustPolicy, is_loopback_host
from transfer_protocol import (encode_transfer, observation_provenance_digest,
                               payload_digest)

CREATED = "CREATED"
QUEUED = "QUEUED"
TRANSMITTED = "TRANSMITTED"
RECEIVED_BY_GCS = "RECEIVED_BY_GCS"
ACK_SENT = "ACK_SENT"
ACK_CORRELATED = "ACK_CORRELATED"
LOCALHOST_GCS = "LOCALHOST_GCS"
EXTERNAL_GCS = "EXTERNAL_GCS"


def packet_sha(payload: dict) -> str:
    return payload_digest(payload)


def _open_udp_socket(host: str, port: int):
    infos = socket.getaddrinfo(host, int(port), socket.AF_UNSPEC, socket.SOCK_DGRAM)
    if not infos:
        raise OSError("GCS host did not resolve")
    family, socktype, proto, _, _ = infos[0]
    sock = socket.socket(family, socktype, proto)
    bind = ("::", 0) if family == socket.AF_INET6 else ("0.0.0.0", 0)
    sock.bind(bind)
    sock.settimeout(0.2)
    return sock


class LoopbackGcsReceiver(threading.Thread):
    def __init__(self, port: int, journal_path, stop_after: float = 20.0):
        super().__init__(daemon=True)
        self.port = port
        self.journal_path = str(journal_path)
        self.stop_after = stop_after
        self.stop_flag = threading.Event()
        self.receipts = []
        self.sock = None

    def run(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.settimeout(0.2)
        end = time.monotonic() + self.stop_after
        while time.monotonic() < end and not self.stop_flag.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                obj = json.loads(data.decode())
            except Exception:
                continue
            pid = obj.get("packet_id") or obj.get("id")
            payload = obj.get("payload", obj)
            digest = payload_digest(payload)
            receipt = {"type": "RECEIPT_LOCAL_LOOPBACK", "id": pid,
                       "packet_id": pid, "payload_sha256": digest,
                       "computed_sha256": digest,
                       "payload_valid": obj.get("payload_sha256", digest) == digest,
                       "frame_sha256": obj.get("frame_sha256"),
                       "event_id": obj.get("event_id"), "uav_id": obj.get("uav_id"),
                       "roi_id": obj.get("roi_id"), "sim_time_s": obj.get("sim_time_s"),
                       "receiver_wall_time": time.time(), "source_addr": list(addr),
                       "state": RECEIVED_BY_GCS}
            self.receipts.append(receipt)
            with open(self.journal_path, "a") as f:
                f.write(json.dumps(receipt) + "\n")
            ack = {"ack_id": pid, "event_id": obj.get("event_id"),
                   "payload_sha256": digest, "state": RECEIVED_BY_GCS,
                   "receiver_wall_time": receipt["receiver_wall_time"]}
            try:
                self.sock.sendto(json.dumps(ack).encode(), addr)
            except Exception:
                pass
            if obj.get("final"):
                break
        if self.sock:
            self.sock.close()

    def stop(self):
        self.stop_flag.set()


class LoopbackGcsSender:
    def __init__(self, gcs_port: int, timeout_s: float = 2.0):
        self.gcs_port = gcs_port
        self.timeout_s = timeout_s
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.2)
        self.states = []

    def send(self, payload: dict) -> dict:
        packet = dict(payload)
        pid = packet.get("packet_id") or packet.get("id")
        body = packet.get("payload", packet)
        digest = payload_digest(body)
        packet["packet_id"] = pid
        packet["payload_sha256"] = digest
        self.states = [CREATED, QUEUED]
        self.sock.sendto(json.dumps(packet, sort_keys=True).encode(),
                         ("127.0.0.1", self.gcs_port))
        self.states.append(TRANSMITTED)
        end = time.monotonic() + self.timeout_s
        while time.monotonic() < end:
            try:
                raw, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            try:
                ack = json.loads(raw.decode())
            except Exception:
                continue
            if ack.get("ack_id") != pid or ack.get("payload_sha256") != digest:
                continue
            self.states.extend([RECEIVED_BY_GCS, ACK_CORRELATED])
            return {"status": ACK_CORRELATED, "packet_id": pid,
                    "ack_id": ack.get("ack_id"),
                    "payload_sha256": digest, "states": list(self.states),
                    "classification": "LOCAL_LOOPBACK"}
        return {"status": "ACK_TIMEOUT", "packet_id": pid,
                "states": list(self.states), "classification": "LOCAL_LOOPBACK"}

    def close(self):
        self.sock.close()


class ExternalGcsSender:
    """Configurable endpoint sender with trust/clock/evidence fail-closed gates."""

    def __init__(self, host: str, port: int, timeout_s: float = 3.0,
                 retries: int = 3, backoff_s: float = 0.2,
                 chunk_bytes: int = 32768, chunk_pacing_s: float = 0.0002,
                 transport: str = "tcp", ack_max_age_s: float = 5.0,
                 packet_ttl_s: float = 30.0, clock_synchronized: bool = False,
                 config: GcsConfig | None = None,
                 trust_policy: TrustPolicy | None = None,
                 clock_evidence: ClockSyncEvidence | dict | None = None,
                 destination_id: str | None = None,
                 receiver_id: str | None = None,
                 evidence_journal: str | None = None,
                 evidence_class: str | None = None):
        if config is not None:
            if host != config.host or int(port) != config.port:
                raise ValueError("sender endpoint does not match GcsConfig")
            self.config = config
        else:
            if not is_loopback_host(host) and trust_policy is None:
                raise ValueError("external endpoint requires explicit trust_policy")
            if isinstance(clock_evidence, dict):
                clock_evidence = ClockSyncEvidence.from_dict(clock_evidence)
            default_class = LOCALHOST_TESTED if is_loopback_host(host) else \
                "EXTERNAL_ENDPOINT_PENDING"
            self.config = GcsConfig(
                host=host, port=int(port), transport=transport,
                timeout_s=timeout_s, retries=retries, backoff_s=backoff_s,
                chunk_bytes=chunk_bytes, chunk_pacing_s=chunk_pacing_s,
                ack_max_age_s=ack_max_age_s, packet_ttl_s=packet_ttl_s,
                destination_id=destination_id or "LOCALHOST_FIXTURE",
                receiver_id=receiver_id,
                trust_policy=trust_policy or TrustPolicy.fixture(
                    evidence_class or default_class),
                clock_evidence=clock_evidence,
                evidence_journal=evidence_journal,
                evidence_class=evidence_class or default_class,
                allow_unsynchronized_external=bool(clock_synchronized))
        self.config.assert_ready()
        self.host = self.config.host
        self.port = self.config.port
        self.timeout_s = self.config.timeout_s
        self.retries = self.config.retries
        self.backoff_s = self.config.backoff_s
        self.chunk_bytes = self.config.chunk_bytes
        self.chunk_pacing_s = self.config.chunk_pacing_s
        self.transport = self.config.transport
        self.ack_max_age_s = self.config.ack_max_age_s
        self.packet_ttl_s = self.config.packet_ttl_s
        self.clock_evidence = self.config.clock_evidence
        self.endpoint_class = self.config.endpoint_class
        self.clock_synchronized = (True if self.endpoint_class == LOCALHOST_GCS
                                   else bool(self.clock_evidence and self.clock_evidence.is_valid()))
        self.destination_id = self.config.destination_id
        self.receiver_id = self.config.receiver_id
        self.evidence_class = self.config.evidence_class
        self.sock = _open_udp_socket(self.host, self.port)
        self.states = []
        self.events = collections.deque(maxlen=1024)
        self._frame_cache = {}
        self._closed = False
        self.evidence_journal = (TamperEvidentJournal(self.config.evidence_journal)
                                 if self.config.evidence_journal else None)

    @classmethod
    def from_config(cls, config: GcsConfig):
        return cls(config.host, config.port, config=config)

    @classmethod
    def from_env(cls, environ=None):
        return cls.from_config(GcsConfig.from_env(environ=environ))

    def diagnose_connection(self) -> dict:
        """Read-only DNS/TCP diagnostics; never sends a report or claims receipt."""
        self.config.assert_ready()
        result = {"host": self.host, "port": self.port,
                  "transport": self.transport,
                  "endpoint_class": self.endpoint_class,
                  "destination_id": self.destination_id,
                  "external_delivery_verified": False,
                  "independently_verified": False,
                  "config_sha256": self.config.config_hash}
        started = time.monotonic()
        try:
            addresses = socket.getaddrinfo(self.host, self.port, socket.AF_UNSPEC,
                                           socket.SOCK_STREAM)
            result["resolved_addresses"] = sorted({a[4][0] for a in addresses})
            result["dns_valid"] = True
        except OSError as exc:
            result.update({"dns_valid": False, "reachable": False,
                           "error_type": type(exc).__name__, "error": str(exc),
                           "elapsed_s": time.monotonic() - started})
            return result
        if self.transport == "udp":
            result.update({"reachable": None, "status": "DNS_ONLY_UDP_NO_HANDSHAKE",
                           "elapsed_s": time.monotonic() - started})
            return result
        try:
            with socket.create_connection((self.host, self.port),
                                          timeout=self.timeout_s):
                result["reachable"] = True
                result["status"] = "TCP_CONNECTED_NO_PAYLOAD_SENT"
                result["evidence_state"] = EXTERNAL_ENDPOINT_CONNECTED
        except OSError as exc:
            result.update({"reachable": False, "status": "TCP_CONNECT_FAILED",
                           "error_type": type(exc).__name__, "error": str(exc)})
        result["elapsed_s"] = time.monotonic() - started
        return result

    def _metadata(self, observation: dict) -> dict:
        observation_id = observation.get("observation_id")
        event_id = observation.get("event_id")
        if not observation_id and self.endpoint_class == LOCALHOST_GCS:
            observation_id = event_id
        if not isinstance(observation_id, str) or not observation_id:
            raise ValueError("observation_id is required")
        if event_id != observation_id:
            raise ValueError("observation_id/event_id mismatch")
        try:
            detection_wall = float(observation["detection_completed_wall_time"])
            detection_monotonic = float(observation["detection_monotonic"])
        except (KeyError, TypeError, ValueError) as exc:
            if self.endpoint_class == EXTERNAL_GCS:
                raise ValueError("authoritative detector-completion timestamps are required") from exc
            detection_wall = float(observation.get("capture_wall_time",
                                                   observation.get("wall_time", 0.0)))
            detection_monotonic = float(observation.get("capture_monotonic", 0.0))
        if not math.isfinite(detection_wall) or not math.isfinite(detection_monotonic):
            raise ValueError("detector-completion timestamps must be finite")
        return {
            "observation_id": observation_id,
            "event_id": event_id,
            "uav_id": observation.get("uav_id"),
            "camera_id": observation.get("camera_id"),
            "roi_id": observation.get("roi_id"),
            "aruco_id": observation.get("aruco_id"),
            "gps": observation.get("gps"),
            "sim_time_s": observation.get("simulation_time_s"),
            "wall_time": detection_wall,
            "capture_wall_time": observation.get("capture_wall_time", detection_wall),
            "detection_completed_wall_time": detection_wall,
            "detection_monotonic": detection_monotonic,
            "clock_domain": "WALL_TIME",
            "clock_evidence_id": (self.clock_evidence.evidence_id
                                  if self.clock_evidence else None),
            "clock_evidence_ref": (self.clock_evidence.evidence_ref
                                   if self.clock_evidence else None),
            "corners": observation.get("source_provenance", {}).get("corners"),
            "detector_parameters": observation.get("detector_parameters"),
            "detection_confidence": observation.get("detection_confidence"),
            "confidence_status": observation.get("confidence_status"),
            "raw_observation_sha256": observation.get("raw_observation_sha256"),
            "image_format": (observation.get("original_image") or {}).get("encoding"),
            "image_width": (observation.get("original_image") or {}).get("width"),
            "image_height": (observation.get("original_image") or {}).get("height"),
            "camera_topic": observation.get("source_provenance", {}).get("topic"),
            "source_node": "uav%d" % int(observation.get("uav_id", 0)),
        }

    def send(self, observation: dict, image: bytes,
             packet_id: str | None = None) -> dict:
        if self._closed:
            raise RuntimeError("GCS sender is closed")
        self.config.assert_ready()
        self.events.clear()
        if self.transport == "tcp":
            return self._send_tcp(observation, image, packet_id)
        return self._send_udp(observation, image, packet_id)

    @staticmethod
    def _recv_exact(sock, size, deadline=None):
        chunks = []
        remaining = size
        while remaining:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("absolute receive deadline exceeded")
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

    def _valid_ack(self, ack: dict, pid: str, event_id: str,
                   expected_payload: str, expected_image: str,
                   attempt_nonce: str, expected_frame: dict | None = None):
        if not isinstance(ack, dict):
            return False, "invalid_ack"
        if (ack.get("ack_id") != pid or ack.get("transfer_id") != pid
                or ack.get("attempt_nonce") != attempt_nonce):
            return False, "ack_identity_mismatch"
        if (ack.get("event_id") != event_id
                or ack.get("observation_id") != event_id):
            return False, "ack_observation_mismatch"
        if expected_frame is not None and (
                expected_frame.get("origin_source_node") is not None
                or expected_frame.get("uav_id") is not None):
            origin = expected_frame.get("origin_source_node")
            if origin is not None and ack.get("origin_source_node") != origin:
                return False, "ack_origin_uav_mismatch"
            expected_uav = expected_frame.get("uav_id")
            if expected_uav is not None and ack.get("uav_id") != expected_uav:
                return False, "ack_uav_identity_mismatch"
        if self.endpoint_class == EXTERNAL_GCS:
            if ack.get("destination_id") != self.destination_id:
                return False, "ack_destination_mismatch"
            if not self.receiver_id or ack.get("receiver_id") != self.receiver_id:
                return False, "ack_receiver_mismatch"
            if ack.get("receiver_evidence_class") != "EXTERNAL_ENDPOINT_PENDING":
                return False, "ack_receiver_evidence_class_mismatch"
            if not isinstance(ack.get("receipt_evidence_hash"), str) or not ack["receipt_evidence_hash"]:
                return False, "ack_receipt_evidence_missing"
            if not isinstance(ack.get("receipt_nonce"), str) or not ack["receipt_nonce"]:
                return False, "ack_receipt_nonce_missing"
            if expected_frame is not None:
                for key in ("observation_provenance_sha256", "transfer_fingerprint",
                            "chunk_manifest_sha256"):
                    if ack.get(key) != expected_frame.get(key):
                        return False, "ack_%s_mismatch" % key
                if ack.get("chunk_count") != expected_frame.get("chunk_count"):
                    return False, "ack_chunk_count_mismatch"
                if ack.get("clock_evidence_id") != expected_frame.get("metadata", {}).get("clock_evidence_id"):
                    return False, "ack_clock_evidence_mismatch"
        if ack.get("state") != RECEIVED_BY_GCS:
            return False, "ack_state_invalid"
        if (ack.get("payload_sha256") != expected_payload
                or ack.get("image_sha256") != expected_image
                or ack.get("image_valid") is not True):
            return False, "ack_integrity_mismatch"
        try:
            reassembled_time = float(ack.get("reassembled_wall_time"))
            receipt_time = float(ack.get("gcs_received_wall_time"))
            if self.endpoint_class == EXTERNAL_GCS and "persisted_wall_time" not in ack:
                return False, "ack_timestamp_invalid"
            persisted_time = float(ack.get("persisted_wall_time", receipt_time))
            validated_time = float(ack.get("validated_wall_time"))
            ack_time = float(ack.get("ack_sent_wall_time"))
        except (TypeError, ValueError):
            return False, "ack_timestamp_invalid"
        if (not all(math.isfinite(v) for v in
                    (reassembled_time, receipt_time, persisted_time, validated_time, ack_time))
                or reassembled_time > validated_time + 1.0
                or validated_time > persisted_time + 1.0
                or abs(persisted_time - receipt_time) > 1.0
                or receipt_time > ack_time + 1.0):
            return False, "ack_timestamp_invalid"
        corrected_ack_time = ack_time - (self.clock_evidence.offset_s
                                         if self.clock_evidence else 0.0)
        age = time.time() - corrected_ack_time
        if age < -1.0 or age > self.ack_max_age_s:
            return False, "ack_stale"
        return True, None

    def _frames_for(self, packet_id, image, metadata, expected_payload,
                    expected_image):
        cached = self._frame_cache.get(packet_id)
        if cached is not None:
            cached_payload, cached_image, created, expires = cached
            if cached_payload != expected_payload or cached_image != expected_image:
                raise ValueError("packet_id reused with different transfer content")
        else:
            created = time.time()
            expires = created + self.packet_ttl_s
            if len(self._frame_cache) >= 128:
                self._frame_cache.pop(next(iter(self._frame_cache)))
            self._frame_cache[packet_id] = (expected_payload, expected_image,
                                            created, expires)
        return encode_transfer(packet_id, image, metadata,
                               chunk_bytes=self.chunk_bytes,
                               created_time=created, expires_time=expires,
                               require_observation_id=True, strict=True)

    def _finalize_result(self, result: dict) -> dict:
        result = dict(result)
        if result.get("status") == "RETRY_EXHAUSTED":
            last = self.events[-1] if self.events else {}
            result["last_error"] = (last.get("error") or last.get("transport_error")
                                    or last.get("ack_rejected") or "UNKNOWN_TERMINAL_FAILURE")
            result["last_rejection_reason"] = last.get("ack_rejected")
        result.update({"destination_id": self.destination_id,
                       "receiver_id": self.receiver_id,
                       "config_sha256": self.config.config_hash,
                       "trust_policy": self.config.trust_policy.to_dict(),
                       "clock_evidence": self.clock_evidence.to_dict()
                                           if self.clock_evidence else None,
                       "external_delivery_verified": False,
                       "independently_verified": False,
                       "receipt_verification": "ACK_EMBEDDED_NOT_INDEPENDENT"})
        if result.get("status") == ACK_CORRELATED:
            result["evidence_state"] = (self.evidence_class
                                        if self.endpoint_class == LOCALHOST_GCS
                                        else EXTERNAL_ENDPOINT_CONNECTED)
        if self.evidence_journal is not None:
            core = {key: value for key, value in result.items()
                    if key not in ("sender_evidence_seq", "sender_evidence_hash",
                                   "sender_journal_integrity", "sender_result_core_sha256")}
            core_hash = hashlib.sha256(json.dumps(
                core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            record = {"type": "SENDER_DELIVERY_EVIDENCE",
                      "wall_time": time.time(), "result": core,
                      "sender_result_core_sha256": core_hash,
                      "transport_events": list(self.events)}
            chained = self.evidence_journal.append(record)
            result["sender_evidence_seq"] = chained["evidence_seq"]
            result["sender_evidence_hash"] = chained["evidence_record_hash"]
            result["sender_result_core_sha256"] = core_hash
            result["sender_journal_integrity"] = self.evidence_journal.integrity
        return result

    def _send_tcp(self, observation: dict, image: bytes,
                  packet_id: str | None = None) -> dict:
        observation_id = observation.get("observation_id")
        event_id = observation.get("event_id")
        if not observation_id and self.endpoint_class == LOCALHOST_GCS:
            observation_id = event_id
        if not isinstance(observation_id, str) or not observation_id:
            raise ValueError("observation_id is required")
        if event_id != observation_id:
            raise ValueError("observation_id/event_id mismatch")
        pid = packet_id or "pkt-%s" % observation_id
        metadata = self._metadata(observation)
        metadata["packet_id"] = pid
        metadata["transfer_id"] = pid
        metadata["image_bytes"] = len(image)
        metadata["image_sha256"] = hashlib.sha256(image).hexdigest()
        expected_image = metadata["image_sha256"]
        claimed_image = observation.get("raw_observation_sha256")
        if claimed_image and claimed_image != expected_image:
            raise ValueError("image bytes do not match observation raw_observation_sha256")
        expected_payload = payload_digest(metadata)
        frames = self._frames_for(pid, image, metadata, expected_payload,
                                  expected_image)
        self.states = [CREATED, QUEUED]
        first_attempt_start = None
        first_attempt_monotonic = None
        for attempt in range(1, self.retries + 1):
            attempt_start = time.time()
            attempt_monotonic = time.monotonic()
            if attempt == 1:
                first_attempt_start = attempt_start
                first_attempt_monotonic = attempt_monotonic
            attempt_deadline = attempt_monotonic + self.timeout_s
            attempt_nonce = "%s:attempt:%d:%s" % (pid, attempt, secrets.token_urlsafe(18))
            if attempt_start >= frames[0]["expires_time"]:
                return self._finalize_result({"status": "PACKET_EXPIRED",
                                              "packet_id": pid, "transfer_id": pid,
                                              "event_id": event_id,
                                              "observation_id": observation_id,
                                              "observation_provenance_sha256": frames[0]["observation_provenance_sha256"],
                                              "transfer_fingerprint": frames[0]["transfer_fingerprint"],
                                              "chunk_manifest_sha256": frames[0]["chunk_manifest_sha256"]})
            for frame in frames:
                frame["attempt_nonce"] = attempt_nonce
            chunk_send_times = []
            try:
                with socket.create_connection((self.host, self.port),
                                              timeout=self.timeout_s) as conn:
                    conn.settimeout(self.timeout_s)
                    for frame in frames:
                        remaining = attempt_deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("attempt deadline exceeded before chunk send")
                        conn.settimeout(remaining)
                        chunk_send_times.append(time.time())
                        self._send_framed(conn, frame)
                        if self.chunk_pacing_s:
                            time.sleep(self.chunk_pacing_s)
                    if time.monotonic() > attempt_deadline:
                        raise TimeoutError("attempt deadline exceeded before END")
                    conn.settimeout(max(0.001, attempt_deadline - time.monotonic()))
                    first = frames[0]
                    self._send_framed(conn, {"schema": "SS_IMAGE_TRANSFER_END_V2",
                                             "packet_id": pid, "transfer_id": pid,
                                             "attempt_nonce": attempt_nonce,
                                             "source_node": metadata["source_node"],
                                             "origin_source_node": first["origin_source_node"],
                                             "observation_id": observation_id,
                                             "event_id": event_id,
                                             "chunk_count": len(frames),
                                             "observation_provenance_sha256": first["observation_provenance_sha256"],
                                             "transfer_fingerprint": first["transfer_fingerprint"],
                                             "chunk_manifest_sha256": first["chunk_manifest_sha256"],
                    "clock_offset_s": (self.clock_evidence.offset_s if self.clock_evidence else None),
                    "clock_uncertainty_s": (self.clock_evidence.uncertainty_s if self.clock_evidence else None),
                                             "end_wall_time": time.time()})
                    self.states.append(TRANSMITTED)
                    self.events.append({"packet_id": pid, "attempt": attempt,
                                        "attempt_nonce": attempt_nonce, "transport": "tcp", "image_bytes": len(image),
                                        "chunks": len(frames),
                                        "sent_wall_time": attempt_start,
                                        "sent_monotonic": attempt_monotonic})
                    header = self._recv_exact(conn, 4, deadline=attempt_deadline)
                    if header is None:
                        raise TimeoutError("missing ACK header")
                    size = struct.unpack(">I", header)[0]
                    if size <= 0 or size > 65535:
                        raise ValueError("invalid ACK frame size")
                    ack_raw = self._recv_exact(conn, size, deadline=attempt_deadline)
                    if ack_raw is None:
                        raise TimeoutError("incomplete ACK frame")
                    ack = json.loads(ack_raw.decode())
                    valid, reason = self._valid_ack(
                        ack, pid, event_id, expected_payload, expected_image,
                        attempt_nonce, frames[0])
                    if not valid:
                        self.events.append({"packet_id": pid, "attempt": attempt,
                                            "attempt_nonce": attempt_nonce, "ack_rejected": reason,
                                            "rejected_wall_time": time.time()})
                        continue
                    correlated_monotonic = time.monotonic()
                    self.states.extend([RECEIVED_BY_GCS, ACK_CORRELATED])
                    return self._finalize_result({
                        "status": ACK_CORRELATED, "packet_id": pid,
                        "transfer_id": pid, "ack_id": ack.get("ack_id"),
                        "event_id": event_id, "observation_id": observation_id,
                        "observation_provenance_sha256": frames[0]["observation_provenance_sha256"],
                        "transfer_fingerprint": frames[0]["transfer_fingerprint"],
                        "chunk_manifest_sha256": frames[0]["chunk_manifest_sha256"],
                        "attempts": attempt,
                        "attempt_nonce": attempt_nonce, "ack": ack,
                        "payload_sha256": expected_payload,
                        "image_sha256": expected_image,
                        "reassembled_wall_time": float(ack["reassembled_wall_time"]),
                        "gcs_received_wall_time": float(ack["gcs_received_wall_time"]),
                        "persisted_wall_time": float(ack.get("persisted_wall_time",
                                                              ack["gcs_received_wall_time"])),
                        "validated_wall_time": float(ack["validated_wall_time"]),
                        "ack_sent_wall_time": float(ack["ack_sent_wall_time"]),
                        "first_send_wall_time": first_attempt_start,
                        "successful_send_wall_time": attempt_start,
                        "successful_send_monotonic": attempt_monotonic,
                        "chunk_sent_wall_times": chunk_send_times,
                        "packet_created_wall_time": frames[0]["created_time"],
                        "packet_expires_wall_time": frames[0]["expires_time"],
                        "clock_synchronized": self.clock_synchronized,
                        "ack_age_s": time.time() - (float(ack["ack_sent_wall_time"])
                                                    - (self.clock_evidence.offset_s
                                                       if self.clock_evidence else 0.0)),
                        "sender_correlated_wall_time": time.time(),
                        "sender_correlated_monotonic": correlated_monotonic,
                        "first_send_monotonic": first_attempt_monotonic,
                        "ack_roundtrip_monotonic_s": correlated_monotonic - attempt_monotonic,
                        "chunks": len(frames), "states": list(self.states),
                        "transport": "tcp", "endpoint_class": self.endpoint_class,
                        "endpoint": "%s:%d" % (self.host, self.port)})
            except (OSError, ValueError, TimeoutError, json.JSONDecodeError) as exc:
                self.events.append({"packet_id": pid, "attempt": attempt,
                                    "attempt_nonce": attempt_nonce, "transport_error": type(exc).__name__,
                                    "error": str(exc), "wall_time": time.time()})
            if attempt < self.retries and self.backoff_s:
                time.sleep(self.backoff_s)
        return self._finalize_result({"status": "RETRY_EXHAUSTED", "packet_id": pid,
                                      "transfer_id": pid, "event_id": event_id,
                                      "observation_id": observation_id,
                                      "observation_provenance_sha256": frames[0]["observation_provenance_sha256"],
                                      "transfer_fingerprint": frames[0]["transfer_fingerprint"],
                                      "chunk_manifest_sha256": frames[0]["chunk_manifest_sha256"],
                                      "attempts": self.retries,
                                      "last_error": self.events[-1].get("error") if self.events else None,
                                      "states": list(self.states), "transport": "tcp",
                                      "endpoint_class": self.endpoint_class,
                                      "endpoint": "%s:%d" % (self.host, self.port)})

    def _send_udp(self, observation: dict, image: bytes,
                  packet_id: str | None = None) -> dict:
        observation_id = observation.get("observation_id")
        event_id = observation.get("event_id")
        if not observation_id and self.endpoint_class == LOCALHOST_GCS:
            observation_id = event_id
        if not isinstance(observation_id, str) or not observation_id:
            raise ValueError("observation_id is required")
        if event_id != observation_id:
            raise ValueError("observation_id/event_id mismatch")
        pid = packet_id or "pkt-%s" % observation_id
        metadata = self._metadata(observation)
        metadata["packet_id"] = pid
        metadata["transfer_id"] = pid
        metadata["image_bytes"] = len(image)
        metadata["image_sha256"] = hashlib.sha256(image).hexdigest()
        expected_image = metadata["image_sha256"]
        claimed_image = observation.get("raw_observation_sha256")
        if claimed_image and claimed_image != expected_image:
            raise ValueError("image bytes do not match observation raw_observation_sha256")
        expected_payload = payload_digest(metadata)
        frames = self._frames_for(pid, image, metadata, expected_payload,
                                  expected_image)
        self.states = [CREATED, QUEUED]
        allowed_sources = {(a[4][0], a[4][1]) for a in socket.getaddrinfo(
            self.host, self.port, socket.AF_UNSPEC, socket.SOCK_DGRAM)}
        first_attempt_start = None
        first_attempt_monotonic = None
        for attempt in range(1, self.retries + 1):
            attempt_start = time.time()
            attempt_monotonic = time.monotonic()
            if attempt == 1:
                first_attempt_start = attempt_start
                first_attempt_monotonic = attempt_monotonic
            if attempt_start >= frames[0]["expires_time"]:
                return self._finalize_result({"status": "PACKET_EXPIRED",
                                              "packet_id": pid, "transfer_id": pid,
                                              "event_id": event_id,
                                              "observation_id": observation_id,
                                              "observation_provenance_sha256": frames[0]["observation_provenance_sha256"],
                                              "transfer_fingerprint": frames[0]["transfer_fingerprint"],
                                              "chunk_manifest_sha256": frames[0]["chunk_manifest_sha256"]})
            attempt_nonce = "%s:attempt:%d:%s" % (pid, attempt, secrets.token_urlsafe(18))
            chunk_send_times = []
            try:
                for frame in frames:
                    frame["attempt_nonce"] = attempt_nonce
                    chunk_send_times.append(time.time())
                    self.sock.sendto(json.dumps(frame, sort_keys=True).encode(),
                                     (self.host, self.port))
                    if self.chunk_pacing_s:
                        time.sleep(self.chunk_pacing_s)
                first = frames[0]
                end_frame = {"schema": "SS_IMAGE_TRANSFER_END_V2",
                             "packet_id": pid, "transfer_id": pid,
                             "attempt_nonce": attempt_nonce,
                             "source_node": metadata["source_node"],
                             "origin_source_node": first["origin_source_node"],
                             "observation_id": observation_id, "event_id": event_id,
                             "chunk_count": len(frames),
                             "observation_provenance_sha256": first["observation_provenance_sha256"],
                             "transfer_fingerprint": first["transfer_fingerprint"],
                             "chunk_manifest_sha256": first["chunk_manifest_sha256"],
                    "clock_offset_s": (self.clock_evidence.offset_s if self.clock_evidence else None),
                    "clock_uncertainty_s": (self.clock_evidence.uncertainty_s if self.clock_evidence else None),
                             "end_wall_time": time.time()}
                self.sock.sendto(json.dumps(end_frame, sort_keys=True).encode(),
                                 (self.host, self.port))
            except OSError as exc:
                self.events.append({"packet_id": pid, "attempt": attempt,
                                    "attempt_nonce": attempt_nonce, "transport_error": type(exc).__name__,
                                    "error": str(exc), "wall_time": time.time()})
                if attempt < self.retries and self.backoff_s:
                    time.sleep(self.backoff_s)
                continue
            self.states.append(TRANSMITTED)
            self.events.append({"packet_id": pid, "attempt": attempt,
                                "attempt_nonce": attempt_nonce, "chunks": len(frames), "sent_wall_time": attempt_start})
            end = time.monotonic() + self.timeout_s
            while time.monotonic() < end:
                try:
                    raw, addr = self.sock.recvfrom(65535)
                except socket.timeout:
                    continue
                try:
                    ack = json.loads(raw.decode())
                except Exception:
                    continue
                valid, reason = self._valid_ack(
                    ack, pid, event_id, expected_payload, expected_image,
                    attempt_nonce, frames[0])
                if not valid or (addr[0], addr[1]) not in allowed_sources:
                    if valid:
                        reason = "ack_source_mismatch"
                    self.events.append({"packet_id": pid, "attempt": attempt,
                                        "attempt_nonce": attempt_nonce, "ack_rejected": reason,
                                        "rejected_wall_time": time.time()})
                    continue
                correlated = {
                    "status": ACK_CORRELATED, "packet_id": pid,
                    "transfer_id": pid, "ack_id": ack.get("ack_id"),
                    "attempt_nonce": attempt_nonce, "ack": ack,
                    "event_id": event_id, "observation_id": observation_id,
                    "observation_provenance_sha256": first["observation_provenance_sha256"],
                    "transfer_fingerprint": first["transfer_fingerprint"],
                    "chunk_manifest_sha256": first["chunk_manifest_sha256"],
                    "clock_offset_s": (self.clock_evidence.offset_s if self.clock_evidence else None),
                    "clock_uncertainty_s": (self.clock_evidence.uncertainty_s if self.clock_evidence else None),
                    "attempts": attempt,
                    "payload_sha256": expected_payload,
                    "image_sha256": expected_image,
                    "reassembled_wall_time": float(ack["reassembled_wall_time"]),
                    "gcs_received_wall_time": float(ack["gcs_received_wall_time"]),
                    "persisted_wall_time": float(ack["persisted_wall_time"]),
                    "validated_wall_time": float(ack["validated_wall_time"]),
                    "ack_sent_wall_time": float(ack["ack_sent_wall_time"]),
                    "first_send_wall_time": first_attempt_start,
                    "successful_send_wall_time": attempt_start,
                    "successful_send_monotonic": attempt_monotonic,
                    "first_send_monotonic": first_attempt_monotonic,
                    "chunk_sent_wall_times": chunk_send_times,
                    "packet_created_wall_time": first["created_time"],
                    "packet_expires_wall_time": first["expires_time"],
                    "clock_synchronized": self.clock_synchronized,
                    "ack_age_s": time.time() - (float(ack["ack_sent_wall_time"])
                                                - (self.clock_evidence.offset_s
                                                   if self.clock_evidence else 0.0)),
                    "sender_correlated_wall_time": time.time(),
                    "sender_correlated_monotonic": time.monotonic(),
                    "ack_roundtrip_monotonic_s": time.monotonic() - attempt_monotonic,
                    "source_addr": list(addr),
                    "states": list(self.states) + [RECEIVED_BY_GCS, ACK_CORRELATED],
                    "endpoint_class": self.endpoint_class,
                    "endpoint": "%s:%d" % (self.host, self.port),
                }
                self.states.extend([RECEIVED_BY_GCS, ACK_CORRELATED])
                return self._finalize_result(correlated)
            if attempt < self.retries and self.backoff_s:
                time.sleep(self.backoff_s)
        return self._finalize_result({"status": "RETRY_EXHAUSTED", "packet_id": pid,
                                      "transfer_id": pid, "event_id": event_id,
                                      "observation_id": observation_id,
                                      "observation_provenance_sha256": frames[0]["observation_provenance_sha256"],
                                      "transfer_fingerprint": frames[0]["transfer_fingerprint"],
                                      "chunk_manifest_sha256": frames[0]["chunk_manifest_sha256"],
                                      "attempts": self.retries, "states": list(self.states),
                                      "endpoint_class": self.endpoint_class,
                                      "endpoint": "%s:%d" % (self.host, self.port)})

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.sock.close()
        self._frame_cache.clear()
