#!/usr/bin/env python3
"""Fail-closed SS-owned wrapper around organizer Vehicle navigation primitives.

No connection, command, MAVLink import or physical actuation occurs at import
time. Runtime connection requires explicit operator authorization (never granted
by offline tests). A command ACK is recorded separately and is never proof of
position arrival.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

PHYSICAL_SAFETY = {"enabled": False, "command_enable": False, "dry_run": True}
_ALLOWED_COMMANDS = frozenset({"GUIDED", "TAKEOFF", "POSITION_TARGET"})
_ENDPOINT_RE = re.compile(r"^(udp|tcp):(127\.0\.0\.1|localhost):(\d{1,5})$")


class NavigationError(ValueError):
    pass


class NavigationApprovalError(NavigationError):
    pass


def is_localhost_endpoint(endpoint: Any) -> bool:
    if not isinstance(endpoint, str):
        return False
    match = _ENDPOINT_RE.fullmatch(endpoint.strip())
    if not match:
        return False
    port = int(match.group(3))
    return 0 < port <= 65535


@dataclass(frozen=True)
class NavigationConfig:
    """Approved runtime configuration; approval ID alone does not authorize connection."""

    runtime_approval_id: str = ""
    sysid: int = 0
    endpoint: str = ""
    approved_endpoints: tuple[str, ...] = ()
    timeout_s: float = 5.0
    simulate_only: bool = True
    runtime_authorized: bool = False
    enabled: bool = False
    command_enable: bool = False
    dry_run: bool = True
    source: str = "SS_R1_REUSABLE_NAVIGATION"

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> dict:
        if not isinstance(self.runtime_approval_id, str) or not self.runtime_approval_id:
            raise NavigationApprovalError("runtime approval configuration missing")
        if (not isinstance(self.sysid, int) or isinstance(self.sysid, bool)
                or self.sysid not in (1, 2, 3, 4)):
            raise NavigationError("SYSID must be an approved value in 1..4")
        if not is_localhost_endpoint(self.endpoint):
            raise NavigationError("endpoint must be localhost-only (127.0.0.1 or localhost)")
        approved = tuple(self.approved_endpoints)
        if not approved or self.endpoint not in approved:
            raise NavigationError("endpoint not present in approved endpoint configuration")
        if any(not is_localhost_endpoint(item) for item in approved):
            raise NavigationError("approved endpoint list contains a non-localhost endpoint")
        try:
            timeout = float(self.timeout_s)
        except (TypeError, ValueError) as exc:
            raise NavigationError("timeout_s must be numeric") from exc
        if not math.isfinite(timeout) or timeout <= 0:
            raise NavigationError("timeout_s must be finite and positive")
        if not self.simulate_only:
            raise NavigationError("simulation-only operation required")
        if (self.enabled or self.command_enable or not self.dry_run
                or PHYSICAL_SAFETY != {"enabled": False, "command_enable": False,
                                       "dry_run": True}):
            raise NavigationApprovalError("physical safety flags must remain fail-closed")
        return {"status": "PASS", "sysid": self.sysid, "endpoint": self.endpoint,
                "runtime_authorized": self.runtime_authorized,
                "ack_is_arrival": False}


class NavigationWrapper:
    """Prepares navigation requests and verifies arrival from observed pose."""

    def __init__(self, config: NavigationConfig, *,
                 executor_id: str = "SS_R1_SURVEY_EXECUTOR") -> None:
        self.config = config
        self.executor_id = executor_id
        self.config.validate()

    def validate_assignment(self, *, mission_id: str, task_id: str,
                            uav_id: int, attempt: int,
                            geometry_snapshot: dict | None = None) -> dict:
        for name, value in (("mission_id", mission_id), ("task_id", task_id)):
            if not isinstance(value, str) or not value:
                raise NavigationError(f"{name} missing")
        if not isinstance(uav_id, int) or isinstance(uav_id, bool):
            raise NavigationError("uav_id must be an integer")
        if uav_id != self.config.sysid:
            raise NavigationError("UAV identity does not match approved navigation SYSID")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
            raise NavigationError("attempt must be a non-negative integer")
        if geometry_snapshot is not None and geometry_snapshot.get("immutable") is not True:
            raise NavigationError("geometry snapshot must be immutable")
        return {"mission_id": mission_id, "task_id": task_id, "uav_id": uav_id,
                "attempt": attempt, "ack_is_arrival": False}

    def confirm_sysid(self, observed_sysid: Any) -> dict:
        try:
            value = int(observed_sysid)
        except (TypeError, ValueError) as exc:
            raise NavigationError("observed SYSID is not numeric") from exc
        if value != self.config.sysid:
            raise NavigationError("SYSID mismatch")
        return {"observed_sysid": value, "expected_sysid": self.config.sysid,
                "confirmed": True}

    def prepare_command(self, kind: str, params: dict, *, mission_id: str,
                        task_id: str, uav_id: int, attempt: int) -> dict:
        """Prepare a structured request; never send it and never mutate state."""
        if kind not in _ALLOWED_COMMANDS:
            raise NavigationError(f"command kind is not permitted: {kind}")
        assignment = self.validate_assignment(
            mission_id=mission_id, task_id=task_id, uav_id=uav_id, attempt=attempt)
        return {"kind": kind, "params": dict(params), "assignment": assignment,
                "prepared_only": True, "ack_is_arrival": False,
                "runtime_authorized": self.config.runtime_authorized,
                "executor_id": self.executor_id}

    def record_ack(self, command: dict, ack: Any, *, sysid: Any,
                   wall_time: float | None = None) -> dict:
        """ACK record explicitly separated from arrival evidence."""
        self.confirm_sysid(sysid)
        return {"command_kind": command.get("kind"), "ack": ack,
                "sysid": int(sysid), "wall_time": wall_time,
                "proof_of_arrival": False, "classification": "COMMAND_ACK_ONLY"}

    def verify_arrival(self, *, target_enu: tuple[float, float],
                       observed_enu: tuple[float, float], observed_sysid: Any,
                       observed_time: float, now: float,
                       tolerance_m: float, max_age_s: float) -> dict:
        """Arrival is proved only by fresh, SYSID-correlated observed position."""
        self.confirm_sysid(observed_sysid)
        values = {
            "target_e": target_enu[0], "target_n": target_enu[1],
            "observed_e": observed_enu[0], "observed_n": observed_enu[1],
            "observed_time": observed_time, "now": now,
            "tolerance_m": tolerance_m, "max_age_s": max_age_s,
        }
        for name, value in values.items():
            try:
                values[name] = float(value)
            except (TypeError, ValueError) as exc:
                raise NavigationError(f"{name} must be numeric") from exc
            if not math.isfinite(values[name]):
                raise NavigationError(f"{name} must be finite")
        if values["tolerance_m"] < 0 or values["max_age_s"] <= 0:
            raise NavigationError("arrival tolerance/max_age invalid")
        age = values["now"] - values["observed_time"]
        if age < 0 or age > values["max_age_s"]:
            return {"verified": False, "reason": "STALE_POSE", "age_s": age,
                    "ack_not_used": True}
        distance = math.hypot(values["observed_e"] - values["target_e"],
                              values["observed_n"] - values["target_n"])
        return {"verified": distance <= values["tolerance_m"],
                "reason": None if distance <= values["tolerance_m"] else "OUTSIDE_TOLERANCE",
                "distance_m": round(distance, 6), "age_s": age,
                "ack_not_used": True, "sysid": int(observed_sysid)}

    def connect(self) -> dict:
        """Runtime connection is never authorized in this offline phase."""
        if not self.config.runtime_authorized:
            raise NavigationApprovalError("runtime connection not authorized")
        if not self.config.command_enable or not self.config.dry_run:
            raise NavigationApprovalError("physical safety flags must remain fail-closed")
        raise NavigationApprovalError("simulation runtime is not approved for this phase")

    def send(self, prepared: dict) -> dict:
        if not isinstance(prepared, dict) or prepared.get("prepared_only") is not True:
            raise NavigationError("only prepared requests can be sent")
        if not self.config.runtime_authorized:
            raise NavigationApprovalError("command execution not authorized")
        raise NavigationApprovalError("command execution not approved in this phase")
