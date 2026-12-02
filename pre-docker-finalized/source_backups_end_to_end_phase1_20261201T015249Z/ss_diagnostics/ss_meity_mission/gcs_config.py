#!/usr/bin/env python3
"""Validated SS GCS configuration, trust policy and clock-evidence loading."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from clock_sync import ClockSyncEvidence
from delivery_evidence import CONTAINER_TESTED, LOCALHOST_TESTED

TRUST_MODES = ("VPN", "MTLS_PROXY", "SSH_TUNNEL", "APPROVED_PRIVATE_NETWORK")
EXTERNAL_ENDPOINT_PENDING = "EXTERNAL_ENDPOINT_PENDING"
EVIDENCE_CLASSES = (LOCALHOST_TESTED, CONTAINER_TESTED, EXTERNAL_ENDPOINT_PENDING)


def _finite(value: Any, name: str) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be numeric" % name)
    if not math.isfinite(value):
        raise ValueError("%s must be finite" % name)
    return value


def _bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("1", "true", "yes", "on"):
        return True
    if isinstance(value, str) and value.lower() in ("0", "false", "no", "off"):
        return False
    raise ValueError("%s must be a boolean" % name)


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_host(host: str) -> str:
    if not isinstance(host, str) or not host or host != host.strip():
        raise ValueError("GCS host is required")
    if any(token in host for token in ("@", "/", "\\", "?", "#")):
        raise ValueError("GCS host must not contain credentials, path or URL syntax")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
        raise ValueError("invalid GCS hostname")
    if ".." in host or host.startswith(".") or host.endswith("."):
        raise ValueError("invalid GCS hostname")
    return host


def load_json_object(value: Any = None, path: Any = None) -> dict | None:
    if value:
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid JSON configuration") from exc
        else:
            raise ValueError("JSON configuration must be an object or string")
    elif path:
        try:
            parsed = json.loads(Path(str(path)).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("unable to read JSON configuration") from exc
    else:
        return None
    if not isinstance(parsed, dict):
        raise ValueError("JSON configuration must be an object")
    return parsed


@dataclass(frozen=True)
class TrustPolicy:
    mode: str
    policy_id: str
    approved_by: str
    evidence_ref: str
    verified_at: float
    expires_at: float
    max_age_s: float = 300.0
    ca_sha256: str | None = None
    server_cert_sha256: str | None = None

    def __post_init__(self):
        if self.mode not in TRUST_MODES:
            raise ValueError("unsupported trust policy mode")
        for name in ("policy_id", "approved_by", "evidence_ref"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError("%s is required" % name)
        _finite(self.verified_at, "verified_at")
        _finite(self.expires_at, "expires_at")
        _finite(self.max_age_s, "max_age_s")
        if self.expires_at <= self.verified_at or self.max_age_s <= 0:
            raise ValueError("invalid trust policy validity window")
        for name in ("ca_sha256", "server_cert_sha256"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str)
                                      or not re.fullmatch(r"[0-9a-fA-F]{64}", value)):
                raise ValueError("%s must be a SHA256 fingerprint" % name)
        if self.mode == "MTLS_PROXY" and not (self.ca_sha256 and self.server_cert_sha256):
            raise ValueError("MTLS_PROXY requires CA and server certificate fingerprints")

    @classmethod
    def fixture(cls, evidence_class: str = LOCALHOST_TESTED) -> "TrustPolicy":
        now = time.time()
        return cls(mode="APPROVED_PRIVATE_NETWORK",
                   policy_id="SS_%s_FIXTURE" % evidence_class,
                   approved_by="SS_OFFLINE_FIXTURE", evidence_ref="LOCAL_FIXTURE_POLICY",
                   verified_at=now, expires_at=now + 86400.0, max_age_s=86400.0)

    def validate(self, now: float | None = None) -> list[str]:
        now = time.time() if now is None else _finite(now, "now")
        errors = []
        if now - self.verified_at < -1.0:
            errors.append("TRUST_POLICY_FUTURE")
        if now - self.verified_at > self.max_age_s:
            errors.append("TRUST_POLICY_STALE")
        if now > self.expires_at:
            errors.append("TRUST_POLICY_EXPIRED")
        return errors

    def is_valid(self, now: float | None = None) -> bool:
        return not self.validate(now=now)

    def to_dict(self) -> dict:
        return {"mode": self.mode, "policy_id": self.policy_id,
                "approved_by": self.approved_by, "evidence_ref": self.evidence_ref,
                "verified_at": self.verified_at, "expires_at": self.expires_at,
                "max_age_s": self.max_age_s,
                "ca_sha256": self.ca_sha256,
                "server_cert_sha256": self.server_cert_sha256,
                "authentication": "EXTERNAL_TRUST_BOUNDARY",
                "application_tls_implemented": False}

    @classmethod
    def from_dict(cls, data: dict) -> "TrustPolicy":
        if not isinstance(data, dict):
            raise ValueError("trust policy must be an object")
        allowed = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in allowed})


@dataclass(frozen=True)
class GcsConfig:
    host: str
    port: int
    transport: str = "tcp"
    timeout_s: float = 3.0
    retries: int = 3
    backoff_s: float = 0.2
    chunk_bytes: int = 32768
    chunk_pacing_s: float = 0.0002
    ack_max_age_s: float = 5.0
    packet_ttl_s: float = 30.0
    destination_id: str = "LOCALHOST_FIXTURE"
    receiver_id: str | None = None
    trust_policy: TrustPolicy = field(default_factory=TrustPolicy.fixture)
    clock_evidence: ClockSyncEvidence | None = None
    evidence_journal: str | None = None
    evidence_class: str = LOCALHOST_TESTED
    allow_unsynchronized_external: bool = False
    receiver_evidence_journal: str | None = None
    receiver_image_dir: str | None = None
    anchor_trust_root_id: str | None = None
    anchor_attestation_path: str | None = None
    anchor_verifier: Callable | None = field(default=None, compare=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "host", validate_host(self.host))
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ValueError("invalid GCS port")
        if self.transport not in ("tcp", "udp"):
            raise ValueError("transport must be tcp or udp")
        for name in ("timeout_s", "backoff_s", "chunk_pacing_s", "ack_max_age_s",
                     "packet_ttl_s"):
            if _finite(getattr(self, name), name) < 0:
                raise ValueError("%s must be non-negative" % name)
        if self.timeout_s <= 0 or self.ack_max_age_s <= 0 or self.packet_ttl_s <= 0:
            raise ValueError("timeout/ACK age/TTL must be positive")
        if not isinstance(self.retries, int) or isinstance(self.retries, bool) or self.retries < 1:
            raise ValueError("retries must be a positive integer")
        if (not isinstance(self.chunk_bytes, int) or isinstance(self.chunk_bytes, bool)
                or not 1 <= self.chunk_bytes <= 32768):
            raise ValueError("chunk_bytes must be in [1,32768]")
        if not isinstance(self.destination_id, str) or not self.destination_id:
            raise ValueError("destination_id is required")
        if self.evidence_class not in EVIDENCE_CLASSES:
            raise ValueError("invalid evidence class")
        if not isinstance(self.trust_policy, TrustPolicy):
            raise ValueError("trust_policy must be a TrustPolicy")
        if self.clock_evidence is not None and not isinstance(self.clock_evidence, ClockSyncEvidence):
            raise ValueError("clock_evidence must be ClockSyncEvidence")
        if is_loopback_host(self.host):
            if self.evidence_class == CONTAINER_TESTED and self.trust_policy.policy_id == "SS_LOCALHOST_TESTED_FIXTURE":
                object.__setattr__(self, "trust_policy", TrustPolicy.fixture(CONTAINER_TESTED))
        else:
            if self.evidence_class != EXTERNAL_ENDPOINT_PENDING:
                raise ValueError("non-loopback endpoint requires EXTERNAL_ENDPOINT_PENDING class")
            if self.trust_policy.policy_id == "SS_LOCALHOST_TESTED_FIXTURE":
                raise ValueError("external endpoint requires explicit trust policy")
            if self.destination_id in ("", "LOCALHOST_FIXTURE"):
                raise ValueError("external endpoint requires explicit destination_id")
            if not self.receiver_id:
                raise ValueError("external endpoint requires explicit receiver_id")
            if not self.evidence_journal:
                raise ValueError("external endpoint requires evidence_journal")
            if self.clock_evidence is None and not self.allow_unsynchronized_external:
                raise ValueError("external endpoint requires measured clock_evidence")

    @property
    def endpoint_class(self) -> str:
        return "LOCALHOST_GCS" if is_loopback_host(self.host) else "EXTERNAL_GCS"

    @property
    def config_hash(self) -> str:
        payload = {"host": self.host, "port": self.port, "transport": self.transport,
                   "timeout_s": self.timeout_s, "retries": self.retries,
                   "backoff_s": self.backoff_s, "chunk_bytes": self.chunk_bytes,
                   "chunk_pacing_s": self.chunk_pacing_s,
                   "ack_max_age_s": self.ack_max_age_s, "packet_ttl_s": self.packet_ttl_s,
                   "destination_id": self.destination_id, "receiver_id": self.receiver_id,
                   "trust_policy": self.trust_policy.to_dict(),
                   "clock_evidence": self.clock_evidence.to_dict() if self.clock_evidence else None,
                   "evidence_class": self.evidence_class,
                   "allow_unsynchronized_external": self.allow_unsynchronized_external,
                   "receiver_evidence_journal": self.receiver_evidence_journal,
                   "receiver_image_dir": self.receiver_image_dir,
                   "anchor_trust_root_id": self.anchor_trust_root_id,
                   "anchor_attestation_path": self.anchor_attestation_path}
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()

    def validate(self, now: float | None = None) -> list[str]:
        errors = list(self.trust_policy.validate(now=now))
        if self.clock_evidence is not None:
            errors.extend(self.clock_evidence.validate(now=now))
        elif self.endpoint_class == "EXTERNAL_GCS" and not self.allow_unsynchronized_external:
            errors.append("CLOCK_EVIDENCE_MISSING")
        return errors

    def assert_ready(self, now: float | None = None):
        errors = self.validate(now=now)
        if errors:
            raise ValueError("GCS configuration not ready: %s" % ",".join(errors))

    @classmethod
    def from_env(cls, environ=None) -> "GcsConfig":
        env = os.environ if environ is None else environ
        host = env.get("SS_GCS_HOST")
        port = env.get("SS_GCS_PORT")
        if not host or not port:
            raise ValueError("SS_GCS_HOST and SS_GCS_PORT are required")
        trust_data = load_json_object(env.get("SS_GCS_TRUST_POLICY_JSON"),
                                      env.get("SS_GCS_TRUST_POLICY_PATH"))
        clock_data = load_json_object(env.get("SS_GCS_CLOCK_EVIDENCE_JSON"),
                                      env.get("SS_GCS_CLOCK_EVIDENCE_PATH"))
        default_class = LOCALHOST_TESTED if is_loopback_host(validate_host(host)) \
            else EXTERNAL_ENDPOINT_PENDING
        evidence_class = env.get("SS_GCS_EVIDENCE_CLASS", default_class)
        if is_loopback_host(validate_host(host)):
            trust = TrustPolicy.from_dict(trust_data) if trust_data else TrustPolicy.fixture(evidence_class)
        else:
            if not trust_data:
                raise ValueError("external endpoint requires SS_GCS_TRUST_POLICY_JSON/PATH")
            trust = TrustPolicy.from_dict(trust_data)
        config = cls(
            host=host, port=int(port), transport=env.get("SS_GCS_TRANSPORT", "tcp"),
            timeout_s=float(env.get("SS_GCS_TIMEOUT_S", "3")),
            retries=int(env.get("SS_GCS_RETRIES", "3")),
            backoff_s=float(env.get("SS_GCS_BACKOFF_S", "0.2")),
            chunk_bytes=int(env.get("SS_GCS_CHUNK_BYTES", "32768")),
            chunk_pacing_s=float(env.get("SS_GCS_CHUNK_PACING_S", "0.0002")),
            ack_max_age_s=float(env.get("SS_GCS_ACK_MAX_AGE_S", "5")),
            packet_ttl_s=float(env.get("SS_GCS_PACKET_TTL_S", "30")),
            destination_id=env.get("SS_GCS_DESTINATION_ID", "LOCALHOST_FIXTURE"),
            receiver_id=env.get("SS_GCS_RECEIVER_ID"),
            trust_policy=trust,
            clock_evidence=ClockSyncEvidence.from_dict(clock_data) if clock_data else None,
            evidence_journal=env.get("SS_GCS_EVIDENCE_JOURNAL"),
            evidence_class=evidence_class,
            allow_unsynchronized_external=_bool(
                env.get("SS_GCS_ALLOW_UNSYNCHRONIZED_EXTERNAL", "false"),
                "SS_GCS_ALLOW_UNSYNCHRONIZED_EXTERNAL"),
            receiver_evidence_journal=env.get("SS_GCS_RECEIVER_EVIDENCE_JOURNAL"),
            receiver_image_dir=env.get("SS_GCS_RECEIVER_IMAGE_DIR"),
            anchor_trust_root_id=env.get("SS_GCS_ANCHOR_TRUST_ROOT_ID"),
            anchor_attestation_path=env.get("SS_GCS_ANCHOR_ATTESTATION_PATH"))
        config.assert_ready()
        return config


def resolve_gcs_config(cli_host=None, cli_port=None, cli_transport=None,
                       cli_timeout=None, cli_retries=None, environ=None,
                       trust_policy: TrustPolicy | None = None,
                       clock_evidence: ClockSyncEvidence | None = None,
                       destination_id=None, receiver_id=None,
                       evidence_journal=None, evidence_class=None,
                       receiver_evidence_journal=None, receiver_image_dir=None,
                       anchor_trust_root_id=None, anchor_attestation_path=None,
                       anchor_verifier: Callable | None = None) -> GcsConfig | None:
    """Resolve CLI or SS_GCS_* without silently substituting an endpoint."""
    env = os.environ if environ is None else environ
    cli_endpoint = cli_host is not None or cli_port is not None
    if cli_endpoint:
        if not cli_host or cli_port is None:
            raise ValueError("both --gcs-host and --gcs-port are required")
        host, port = cli_host, int(cli_port)
        transport = cli_transport or env.get("SS_GCS_TRANSPORT", "tcp")
        timeout = float(cli_timeout if cli_timeout is not None else env.get("SS_GCS_TIMEOUT_S", "3"))
        retries = int(cli_retries if cli_retries is not None else env.get("SS_GCS_RETRIES", "3"))
        trust_data = load_json_object(env.get("SS_GCS_TRUST_POLICY_JSON"),
                                      env.get("SS_GCS_TRUST_POLICY_PATH"))
        clock_data = load_json_object(env.get("SS_GCS_CLOCK_EVIDENCE_JSON"),
                                      env.get("SS_GCS_CLOCK_EVIDENCE_PATH"))
        trust = trust_policy or (TrustPolicy.from_dict(trust_data) if trust_data else None)
        clock = clock_evidence or (ClockSyncEvidence.from_dict(clock_data) if clock_data else None)
        config = GcsConfig(
            host=host, port=port, transport=transport, timeout_s=timeout, retries=retries,
            destination_id=destination_id or env.get("SS_GCS_DESTINATION_ID", "LOCALHOST_FIXTURE"),
            receiver_id=receiver_id or env.get("SS_GCS_RECEIVER_ID"),
            trust_policy=trust or TrustPolicy.fixture(),
            clock_evidence=clock,
            evidence_journal=evidence_journal or env.get("SS_GCS_EVIDENCE_JOURNAL"),
            evidence_class=evidence_class or env.get(
                "SS_GCS_EVIDENCE_CLASS",
                LOCALHOST_TESTED if is_loopback_host(validate_host(host))
                else EXTERNAL_ENDPOINT_PENDING),
            receiver_evidence_journal=receiver_evidence_journal or env.get(
                "SS_GCS_RECEIVER_EVIDENCE_JOURNAL"),
            receiver_image_dir=receiver_image_dir or env.get("SS_GCS_RECEIVER_IMAGE_DIR"),
            anchor_trust_root_id=anchor_trust_root_id or env.get("SS_GCS_ANCHOR_TRUST_ROOT_ID"),
            anchor_attestation_path=anchor_attestation_path or env.get(
                "SS_GCS_ANCHOR_ATTESTATION_PATH"),
            anchor_verifier=anchor_verifier)
    else:
        if not env.get("SS_GCS_HOST") and not env.get("SS_GCS_PORT"):
            return None
        config = GcsConfig.from_env(env)
        if (trust_policy is not None or clock_evidence is not None or destination_id is not None
                or receiver_id is not None or evidence_journal is not None
                or evidence_class is not None or receiver_evidence_journal is not None
                or receiver_image_dir is not None or anchor_trust_root_id is not None
                or anchor_attestation_path is not None or anchor_verifier is not None):
            # Explicit function inputs override environment-derived policy/evidence.
            data = config.__dict__.copy()
            data.update({"trust_policy": trust_policy or config.trust_policy,
                         "clock_evidence": clock_evidence or config.clock_evidence,
                         "destination_id": destination_id or config.destination_id,
                         "receiver_id": receiver_id or config.receiver_id,
                         "evidence_journal": evidence_journal or config.evidence_journal,
                         "evidence_class": evidence_class or config.evidence_class,
                         "receiver_evidence_journal": receiver_evidence_journal or config.receiver_evidence_journal,
                         "receiver_image_dir": receiver_image_dir or config.receiver_image_dir,
                         "anchor_trust_root_id": anchor_trust_root_id or config.anchor_trust_root_id,
                         "anchor_attestation_path": anchor_attestation_path or config.anchor_attestation_path,
                         "anchor_verifier": anchor_verifier or config.anchor_verifier})
            config = GcsConfig(**data)
    config.assert_ready()
    return config
