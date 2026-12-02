#!/usr/bin/env python3
"""SS-owned clock-synchronization evidence and four-timestamp probe codec.

This module performs no network I/O and does not claim synchronization. It
validates measured evidence and preserves raw timestamp provenance.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CLOCK_PROBE_SCHEMA = "SS_CLOCK_PROBE_V1"
DEFAULT_MAX_AGE_S = 300.0
DEFAULT_MAX_UNCERTAINTY_S = 0.1
DEFAULT_MAX_CLOCK_STEP_S = 0.05


def _finite(value: Any, name: str) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be numeric" % name)
    if not math.isfinite(value):
        raise ValueError("%s must be finite" % name)
    return value


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class ClockSyncEvidence:
    method: str
    clock_domain: str
    source: str
    measured_at: float
    offset_s: float
    uncertainty_s: float
    evidence_ref: str
    verifier: str
    sample_count: int = 0
    min_rtt_s: float | None = None
    median_rtt_s: float | None = None
    max_rtt_s: float | None = None
    min_one_way_s: float | None = None
    max_clock_step_s: float = DEFAULT_MAX_CLOCK_STEP_S
    uav_resolution_s: float = 0.0
    gcs_resolution_s: float = 0.0
    max_age_s: float = DEFAULT_MAX_AGE_S
    max_uncertainty_s: float = DEFAULT_MAX_UNCERTAINTY_S
    raw_samples_sha256: str | None = None
    clock_step_events: list[dict] = field(default_factory=list)

    def __post_init__(self):
        if self.method not in ("NTP", "PTP", "FOUR_TIMESTAMP"):
            raise ValueError("unsupported clock synchronization method")
        if self.clock_domain != "WALL_TIME":
            raise ValueError("cross-host clock evidence must use WALL_TIME")
        for name in ("source", "evidence_ref", "verifier"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError("%s is required" % name)
        for name in ("measured_at", "offset_s", "uncertainty_s", "max_clock_step_s",
                     "uav_resolution_s", "gcs_resolution_s", "max_age_s",
                     "max_uncertainty_s"):
            _finite(getattr(self, name), name)
        if self.uncertainty_s < 0 or self.uncertainty_s > self.max_uncertainty_s:
            raise ValueError("clock uncertainty exceeds policy")
        if self.max_age_s <= 0 or self.max_clock_step_s < 0:
            raise ValueError("invalid clock policy")
        if min(self.uav_resolution_s, self.gcs_resolution_s) < 0:
            raise ValueError("timestamp resolutions must be non-negative")
        if not isinstance(self.sample_count, int) or isinstance(self.sample_count, bool):
            raise ValueError("sample_count must be an integer")
        if self.raw_samples_sha256 is not None and (
                not isinstance(self.raw_samples_sha256, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", self.raw_samples_sha256)):
            raise ValueError("raw_samples_sha256 must be a SHA256 fingerprint")
        if not isinstance(self.clock_step_events, list):
            raise ValueError("clock_step_events must be a list")
        for event in self.clock_step_events:
            if not isinstance(event, dict):
                raise ValueError("clock step event must be an object")
            step = _finite(event.get("step_s"), "clock step")
            _finite(event.get("at_wall_time"), "clock step time")
            if not isinstance(event.get("evidence_ref"), str) or not event["evidence_ref"]:
                raise ValueError("clock step evidence_ref is required")
            if abs(step) > self.max_clock_step_s:
                raise ValueError("clock step exceeds policy")
        if self.method == "FOUR_TIMESTAMP" and self.sample_count < 100:
            raise ValueError("four-timestamp evidence requires at least 100 samples")
        for name in ("min_rtt_s", "median_rtt_s", "max_rtt_s", "min_one_way_s"):
            value = getattr(self, name)
            if value is not None and _finite(value, name) < 0:
                raise ValueError("%s must be non-negative" % name)

    @property
    def evidence_id(self) -> str:
        return hashlib.sha256(canonical_json(asdict(self))).hexdigest()

    def validate(self, now: float | None = None) -> list[str]:
        import time
        now = time.time() if now is None else _finite(now, "now")
        errors = []
        age = now - self.measured_at
        if age < -1.0:
            errors.append("CLOCK_EVIDENCE_FUTURE")
        elif age > self.max_age_s:
            errors.append("CLOCK_EVIDENCE_STALE")
        if self.uncertainty_s > self.max_uncertainty_s:
            errors.append("CLOCK_UNCERTAINTY_EXCESSIVE")
        if self.method == "FOUR_TIMESTAMP":
            if self.sample_count < 100:
                errors.append("CLOCK_SAMPLE_COUNT_INSUFFICIENT")
            if self.min_rtt_s is None or self.min_one_way_s is None:
                errors.append("CLOCK_RTT_EVIDENCE_MISSING")
            if not self.raw_samples_sha256:
                errors.append("CLOCK_RAW_SAMPLES_HASH_MISSING")
        return errors

    def is_valid(self, now: float | None = None) -> bool:
        return not self.validate(now=now)

    def latency_uncertainty_s(self) -> float:
        return math.sqrt(self.uav_resolution_s ** 2
                         + self.gcs_resolution_s ** 2
                         + self.uncertainty_s ** 2)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["evidence_id"] = self.evidence_id
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "ClockSyncEvidence":
        if not isinstance(data, dict):
            raise ValueError("clock evidence must be an object")
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in allowed})


def make_clock_probe_request(nonce: str, t1_wall: float, t1_monotonic: float) -> dict:
    if not isinstance(nonce, str) or not nonce:
        raise ValueError("clock probe nonce is required")
    return {"schema": CLOCK_PROBE_SCHEMA, "type": "REQUEST", "nonce": nonce,
            "t1_wall_time": _finite(t1_wall, "t1_wall_time"),
            "t1_monotonic": _finite(t1_monotonic, "t1_monotonic")}


def make_clock_probe_response(request: dict, t2_wall: float, t3_wall: float,
                              processing_monotonic_s: float) -> dict:
    if not isinstance(request, dict) or request.get("schema") != CLOCK_PROBE_SCHEMA:
        raise ValueError("invalid clock probe request")
    if request.get("type") != "REQUEST" or not request.get("nonce"):
        raise ValueError("invalid clock probe request type/nonce")
    return {"schema": CLOCK_PROBE_SCHEMA, "type": "RESPONSE",
            "nonce": request["nonce"], "t1_wall_time": request["t1_wall_time"],
            "t2_wall_time": _finite(t2_wall, "t2_wall_time"),
            "t3_wall_time": _finite(t3_wall, "t3_wall_time"),
            "processing_monotonic_s": _finite(processing_monotonic_s,
                                               "processing_monotonic_s")}


def calculate_four_timestamp_sample(request: dict, response: dict,
                                    t4_wall: float, t4_monotonic: float) -> dict:
    if not isinstance(response, dict) or response.get("schema") != CLOCK_PROBE_SCHEMA:
        raise ValueError("invalid clock probe response")
    if (response.get("type") != "RESPONSE"
            or response.get("nonce") != request.get("nonce")
            or response.get("t1_wall_time") != request.get("t1_wall_time")):
        raise ValueError("clock probe nonce/T1 mismatch")
    t1 = _finite(request["t1_wall_time"], "t1")
    t1m = _finite(request["t1_monotonic"], "t1m")
    t2 = _finite(response["t2_wall_time"], "t2")
    t3 = _finite(response["t3_wall_time"], "t3")
    t4 = _finite(t4_wall, "t4")
    t4m = _finite(t4_monotonic, "t4m")
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    rtt = t4m - t1m
    server_processing = t3 - t2
    one_way = (rtt - server_processing) / 2.0
    valid = (rtt >= 0 and server_processing >= 0 and one_way >= 0
             and t2 <= t3 and t1 <= t4)
    return {"nonce": request["nonce"], "t1_wall_time": t1,
            "t2_wall_time": t2, "t3_wall_time": t3,
            "t4_wall_time": t4, "offset_s": offset,
            "rtt_s": rtt, "one_way_s": one_way, "valid": valid}


def encode_clock_samples(samples: list[dict]) -> bytes:
    return b''.join((json.dumps(sample, sort_keys=True, separators=(",", ":")) + "\n").encode()
                    for sample in samples)


def persist_clock_evidence_bundle(samples: list[dict], evidence: ClockSyncEvidence,
                                  raw_path: str | Path, evidence_path: str | Path) -> dict:
    raw = encode_clock_samples(samples)
    digest = hashlib.sha256(raw).hexdigest()
    if evidence.raw_samples_sha256 != digest:
        raise ValueError("clock evidence raw-sample hash mismatch")
    raw_file = Path(raw_path)
    evidence_file = Path(evidence_path)
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    evidence_file.parent.mkdir(parents=True, exist_ok=True)
    with raw_file.open("wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    with evidence_file.open("w") as handle:
        handle.write(json.dumps(evidence.to_dict(), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return {"raw_samples_sha256": digest, "sample_count": len(samples),
            "raw_path": str(raw_file), "evidence_path": str(evidence_file)}


def summarize_clock_samples(samples: list[dict], source: str, evidence_ref: str,
                            verifier: str, now: float | None = None,
                            min_samples: int = 100,
                            max_uncertainty_s: float = DEFAULT_MAX_UNCERTAINTY_S,
                            uav_resolution_s: float = 0.0,
                            gcs_resolution_s: float = 0.0) -> ClockSyncEvidence:
    valid = [s for s in samples if isinstance(s, dict) and s.get("valid") is True]
    if len(valid) < min_samples:
        raise ValueError("insufficient valid clock samples")
    offsets = sorted(float(s["offset_s"]) for s in valid)
    rtts = sorted(float(s["rtt_s"]) for s in valid)
    one_way = sorted(float(s["one_way_s"]) for s in valid)
    median = statistics.median(offsets)
    mad = statistics.median([abs(v - median) for v in offsets])
    scaled_mad = 1.4826 * mad
    uncertainty = max(one_way[0], 1.96 * scaled_mad,
                      uav_resolution_s, gcs_resolution_s)
    import time
    measured_at = now if now is not None else max(float(s["t4_wall_time"]) for s in valid)
    return ClockSyncEvidence(
        method="FOUR_TIMESTAMP", clock_domain="WALL_TIME", source=source,
        measured_at=_finite(measured_at, "measured_at"), offset_s=median,
        uncertainty_s=uncertainty, evidence_ref=evidence_ref, verifier=verifier,
        sample_count=len(valid), min_rtt_s=rtts[0],
        median_rtt_s=statistics.median(rtts), max_rtt_s=rtts[-1],
        min_one_way_s=one_way[0], uav_resolution_s=uav_resolution_s,
        gcs_resolution_s=gcs_resolution_s, max_uncertainty_s=max_uncertainty_s,
        raw_samples_sha256=hashlib.sha256(encode_clock_samples(samples)).hexdigest())
