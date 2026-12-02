#!/usr/bin/env python3
"""Tamper-evident delivery evidence and explicit verification-state promotion."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
from typing import Any

LOCALHOST_TESTED = "LOCALHOST_TESTED"
CONTAINER_TESTED = "CONTAINER_TESTED"
EXTERNAL_ENDPOINT_PENDING = "EXTERNAL_ENDPOINT_PENDING"
EXTERNAL_ENDPOINT_CONNECTED = "EXTERNAL_ENDPOINT_CONNECTED"
EXTERNAL_RECEIPT_VERIFIED = "EXTERNAL_RECEIPT_VERIFIED"
INDEPENDENTLY_VERIFIED = "INDEPENDENTLY_VERIFIED"
ANCHOR_ATTESTATION_SCHEMA = "SS_JOURNAL_ANCHOR_ATTESTATION_V1"
DELIVERY_STATES = (LOCALHOST_TESTED, CONTAINER_TESTED,
                   EXTERNAL_ENDPOINT_CONNECTED, EXTERNAL_RECEIPT_VERIFIED,
                   INDEPENDENTLY_VERIFIED)
ALLOWED_TRANSITIONS = {
    LOCALHOST_TESTED: set(),
    CONTAINER_TESTED: set(),
    EXTERNAL_ENDPOINT_CONNECTED: {EXTERNAL_RECEIPT_VERIFIED},
    EXTERNAL_RECEIPT_VERIFIED: {INDEPENDENTLY_VERIFIED},
    INDEPENDENTLY_VERIFIED: set(),
}


class EvidenceStateError(ValueError):
    pass


class EvidenceTamperError(ValueError):
    pass


def canonical_json(obj: Any) -> bytes:
    # Hash the same JSON value that is persisted: object keys become strings,
    # tuples become arrays and duplicate textual keys collapse on reload. This
    # keeps integer-keyed chunk maps stable when a journal is reopened.
    normalized = json.loads(json.dumps(obj, separators=(",", ":")))
    return json.dumps(normalized, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _anchor_payload(attestation: dict) -> dict:
    return {key: value for key, value in attestation.items()
            if key not in ("signature", "payload_sha256")}


def create_anchor_attestation(anchors: dict, trust_root_id: str, attestor_id: str,
                              issued_at: float, *, key: bytes | None = None,
                              signer=None) -> dict:
    """Create an anchor attestation only from externally supplied trust material.

    No key is generated or embedded. HMAC callers provide an approved secret;
    external signers provide a callback over the canonical payload bytes.
    """
    if not isinstance(anchors, dict) or not anchors:
        raise ValueError("journal anchors are required")
    if not isinstance(trust_root_id, str) or not trust_root_id:
        raise ValueError("trust_root_id is required")
    if not isinstance(attestor_id, str) or not attestor_id:
        raise ValueError("attestor_id is required")
    if not math.isfinite(float(issued_at)):
        raise ValueError("issued_at must be finite")
    attestation = {
        "schema": ANCHOR_ATTESTATION_SCHEMA,
        "trust_root_id": trust_root_id,
        "attestor_id": attestor_id,
        "issued_at": float(issued_at),
        "anchors": dict(anchors),
        "signature_alg": "HMAC_SHA256" if key is not None else "EXTERNAL_CALLBACK",
        "signature": None,
    }
    payload = canonical_json(_anchor_payload(attestation))
    if key is not None:
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("approved anchor key must be at least 32 bytes")
        attestation["signature"] = hmac.new(key, payload, hashlib.sha256).hexdigest()
    elif signer is not None:
        if not callable(signer):
            raise ValueError("anchor signer must be callable")
        signature = signer(payload)
        if isinstance(signature, bytes):
            signature = signature.hex()
        if not isinstance(signature, str) or not signature:
            raise ValueError("anchor signer returned no signature")
        attestation["signature"] = signature
    else:
        raise ValueError("external anchor trust material is required")
    attestation["payload_sha256"] = hashlib.sha256(payload).hexdigest()
    return attestation


def verify_anchor_attestation(attestation: dict, expected_anchors: dict,
                              expected_trust_root_id: str, *,
                              key: bytes | None = None,
                              verifier=None, now: float | None = None,
                              max_age_s: float = 300.0) -> dict:
    """Verify an externally anchored journal manifest without inventing trust."""
    import time
    now = time.time() if now is None else float(now)
    if not isinstance(attestation, dict):
        raise EvidenceStateError("anchor attestation missing")
    if attestation.get("schema") != ANCHOR_ATTESTATION_SCHEMA:
        raise EvidenceStateError("unsupported anchor attestation schema")
    if attestation.get("trust_root_id") != expected_trust_root_id:
        raise EvidenceStateError("anchor trust-root mismatch")
    if attestation.get("anchors") != expected_anchors:
        raise EvidenceStateError("anchor manifest mismatch")
    if not isinstance(attestation.get("attestor_id"), str) or not attestation["attestor_id"]:
        raise EvidenceStateError("anchor attestor missing")
    issued_at = float(attestation.get("issued_at"))
    if not math.isfinite(issued_at) or issued_at > now + 1.0 or now - issued_at > max_age_s:
        raise EvidenceStateError("anchor attestation stale/future")
    payload = canonical_json(_anchor_payload(attestation))
    payload_hash = hashlib.sha256(payload).hexdigest()
    if attestation.get("payload_sha256") != payload_hash:
        raise EvidenceStateError("anchor payload hash mismatch")
    signature = attestation.get("signature")
    algorithm = attestation.get("signature_alg")
    if algorithm == "HMAC_SHA256":
        if not isinstance(key, bytes) or len(key) < 32:
            raise EvidenceStateError("approved anchor key missing")
        expected = hmac.new(key, payload, hashlib.sha256).hexdigest()
        if not isinstance(signature, str) or not hmac.compare_digest(expected, signature):
            raise EvidenceStateError("anchor signature mismatch")
    elif algorithm == "EXTERNAL_CALLBACK":
        if not callable(verifier) or verifier(payload, attestation) is not True:
            raise EvidenceStateError("external anchor verifier rejected attestation")
    else:
        raise EvidenceStateError("unsupported anchor signature algorithm")
    return {"integrity": "CHAIN_CONSISTENT", "anchor_trust": "VERIFIED",
            "trust_root_id": expected_trust_root_id,
            "attestor_id": attestation["attestor_id"],
            "issued_at": issued_at, "payload_sha256": payload_hash,
            "anchors": dict(expected_anchors)}


def evidence_payload_hash(record: dict) -> str:
    payload = {k: v for k, v in record.items()
               if k not in ("evidence_payload_sha256", "evidence_state")}
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def transition_evidence_state(current: str, target: str) -> str:
    if current not in DELIVERY_STATES or target not in DELIVERY_STATES:
        raise EvidenceStateError("unknown delivery evidence state")
    if target not in ALLOWED_TRANSITIONS[current]:
        raise EvidenceStateError("illegal evidence state transition %s -> %s" %
                                 (current, target))
    return target


class TamperEvidentJournal:
    """Append-only SHA256 hash chain.

    The chain detects modification when the verified anchor is retained. It is
    tamper-evident, not a substitute for an external signature or trusted anchor.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self.chain_id = hashlib.sha256(str(self.path.resolve()).encode()).hexdigest()[:24]
        self.records: list[dict] = []
        self.integrity = "EMPTY"
        self._load()

    @staticmethod
    def _record_hash(record: dict) -> str:
        payload = {k: v for k, v in record.items() if k != "evidence_record_hash"}
        return hashlib.sha256(canonical_json(payload)).hexdigest()

    def _load(self):
        if not self.path.exists():
            return
        previous = None
        legacy = False
        for index, line in enumerate(self.path.read_text(errors="strict").splitlines(), 1):
            try:
                record = json.loads(line)
            except Exception as exc:
                raise EvidenceTamperError("invalid journal JSON at line %d" % index) from exc
            if not isinstance(record, dict):
                raise EvidenceTamperError("journal record is not an object")
            if "evidence_record_hash" not in record:
                legacy = True
                self.records.append(record)
                continue
            if legacy:
                raise EvidenceTamperError("chained record follows legacy record")
            if index == 1 and isinstance(record.get("evidence_chain_id"), str):
                self.chain_id = record["evidence_chain_id"]
            if record.get("evidence_seq") != index:
                raise EvidenceTamperError("journal sequence mismatch at line %d" % index)
            if record.get("evidence_prev_hash") != previous:
                raise EvidenceTamperError("journal previous-hash mismatch at line %d" % index)
            if record.get("evidence_chain_id") != self.chain_id:
                raise EvidenceTamperError("journal chain ID mismatch at line %d" % index)
            if self._record_hash(record) != record.get("evidence_record_hash"):
                raise EvidenceTamperError("journal record hash mismatch at line %d" % index)
            previous = record["evidence_record_hash"]
            self.records.append(record)
        self.integrity = "LEGACY_UNCHAINED" if legacy else "VERIFIED"

    def append(self, record: dict) -> dict:
        if not isinstance(record, dict):
            raise ValueError("journal record must be an object")
        if any(k in record for k in ("evidence_seq", "evidence_prev_hash",
                                     "evidence_record_hash", "evidence_chain_id")):
            raise ValueError("record contains reserved evidence-chain fields")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.integrity == "LEGACY_UNCHAINED":
            raise EvidenceTamperError("cannot extend legacy unchained journal")
        previous = self.records[-1]["evidence_record_hash"] if self.records else None
        chained = dict(record)
        chained.update({"evidence_chain_id": self.chain_id,
                        "evidence_seq": len(self.records) + 1,
                        "evidence_prev_hash": previous})
        chained["evidence_record_hash"] = self._record_hash(chained)
        with self.path.open("a") as handle:
            handle.write(json.dumps(chained, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.records.append(chained)
        self.integrity = "VERIFIED"
        return chained

    def verify(self, require_chain: bool = False) -> dict:
        journal = TamperEvidentJournal(str(self.path))
        if require_chain and journal.integrity != "VERIFIED":
            raise EvidenceTamperError("verified evidence chain required")
        return {"integrity": journal.integrity, "record_count": len(journal.records),
                "chain_id": self.chain_id,
                "anchor_hash": (journal.records[-1]["evidence_record_hash"]
                                if journal.records else None)}


def verify_journal_records(records: list[dict]) -> dict:
    """Verify an explicit in-memory hash chain; consistency is not authenticity."""
    if not isinstance(records, list) or not records:
        raise EvidenceTamperError("journal records missing")
    chain_id = records[0].get("evidence_chain_id")
    if not isinstance(chain_id, str) or not chain_id:
        raise EvidenceTamperError("journal chain ID missing")
    previous = None
    for index, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise EvidenceTamperError("journal record is not an object")
        if record.get("evidence_seq") != index:
            raise EvidenceTamperError("journal sequence mismatch at line %d" % index)
        if record.get("evidence_prev_hash") != previous:
            raise EvidenceTamperError("journal previous-hash mismatch at line %d" % index)
        if record.get("evidence_chain_id") != chain_id:
            raise EvidenceTamperError("journal chain ID mismatch at line %d" % index)
        if TamperEvidentJournal._record_hash(record) != record.get("evidence_record_hash"):
            raise EvidenceTamperError("journal record hash mismatch at line %d" % index)
        previous = record["evidence_record_hash"]
    return {"integrity": "CHAIN_CONSISTENT", "record_count": len(records),
            "chain_id": chain_id, "anchor_hash": previous,
            "anchor_trust": "UNVERIFIED"}


def _match(receiver: dict, sender: dict, key: str) -> bool:
    return receiver.get(key) == sender.get(key)


def verify_external_receipt(sender_result: dict, receiver_record: dict, *,
                            receiver_journal_records: list[dict] | None = None,
                            persisted_image: bytes | None = None,
                            chunk_bytes: int = 32768,
                            anchor_attestation: dict | None = None,
                            anchor_key: bytes | None = None,
                            anchor_verifier=None,
                            expected_trust_root_id: str | None = None,
                            evaluation_time: float | None = None,
                            ack_max_age_s: float = 5.0) -> dict:
    """Bind a sender ACK to an authenticated independent receiver receipt."""
    if sender_result.get("status") != "ACK_CORRELATED":
        raise EvidenceStateError("sender ACK is not correlated")
    if sender_result.get("endpoint_class") != "EXTERNAL_GCS":
        raise EvidenceStateError("external receipt verification requires external endpoint")
    if sender_result.get("evidence_state") != EXTERNAL_ENDPOINT_CONNECTED:
        raise EvidenceStateError("sender evidence is not external-connected")
    if sender_result.get("external_delivery_verified") is not False:
        raise EvidenceStateError("raw sender result cannot claim external verification")
    if not isinstance(receiver_record, dict):
        raise EvidenceStateError("receiver record missing")
    if not isinstance(receiver_journal_records, list) or not receiver_journal_records:
        raise EvidenceStateError("receiver journal records are required")
    journal = verify_journal_records(receiver_journal_records)
    record_hash = receiver_record.get("evidence_record_hash")
    if not isinstance(record_hash, str) or not record_hash:
        raise EvidenceStateError("receiver journal record hash missing")
    matches = [record for record in receiver_journal_records
               if record.get("evidence_record_hash") == record_hash]
    if len(matches) != 1 or matches[0] is not receiver_record:
        raise EvidenceStateError("receiver record is not bound to its journal")
    if receiver_record.get("evidence_chain_id") != journal["chain_id"]:
        raise EvidenceStateError("receiver journal chain mismatch")

    for key in ("observation_id", "event_id", "packet_id", "transfer_id",
                "observation_provenance_sha256"):
        if not sender_result.get(key) or receiver_record.get(key) != sender_result.get(key):
            raise EvidenceStateError("receiver provenance mismatch: %s" % key)
    if receiver_record.get("attempt_nonce") != sender_result.get("attempt_nonce"):
        raise EvidenceStateError("receiver nonce mismatch")
    if receiver_record.get("receiver_id") != sender_result.get("receiver_id"):
        raise EvidenceStateError("receiver identity mismatch")
    if receiver_record.get("destination_id") != sender_result.get("destination_id"):
        raise EvidenceStateError("receiver destination mismatch")
    if receiver_record.get("receiver_evidence_class") != EXTERNAL_ENDPOINT_PENDING:
        raise EvidenceStateError("receiver evidence is not external-pending")
    if receiver_record.get("evidence_state") != EXTERNAL_ENDPOINT_CONNECTED:
        raise EvidenceStateError("receiver evidence is not external-connected")
    if receiver_record.get("state") != "RECEIVED_BY_GCS":
        raise EvidenceStateError("receiver state mismatch")
    if (receiver_record.get("payload_valid") is not True
            or receiver_record.get("image_valid") is not True):
        raise EvidenceStateError("receiver record is not valid")
    if receiver_record.get("payload_sha256_computed") != sender_result.get("payload_sha256"):
        raise EvidenceStateError("receiver payload hash mismatch")
    if receiver_record.get("image_sha256_computed") != sender_result.get("image_sha256"):
        raise EvidenceStateError("receiver image hash mismatch")
    if receiver_record.get("chunk_count") != sender_result.get("chunks"):
        raise EvidenceStateError("receiver chunk count mismatch")
    sender_trust = sender_result.get("trust_policy")
    receiver_trust = receiver_record.get("trust_policy")
    if not isinstance(sender_trust, dict) or not isinstance(receiver_trust, dict):
        raise EvidenceStateError("receiver trust policy evidence missing")
    for key in ("mode", "policy_id", "approved_by", "evidence_ref", "verified_at",
                "expires_at", "max_age_s", "ca_sha256", "server_cert_sha256"):
        if sender_trust.get(key) != receiver_trust.get(key):
            raise EvidenceStateError("receiver trust policy mismatch: %s" % key)
    clock = sender_result.get("clock_evidence")
    if not isinstance(clock, dict) or receiver_record.get("clock_evidence_id") != clock.get("evidence_id"):
        raise EvidenceStateError("receiver clock provenance mismatch")

    if not isinstance(persisted_image, bytes):
        raise EvidenceStateError("persisted receiver image bytes are required")
    if hashlib.sha256(persisted_image).hexdigest() != receiver_record["image_sha256_computed"]:
        raise EvidenceStateError("persisted image SHA256 mismatch")
    if len(persisted_image) != receiver_record.get("image_bytes"):
        raise EvidenceStateError("persisted image length mismatch")
    metadata = receiver_record.get("metadata")
    if not isinstance(metadata, dict):
        raise EvidenceStateError("receiver metadata missing")
    if hashlib.sha256(canonical_json(metadata)).hexdigest() != receiver_record["payload_sha256_computed"]:
        raise EvidenceStateError("persisted metadata payload hash mismatch")
    if (not isinstance(chunk_bytes, int) or isinstance(chunk_bytes, bool)
            or not 1 <= chunk_bytes <= 32768):
        raise EvidenceStateError("invalid chunk size")
    expected_chunks = {
        str(index): hashlib.sha256(persisted_image[offset:offset + chunk_bytes]).hexdigest()
        for index, offset in enumerate(range(0, len(persisted_image), chunk_bytes))
    }
    if expected_chunks != receiver_record.get("chunk_hashes"):
        raise EvidenceStateError("receiver chunk manifest mismatch")

    ack = sender_result.get("ack")
    if not isinstance(ack, dict):
        raise EvidenceStateError("sender full ACK missing")
    if ack.get("ack_id") != receiver_record.get("packet_id"):
        raise EvidenceStateError("ACK packet identity mismatch")
    for key in ("transfer_id", "event_id", "observation_id",
                "receiver_id", "destination_id", "payload_sha256", "image_sha256"):
        receiver_key = key
        if key == "payload_sha256":
            receiver_key = "payload_sha256_computed"
        elif key == "image_sha256":
            receiver_key = "image_sha256_computed"
        if ack.get(key) != receiver_record.get(receiver_key):
            raise EvidenceStateError("ACK/receiver mismatch: %s" % key)
    if ack.get("receipt_evidence_hash") != receiver_record.get("evidence_record_hash"):
        raise EvidenceStateError("ACK receipt journal hash mismatch")
    if ack.get("receipt_nonce") != receiver_record.get("attempt_nonce"):
        raise EvidenceStateError("ACK original receipt nonce mismatch")
    for key in ("observation_provenance_sha256", "transfer_fingerprint",
                "chunk_manifest_sha256", "clock_evidence_id"):
        if ack.get(key) != receiver_record.get(key):
            raise EvidenceStateError("ACK provenance mismatch: %s" % key)
    if ack.get("chunk_count") != receiver_record.get("chunk_count"):
        raise EvidenceStateError("ACK chunk count mismatch")
    if ack.get("attempt_nonce") != sender_result.get("attempt_nonce"):
        raise EvidenceStateError("ACK nonce mismatch")
    if ack.get("state") != "RECEIVED_BY_GCS" or ack.get("image_valid") is not True:
        raise EvidenceStateError("ACK state/validity mismatch")
    if ack.get("receiver_evidence_class") != EXTERNAL_ENDPOINT_PENDING:
        raise EvidenceStateError("ACK receiver evidence class mismatch")
    ack_sent = float(ack["ack_sent_wall_time"])
    correlated = float(sender_result["sender_correlated_wall_time"])
    clock = sender_result.get("clock_evidence")
    offset = float(clock.get("offset_s", 0.0)) if isinstance(clock, dict) else 0.0
    corrected_ack = ack_sent - offset
    if (not math.isfinite(ack_sent) or not math.isfinite(correlated)
            or correlated < corrected_ack - 1.0
            or correlated - corrected_ack > float(ack_max_age_s)):
        raise EvidenceStateError("ACK stale/future or timestamp ordering invalid")

    expected_anchors = {"receiver": journal["anchor_hash"]}
    anchor = verify_anchor_attestation(
        anchor_attestation, expected_anchors, expected_trust_root_id or "",
        key=anchor_key, verifier=anchor_verifier, now=evaluation_time)
    return {"evidence_state": transition_evidence_state(
                EXTERNAL_ENDPOINT_CONNECTED, EXTERNAL_RECEIPT_VERIFIED),
            "journal_verification": journal,
            "anchor_verification": anchor,
            "receiver_record_hash": record_hash,
            "persisted_image_sha256": hashlib.sha256(persisted_image).hexdigest(),
            "chunk_hashes_verified": len(expected_chunks)}


def promote_independently_verified(evidence: dict, verifier_evidence: dict, *,
                                   authorization_verifier=None) -> dict:
    """Apply an already authenticated independent approval; never self-authorize."""
    if evidence.get("evidence_state") != EXTERNAL_RECEIPT_VERIFIED:
        raise EvidenceStateError("independent verification requires verified external receipt")
    if not isinstance(verifier_evidence, dict):
        raise EvidenceStateError("verifier evidence missing")
    required = ("verifier_id", "verified_at", "decision", "evidence_sha256",
                "trust_root_id", "authorization_ref", "anchor_attestation_sha256",
                "signature")
    if any(not verifier_evidence.get(k) for k in required):
        raise EvidenceStateError("authenticated verifier evidence incomplete")
    if verifier_evidence.get("decision") != "VERIFIED":
        raise EvidenceStateError("verifier did not approve")
    try:
        verified_at = float(verifier_evidence["verified_at"])
    except (TypeError, ValueError):
        raise EvidenceStateError("verifier timestamp invalid")
    if not math.isfinite(verified_at):
        raise EvidenceStateError("verifier timestamp invalid")
    if verifier_evidence["evidence_sha256"] != evidence.get("evidence_payload_sha256"):
        raise EvidenceStateError("verifier evidence hash mismatch")
    if not callable(authorization_verifier):
        raise EvidenceStateError("external authorization verifier is required")
    approval = {key: value for key, value in verifier_evidence.items() if key != "signature"}
    if authorization_verifier(canonical_json(approval), verifier_evidence["signature"],
                              evidence) is not True:
        raise EvidenceStateError("independent verifier authorization failed")
    result = dict(evidence)
    result["evidence_state"] = transition_evidence_state(
        EXTERNAL_RECEIPT_VERIFIED, INDEPENDENTLY_VERIFIED)
    result["independent_verifier"] = dict(verifier_evidence)
    return result


def verify_receiver_journal_receipt(sender_result: dict, journal_path: str | Path, *,
                                    image_dir: str | Path | None = None,
                                    chunk_bytes: int = 32768,
                                    anchor_attestation_path: str | Path | None = None,
                                    anchor_verifier=None,
                                    expected_trust_root_id: str | None = None,
                                    evaluation_time: float | None = None,
                                    ack_max_age_s: float = 5.0) -> dict:
    """Load and authenticate an independent receiver receipt from disk."""
    path = Path(journal_path)
    if not path.is_file():
        raise EvidenceStateError("independent receiver journal is missing")
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    journal = verify_journal_records(records)
    packet_id = sender_result.get("packet_id")
    matches = [record for record in records if record.get("type") == "GCS_RECEIPT"
               and record.get("packet_id") == packet_id]
    if len(matches) != 1:
        raise EvidenceStateError("expected one independent receiver receipt")
    receipt = matches[0]
    image_path = Path(receipt["image_path"])
    if not image_path.is_file() and image_dir is not None:
        image_path = Path(image_dir) / image_path.name
    if not image_path.is_file():
        raise EvidenceStateError("independent receiver image is missing")
    image = image_path.read_bytes()
    if anchor_attestation_path is None:
        raise EvidenceStateError("external anchor attestation path is required")
    attestation = json.loads(Path(anchor_attestation_path).read_text())
    verification = verify_external_receipt(
        sender_result, receipt, receiver_journal_records=records,
        persisted_image=image, chunk_bytes=chunk_bytes,
        anchor_attestation=attestation, anchor_verifier=anchor_verifier,
        expected_trust_root_id=expected_trust_root_id,
        evaluation_time=evaluation_time, ack_max_age_s=ack_max_age_s)
    return {"receipt": receipt, "journal_records": records, "image": image,
            "journal_verification": journal, "anchor_attestation": attestation,
            **verification}


def build_delivery_evidence(sender_result: dict, evidence_class: str | None = None,
                            receiver_record: dict | None = None,
                            receiver_journal_records: list[dict] | None = None,
                            persisted_image: bytes | None = None,
                            chunk_bytes: int = 32768,
                            anchor_attestation: dict | None = None,
                            anchor_key: bytes | None = None,
                            anchor_verifier=None,
                            expected_trust_root_id: str | None = None,
                            evaluation_time: float | None = None,
                            ack_max_age_s: float = 5.0) -> dict:
    if sender_result.get("status") != "ACK_CORRELATED":
        raise EvidenceStateError("delivery evidence requires correlated ACK")
    if not sender_result.get("observation_id") or not sender_result.get("event_id"):
        raise EvidenceStateError("sender observation/event provenance is required")
    if not sender_result.get("observation_provenance_sha256"):
        raise EvidenceStateError("sender observation provenance hash is required")
    endpoint = sender_result.get("endpoint_class")
    if endpoint == "LOCALHOST_GCS":
        state = evidence_class if evidence_class in (LOCALHOST_TESTED, CONTAINER_TESTED) \
            else LOCALHOST_TESTED
    elif endpoint == "EXTERNAL_GCS":
        state = EXTERNAL_ENDPOINT_CONNECTED
    else:
        raise EvidenceStateError("unknown endpoint class")
    record = {
        "schema": "SS_DELIVERY_EVIDENCE_V1",
        "evidence_state": state,
        "observation_id": sender_result.get("observation_id"),
        "event_id": sender_result.get("event_id"),
        "observation_provenance_sha256": sender_result.get("observation_provenance_sha256"),
        "image_sha256": sender_result.get("image_sha256"),
        "packet_id": sender_result.get("packet_id"),
        "transfer_id": sender_result.get("transfer_id"),
        "destination_id": sender_result.get("destination_id"),
        "destination_endpoint": sender_result.get("endpoint"),
        "endpoint_class": endpoint,
        "connection_wall_time": sender_result.get("first_send_wall_time"),
        "receipt_wall_time": sender_result.get("gcs_received_wall_time"),
        "persisted_wall_time": sender_result.get("persisted_wall_time"),
        "chunk_count": sender_result.get("chunks"),
        "reassembled_wall_time": sender_result.get("reassembled_wall_time"),
        "validated_wall_time": sender_result.get("validated_wall_time"),
        "ack": sender_result.get("ack"),
        "ack_nonce": sender_result.get("attempt_nonce"),
        "ack_correlated": True,
        "receipt_verification": ("RECEIVER_JOURNAL" if receiver_record
                                 else "ACK_EMBEDDED_NOT_INDEPENDENT"),
        "clock_evidence": sender_result.get("clock_evidence"),
        "trust_policy": sender_result.get("trust_policy"),
        "provenance": {"source": "SS_GCS_SENDER",
                       "measurement_class": evidence_class or
                       ("LOCALHOST_INTEGRATION" if endpoint == "LOCALHOST_GCS"
                        else "EXTERNAL_ENDPOINT_CONNECTED")},
    }
    record["evidence_payload_sha256"] = evidence_payload_hash(record)
    if state == EXTERNAL_ENDPOINT_CONNECTED and receiver_record is not None:
        verification = verify_external_receipt(
            sender_result, receiver_record,
            receiver_journal_records=receiver_journal_records,
            persisted_image=persisted_image, chunk_bytes=chunk_bytes,
            anchor_attestation=anchor_attestation, anchor_key=anchor_key,
            anchor_verifier=anchor_verifier,
            expected_trust_root_id=expected_trust_root_id,
            evaluation_time=evaluation_time, ack_max_age_s=ack_max_age_s)
        record["evidence_state"] = verification["evidence_state"]
        record["receiver_record"] = receiver_record
        record["receiver_journal_verification"] = verification["journal_verification"]
        record["anchor_verification"] = verification["anchor_verification"]
        record["receipt_verification"] = "AUTHENTICATED_RECEIVER_JOURNAL"
        record["evidence_payload_sha256"] = evidence_payload_hash(record)
    return record
