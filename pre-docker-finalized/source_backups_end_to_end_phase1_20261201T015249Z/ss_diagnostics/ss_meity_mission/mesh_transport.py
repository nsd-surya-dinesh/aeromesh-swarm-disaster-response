#!/usr/bin/env python3
"""SS-owned mesh routing/forwarding model (SIMULATOR_MODEL only).

Live positions are supplied by the caller in ENU metres. Every hop is checked
against 100 m. No physical radio or runtime delivery is claimed.
"""
from __future__ import annotations

import base64
import hashlib
import heapq
import math
import time

from transfer_protocol import SCHEMA, payload_digest, sha256_bytes

MAX_HOP_M = 100.0
SIMULATOR_MODEL = "SIMULATOR_MODEL"
MODEL_DELIVERED = "MODEL_DELIVERED"


def packet_digest(packet: dict) -> str:
    return payload_digest(packet)


class MeshTransport:
    def __init__(self, nodes: dict, roles: dict | None = None, ber: float = 0.0,
                 seed: int = 1, max_hop_m: float = MAX_HOP_M,
                 clock=None, clock_source: str = "WALL_TIME",
                 route_max_age_s: float = 5.0):
        self.nodes = {k: (float(v[0]), float(v[1])) for k, v in nodes.items()}
        if any(not all(math.isfinite(c) for c in p) for p in self.nodes.values()):
            raise ValueError("node coordinates must be finite")
        self.roles = dict(roles or {})
        self.ber = self._probability(ber)
        self.seed = int(seed)
        self.max_hop_m = min(MAX_HOP_M, float(max_hop_m))
        if not math.isfinite(self.max_hop_m) or self.max_hop_m <= 0:
            raise ValueError("max_hop_m must be finite and positive")
        self.clock = clock or time.time
        self.clock_source = clock_source
        self.route_max_age_s = float(route_max_age_s)
        self.topology_version = 0
        self.disturbance_version = 0
        self.link_drop_probabilities = {}
        self.link_stats = {}
        self.seen: dict[str, str] = {}
        self.trace = []
        self.failed = set()
        self._roles_before_failure = {}
        self._last_clock_value = None
        self.counters = {"logical_packets_attempted": 0,
                         "logical_packets_delivered": 0,
                         "duplicate_chunks": 0, "expired_packets": 0,
                         "retry_attempts": 0, "terminal_failures": 0}
        self._attempted_packet_ids = set()
        self._delivered_packet_ids = set()

    @staticmethod
    def _probability(value):
        value = float(value)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("probability must be finite and in [0,1]")
        return value

    def _now(self):
        value = float(self.clock())
        if not math.isfinite(value):
            raise ValueError("clock returned non-finite value")
        if self._last_clock_value is not None and value < self._last_clock_value:
            raise ValueError("clock regression")
        self._last_clock_value = value
        return value

    def distance(self, a: str, b: str) -> float | None:
        if a not in self.nodes or b not in self.nodes:
            return None
        return math.hypot(self.nodes[a][0] - self.nodes[b][0],
                          self.nodes[a][1] - self.nodes[b][1])

    def route(self, src: str, dst: str) -> tuple[list[str], list[float]] | None:
        if src not in self.nodes or dst not in self.nodes or src in self.failed:
            return None
        dist = {src: 0.0}
        prev = {}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist.get(u, float("inf")):
                continue
            if u == dst:
                break
            for v in self.nodes:
                if v == u or v in self.failed:
                    continue
                hop = self.distance(u, v)
                if hop is None or hop > self.max_hop_m:
                    continue
                nd = d + hop
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if dst not in dist:
            return None
        path, dists = [dst], []
        while path[-1] != src:
            u = prev.get(path[-1])
            if u is None:
                return None
            dists.append(self.distance(u, path[-1]))
            path.append(u)
        path.reverse()
        dists.reverse()
        return path, dists

    def make_route_token(self, src, dst):
        routed = self.route(src, dst)
        if not routed:
            return None
        path, distances = routed
        return {"topology_version": self.topology_version,
                "computed_at": self._now(), "path": list(path),
                "distances_m": list(distances),
                "clock_source": self.clock_source,
                "classification": SIMULATOR_MODEL}

    def set_link_disturbance(self, sender, receiver, probability, source,
                             timestamp=None, measured_quality=None):
        probability = self._probability(probability)
        if not isinstance(source, str) or not source:
            raise ValueError("disturbance source is required")
        key = (sender, receiver)
        self.link_drop_probabilities[key] = probability
        self.disturbance_version += 1
        self.link_stats[key] = {"attempts": 0, "successes": 0, "drops": 0,
                                "last_attempt_at": None, "last_outcome": "UNKNOWN",
                                "source": source, "timestamp": timestamp,
                                "measured_link_quality": measured_quality,
                                "modeled_drop_probability": probability,
                                "measurement_class": SIMULATOR_MODEL}

    def _record_link(self, sender, receiver, dropped, now):
        key = (sender, receiver)
        stats = self.link_stats.setdefault(key, {
            "attempts": 0, "successes": 0, "drops": 0,
            "last_attempt_at": None, "last_outcome": "UNKNOWN",
            "source": "GLOBAL_MODEL", "timestamp": None,
            "measured_link_quality": None,
            "modeled_drop_probability": self.ber,
            "measurement_class": SIMULATOR_MODEL})
        stats["attempts"] += 1
        stats["drops" if dropped else "successes"] += 1
        stats["last_attempt_at"] = now
        stats["last_outcome"] = "DROP" if dropped else "SUCCESS"

    @staticmethod
    def _dedupe_key(packet: dict):
        return packet.get("chunk_id") or packet.get("packet_id") or packet.get("id")

    @staticmethod
    def _validate_frame(packet: dict, now: float):
        pid = packet.get("packet_id") or packet.get("id")
        if not pid:
            return None, None, "INVALID_FRAME"
        if packet.get("schema") != SCHEMA:
            fingerprint = payload_digest(packet.get("payload", packet))
            return pid, fingerprint, None
        try:
            idx = int(packet["chunk_index"])
            count = int(packet["chunk_count"])
            chunk = base64.b64decode(packet["image_chunk_b64"], validate=True)
            created = float(packet["created_time"])
            expires = float(packet["expires_time"])
        except Exception:
            return pid, None, "INVALID_FRAME"
        if idx < 0 or count <= 0 or idx >= count:
            return pid, None, "INVALID_FRAME"
        if packet.get("transfer_id") != pid:
            return pid, None, "INVALID_FRAME"
        if packet.get("chunk_id") != "%s:chunk:%d" % (pid, idx):
            return pid, None, "INVALID_FRAME"
        if sha256_bytes(chunk) != packet.get("chunk_sha256"):
            return pid, None, "CORRUPT_CHUNK"
        if not math.isfinite(created) or not math.isfinite(expires) or expires <= created:
            return pid, None, "INVALID_FRAME"
        if now >= expires:
            return pid, None, "EXPIRED"
        metadata = packet.get("metadata")
        if not isinstance(metadata, dict):
            return pid, None, "INVALID_METADATA"
        observation_id = packet.get("observation_id")
        if (observation_id is not None
                and (metadata.get("observation_id") != observation_id
                     or ("event_id" in metadata
                         and metadata.get("event_id") != observation_id))):
            return pid, None, "OBSERVATION_IDENTITY_MISMATCH"
        if payload_digest(metadata) != packet.get("payload_sha256"):
            return pid, None, "CORRUPT_PAYLOAD"
        fingerprint = "%s|%s|%s|%s|%s" % (
            packet.get("transfer_id"), pid, packet.get("chunk_id"),
            packet.get("chunk_sha256"), observation_id)
        return pid, fingerprint, None

    def _ber_decision(self, link_key, attempt=1, probability=None):
        probability = self.ber if probability is None else self._probability(probability)
        material = "%s|%s|%d|%d" % (link_key, self.seed, attempt, self.max_hop_m)
        value = int(hashlib.sha256(material.encode()).hexdigest()[:16], 16) / 2 ** 64
        return value, value < probability

    def send(self, packet: dict, src: str, dst: str = "GCS", attempt: int = 1,
             route_token: dict | None = None) -> dict:
        try:
            now = self._now()
        except ValueError:
            return {"status": "CLOCK_REGRESSION", "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        if packet.get("schema") == SCHEMA and packet.get("clock_source") != self.clock_source:
            return {"status": "CLOCK_DOMAIN_MISMATCH",
                    "expected": self.clock_source,
                    "actual": packet.get("clock_source"),
                    "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        pid, fingerprint, error = self._validate_frame(packet, now)
        if pid and pid not in self._attempted_packet_ids:
            self._attempted_packet_ids.add(pid)
            self.counters["logical_packets_attempted"] += 1
        if error:
            if error == "EXPIRED":
                self.counters["expired_packets"] += 1
            return {"status": error, "packet_id": pid,
                    "chunk_id": packet.get("chunk_id"),
                    "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        key = self._dedupe_key(packet)
        if key in self.seen:
            if self.seen[key] == fingerprint:
                self.counters["duplicate_chunks"] += 1
                return {"status": "DUPLICATE", "packet_id": pid,
                        "chunk_id": packet.get("chunk_id"),
                        "classification": SIMULATOR_MODEL,
                        "runtime_forwarding_verified": False}
            return {"status": "CONFLICT", "packet_id": pid,
                    "chunk_id": packet.get("chunk_id"),
                    "reason": "chunk_identity_content_mismatch",
                    "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        routed = self.route(src, dst)
        if not routed:
            return {"status": "NO_ROUTE", "packet_id": pid,
                    "chunk_id": packet.get("chunk_id"),
                    "max_hop_m": self.max_hop_m,
                    "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        path, dists = routed
        if route_token is not None:
            try:
                computed_at = float(route_token["computed_at"])
                token_version = int(route_token["topology_version"])
                token_path = list(route_token["path"])
                token_distances = [float(v) for v in route_token["distances_m"]]
            except (KeyError, TypeError, ValueError):
                return {"status": "STALE_ROUTE", "reason": "malformed_route_token",
                        "classification": SIMULATOR_MODEL,
                        "runtime_forwarding_verified": False}
            if (token_version != self.topology_version or token_path != path
                    or token_distances != dists
                    or route_token.get("clock_source") != self.clock_source
                    or not math.isfinite(computed_at)
                    or now - computed_at > self.route_max_age_s):
                return {"status": "STALE_ROUTE", "reason": "version_path_age_or_clock",
                        "classification": SIMULATOR_MODEL,
                        "runtime_forwarding_verified": False}
        if any(d > self.max_hop_m for d in dists):
            return {"status": "HOP_TOO_FAR", "packet_id": pid,
                    "hops_m": dists, "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}

        link_decisions = []
        for sender, receiver in zip(path, path[1:]):
            probability = self.link_drop_probabilities.get((sender, receiver), self.ber)
            value, dropped = self._ber_decision(
                "%s|%s|%s" % (key, sender, receiver), attempt,
                probability=probability)
            self._record_link(sender, receiver, dropped, now)
            link_decisions.append({"sender": sender, "receiver": receiver,
                                   "draw": value, "dropped": dropped,
                                   "modeled_drop_probability": probability,
                                   "disturbance_version": self.disturbance_version,
                                   "seed": self.seed, "attempt": attempt})
            if dropped:
                return {"status": "LINK_DROP", "packet_id": pid,
                        "chunk_id": packet.get("chunk_id"),
                        "failed_link": {"sender": sender, "receiver": receiver},
                        "link_decisions": link_decisions,
                        "ber_semantics": "PACKET_DROP_PROBABILITY_NOT_MEASURED_BER",
                        "hops_m": dists, "path": path,
                        "classification": SIMULATOR_MODEL,
                        "runtime_forwarding_verified": False}

        route_id = hashlib.sha256(("%s|%s|%d" % (pid, ">".join(path),
                                                self.topology_version)).encode()).hexdigest()[:16]
        hop_events = []
        try:
            hop_times = [self._now() for _ in range(3 * len(dists))]
        except ValueError:
            return {"status": "CLOCK_REGRESSION", "classification": SIMULATOR_MODEL,
                    "runtime_forwarding_verified": False}
        for hop_index, (sender, receiver, hop_m) in enumerate(zip(path, path[1:], dists)):
            sent_at, received_at, forwarded_at = hop_times[3 * hop_index:3 * hop_index + 3]
            event_id = hashlib.sha256(("%s|%s|%d|%s|%s|%s" %
                                       (pid, key, hop_index, sender, receiver,
                                        forwarded_at)).encode()).hexdigest()[:24]
            event = {"hop_event_id": event_id, "route_id": route_id,
                     "hop_index": hop_index, "packet_id": pid,
                     "transfer_id": packet.get("transfer_id"),
                     "chunk_id": packet.get("chunk_id"),
                     "observation_id": packet.get("observation_id"),
                     "sender": sender, "receiver": receiver,
                     "hop_distance_m": hop_m, "sent_at": sent_at,
                     "received_at": received_at, "forwarded_at": forwarded_at,
                     "clock_source": self.clock_source,
                     "measurement_class": SIMULATOR_MODEL,
                     "status": "FORWARDED", "label": SIMULATOR_MODEL}
            hop_events.append(event)
            self.trace.append(event)
        self.seen[key] = fingerprint
        if pid not in self._delivered_packet_ids:
            self._delivered_packet_ids.add(pid)
            self.counters["logical_packets_delivered"] += 1
        out = dict(packet)
        out["hops"] = path
        out["hop_distances_m"] = dists
        out["hop_events"] = hop_events
        out["payload_sha256"] = packet.get("payload_sha256") or payload_digest(packet.get("payload", packet))
        out["transmitted_wall"] = now
        out["label"] = SIMULATOR_MODEL
        return {"status": MODEL_DELIVERED, "packet_id": pid,
                "chunk_id": packet.get("chunk_id"), "path": path,
                "hops_m": dists, "hop_events": hop_events,
                "link_decisions": link_decisions, "route_id": route_id,
                "classification": SIMULATOR_MODEL,
                "runtime_forwarding_verified": False, "packet": out}

    def send_with_retry(self, packet: dict, src: str, dst: str = "GCS",
                        max_retries: int = 3, backoff_s: float = 0.0) -> dict:
        if max_retries < 1 or backoff_s < 0:
            raise ValueError("invalid retry/backoff")
        result = None
        for attempt in range(1, max_retries + 1):
            result = self.send(packet, src, dst, attempt=attempt)
            if result.get("status") != "LINK_DROP":
                result["attempts"] = attempt
                return result
            if attempt < max_retries and backoff_s:
                time.sleep(backoff_s)
        result["attempts"] = max_retries
        result["last_failure"] = {k: v for k, v in result.items() if k != "packet"}
        result["status"] = "RETRY_EXHAUSTED"
        self.counters["retry_attempts"] += max(0, max_retries - 1)
        self.counters["terminal_failures"] += 1
        return result

    def fail_node(self, node: str):
        if node not in self.nodes or node == "GCS":
            raise ValueError("invalid UAV node")
        if node not in self.failed:
            self._roles_before_failure[node] = self.roles.get(node, "SURVEYOR")
        self.failed.add(node)
        self.roles[node] = "FAILED"
        self.topology_version += 1

    def recover_node(self, node: str):
        if node not in self.nodes or node == "GCS":
            raise ValueError("invalid UAV node")
        self.failed.discard(node)
        self.roles[node] = self._roles_before_failure.pop(node, "SURVEYOR")
        self.topology_version += 1

    def set_role(self, node: str, role: str):
        if node not in self.nodes or node == "GCS" or node in self.failed:
            raise ValueError("invalid UAV role target")
        self.roles[node] = role
        self.topology_version += 1

    def update_topology(self, nodes: dict, roles: dict | None = None,
                        ber: float | None = None,
                        link_drop_probabilities: dict | None = None):
        nodes = {k: (float(v[0]), float(v[1])) for k, v in nodes.items()}
        if any(not all(math.isfinite(c) for c in p) for p in nodes.values()):
            raise ValueError("node coordinates must be finite")
        self.nodes = nodes
        if roles is not None:
            self.roles = dict(roles)
        if ber is not None:
            self.ber = self._probability(ber)
        if link_drop_probabilities is not None:
            for key, value in link_drop_probabilities.items():
                if isinstance(key, str) and "->" in key:
                    sender, receiver = key.split("->", 1)
                else:
                    sender, receiver = key
                self.link_drop_probabilities[(sender, receiver)] = self._probability(value)
        self.failed.intersection_update(self.nodes)
        for node in list(self.roles):
            if node not in self.nodes:
                self.roles.pop(node, None)
        self.topology_version += 1

    def snapshot(self):
        return {"classification": SIMULATOR_MODEL,
                "runtime_forwarding_verified": False,
                "topology_version": self.topology_version,
                "disturbance_version": self.disturbance_version,
                "counters": dict(self.counters),
                "link_stats": {"%s->%s" % k: dict(v)
                               for k, v in self.link_stats.items()},
                "ber_semantics": "PACKET_DROP_PROBABILITY_NOT_MEASURED_BER"}
