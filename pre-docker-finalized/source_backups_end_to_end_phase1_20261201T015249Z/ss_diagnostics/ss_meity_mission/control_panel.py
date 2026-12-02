#!/usr/bin/env python3
"""SS-owned centralized mission-control state and read-only HTML snapshot.

Controls affect the supplied mesh model inputs. Telemetry/detection/delivery
fields are populated only from caller-provided evidence; missing data stays
None/UNKNOWN. Physical actuation remains disabled.
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time

PHYSICAL_SAFETY = {"enabled": False, "command_enable": False, "dry_run": True}
MAX_HOP_M = 100.0
MAX_ENDURANCE_S = 1200.0
TELEMETRY_MAX_AGE_S = 5.0


class ControlPanel:
    def __init__(self, nodes: dict, journal: str):
        self.nodes = dict(nodes)
        self.roles = {k: ("GCS" if k == "GCS" else "SURVEYOR") for k in self.nodes}
        self.ber = 0.0
        self.failed = set()
        self._roles_before_failure = {}
        self.journal = journal
        self.events = []
        self.telemetry = {}
        self.detections = []
        self.assignments = []
        self.reassignments = []
        self.mission = {"state": "UNKNOWN", "progress": None}
        self.relay_topology = []
        self.delivery = []
        self.gcs_receipts = {}
        self.gcs_acks = {}
        self.receipt_history = []
        self.ack_history = []
        self.latency_by_packet = {}
        self.transfer_progress = {}
        self.link_disturbance = {}
        self.delivery_metrics = None
        self.latency_summary = None
        self.mission_engine = {"state": "UNKNOWN", "progress": None,
                               "task_execution_verified": False,
                               "survey_execution_verified": False}
        self.battery_assessments = {}
        self.provenance = {}
        self._receipt_ingested = {}
        self._ack_ingested = {}
        self._lock = threading.RLock()
        self._log({"event": "INIT", "physical_safety": PHYSICAL_SAFETY})

    def _mark(self, section, source="CALLER", source_timestamp=None,
              clock_domain="WALL_TIME", measurement_class="OFFLINE_TEST"):
        self.provenance[section] = {"source": source,
                                    "source_timestamp": source_timestamp,
                                    "ingested_at": time.time(),
                                    "clock_domain": clock_domain,
                                    "measurement_class": measurement_class}

    def _log(self, record):
        record["wall_time"] = time.time()
        with self._lock:
            self.events.append(record)
            os.makedirs(os.path.dirname(self.journal) or ".", exist_ok=True)
            with open(self.journal, "a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")

    def set_ber(self, value: float):
        value = float(value)
        if value != value or value < 0 or value > 1:
            raise ValueError("BER must be finite and in [0,1]")
        with self._lock:
            self.ber = value
        self._mark("ber", source="SS_PANEL_CONTROL", measurement_class="SIMULATION_MODEL")
        self._log({"event": "BER_CHANGED", "ber": self.ber,
                   "model": "PACKET_DROP_PROBABILITY_NOT_MEASURED_BER"})

    def set_link_disturbance(self, sender, receiver, probability, source,
                             timestamp=None, measured_quality=None):
        probability = float(probability)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise ValueError("link disturbance probability must be finite and in [0,1]")
        if not isinstance(source, str) or not source:
            raise ValueError("link disturbance source is required")
        key = "%s->%s" % (sender, receiver)
        record = {"sender": sender, "receiver": receiver,
                  "modeled_drop_probability": probability,
                  "measured_link_quality": measured_quality,
                  "source": source, "timestamp": timestamp,
                  "measurement_class": "SIMULATION_MODEL"}
        with self._lock:
            self.link_disturbance[key] = record
        self._mark("link_disturbance", source=source, source_timestamp=timestamp,
                   measurement_class="SIMULATION_MODEL")
        self._log({"event": "LINK_DISTURBANCE_CHANGED", "link": key,
                   "record": record})

    def fail_uav(self, uav: str):
        if uav not in self.nodes or uav == "GCS":
            raise ValueError("unknown UAV")
        with self._lock:
            if uav not in self.failed:
                self._roles_before_failure[uav] = self.roles.get(uav, "SURVEYOR")
            self.failed.add(uav)
            self.roles[uav] = "FAILED"
        self._log({"event": "UAV_FAILED", "uav": uav, "roles": dict(self.roles)})

    def recover_uav(self, uav: str):
        if uav not in self.nodes or uav == "GCS":
            raise ValueError("unknown UAV")
        with self._lock:
            self.failed.discard(uav)
            self.roles[uav] = self._roles_before_failure.pop(uav, "SURVEYOR")
        self._log({"event": "UAV_RECOVERED", "uav": uav, "roles": dict(self.roles)})

    def set_relay(self, uav: str):
        if uav not in self.nodes or uav == "GCS" or uav in self.failed:
            raise ValueError("invalid relay")
        with self._lock:
            self.roles[uav] = "RELAY"
        self._log({"event": "RELAY_SET", "uav": uav, "roles": dict(self.roles)})

    def update_nodes(self, nodes: dict):
        with self._lock:
            self.nodes = dict(nodes)
            for node in self.nodes:
                self.roles.setdefault(node, "GCS" if node == "GCS" else "SURVEYOR")
            self.failed.intersection_update(self.nodes)
            for node in list(self.roles):
                if node not in self.nodes:
                    self.roles.pop(node, None)
        self._log({"event": "TOPOLOGY_UPDATED", "nodes": dict(self.nodes)})

    def simulation_inputs(self):
        with self._lock:
            nodes = {k: v for k, v in self.nodes.items() if k not in self.failed}
            roles = {k: v for k, v in self.roles.items()
                     if k in nodes and k not in self.failed}
            links = {key: value["modeled_drop_probability"]
                     for key, value in self.link_disturbance.items()}
            return {"nodes": nodes, "roles": roles, "ber": self.ber,
                    "link_drop_probabilities": links}

    def apply_to(self, mesh):
        inputs = self.simulation_inputs()
        mesh.update_topology(inputs["nodes"], inputs["roles"], inputs["ber"],
                             link_drop_probabilities=inputs["link_drop_probabilities"])
        for record in self.link_disturbance.values():
            mesh.set_link_disturbance(record["sender"], record["receiver"],
                                      record["modeled_drop_probability"],
                                      record["source"], record.get("timestamp"),
                                      record.get("measured_link_quality"))
        return inputs

    def update_telemetry(self, uav_id, gps=None, battery=None, state=None,
                         position=None, timestamp=None):
        with self._lock:
            item = self.telemetry.setdefault(str(uav_id), {})
            item.update({"gps": gps, "battery": battery, "state": state,
                         "position": position, "timestamp": timestamp})
        self._mark("telemetry", source="CALLER_TELEMETRY", source_timestamp=timestamp)
        self._log({"event": "TELEMETRY_UPDATED", "uav_id": uav_id,
                   "timestamp": timestamp, "state": state, "battery": battery})

    def record_detection(self, observation):
        with self._lock:
            self.detections.append(copy.deepcopy(observation))
        self._mark("detections", source="CAMERA_PIPELINE",
                   source_timestamp=observation.get("capture_wall_time"),
                   measurement_class="GENUINE_SIMULATION_RUNTIME")
        self._log({"event": "DETECTION", "observation_id": observation.get("event_id"),
                   "roi_id": observation.get("roi_id"),
                   "aruco_id": observation.get("aruco_id")})

    def record_assignment(self, assignment):
        with self._lock:
            self.assignments.append(copy.deepcopy(assignment))
        self._mark("assignments", source="CBBA_MISSION_PIPELINE")
        self._log({"event": "CBBA_ASSIGNMENT", "assignment": assignment})

    def record_reassignment(self, reassignment):
        with self._lock:
            self.reassignments.append(copy.deepcopy(reassignment))
        self._mark("reassignments", source="MISSION_SAFETY",
                   source_timestamp=reassignment.get("timestamp"))
        self._log({"event": "TASK_REASSIGNED", "reassignment": reassignment})

    def update_mission(self, state, progress=None):
        with self._lock:
            self.mission = {"state": state, "progress": progress}
        self._mark("mission", source="MISSION_ENGINE")
        self._log({"event": "MISSION_STATE", "state": state, "progress": progress})

    def record_hop(self, hop):
        with self._lock:
            self.relay_topology.append(copy.deepcopy(hop))
        self._mark("relay_topology", source=hop.get("source", "CALLER"),
                   source_timestamp=hop.get("forwarded_at"),
                   measurement_class=hop.get("measurement_class", "UNKNOWN"))
        self._log({"event": "PACKET_HOP", "hop": hop})

    def record_delivery(self, delivery):
        with self._lock:
            self.delivery.append(copy.deepcopy(delivery))
        self._mark("delivery", source="DELIVERY_PIPELINE",
                   measurement_class=delivery.get("measurement_class", "UNKNOWN"))
        self._log({"event": "DELIVERY_STATUS", "delivery": delivery})

    def record_gcs_receipt(self, receipt):
        pid = receipt.get("packet_id")
        if not pid:
            raise ValueError("receipt has no packet_id")
        with self._lock:
            self.receipt_history.append(copy.deepcopy(receipt))
            self.gcs_receipts[pid] = copy.deepcopy(receipt)
            self._receipt_ingested[pid] = time.time()
        self._mark("receipts", source=receipt.get("source", "GCS_RECEIVER"),
                   source_timestamp=receipt.get("receiver_wall_time"),
                   measurement_class=receipt.get("measurement_class", "LOCALHOST_GCS"))
        self._log({"event": "GCS_RECEIPT", "receipt": receipt})

    def record_gcs_ack(self, ack):
        pid = ack.get("packet_id") or ack.get("ack_id")
        if not pid:
            raise ValueError("ACK has no packet identity")
        with self._lock:
            self.ack_history.append(copy.deepcopy(ack))
            self.gcs_acks[pid] = copy.deepcopy(ack)
            self._ack_ingested[pid] = time.time()
        self._mark("acks", source="GCS_ACK",
                   source_timestamp=ack.get("ack_sent_wall_time"),
                   measurement_class=ack.get("endpoint_class", "UNKNOWN"))
        self._log({"event": "GCS_ACK", "ack": ack})

    def set_latency(self, metrics):
        pid = metrics.get("packet_id")
        with self._lock:
            if pid:
                self.latency_by_packet[pid] = copy.deepcopy(metrics)
        self._mark("latency", source="DELIVERY_METRICS",
                   source_timestamp=metrics.get("gcs_receipt_timestamp"),
                   measurement_class=metrics.get("measurement_class", "OFFLINE_TEST"))
        self._log({"event": "LATENCY", "metrics": metrics})

    def record_transfer_progress(self, progress):
        pid = progress.get("packet_id")
        if not pid:
            raise ValueError("transfer progress has no packet_id")
        with self._lock:
            self.transfer_progress[pid] = copy.deepcopy(progress)
        self._mark("transfer_progress", source=progress.get("source", "TRANSFER_LAYER"),
                   source_timestamp=progress.get("wall_time"),
                   measurement_class=progress.get("measurement_class", "UNKNOWN"))
        self._log({"event": "TRANSFER_PROGRESS", "progress": progress})

    def record_delivery_metrics(self, metrics):
        with self._lock:
            self.delivery_metrics = copy.deepcopy(metrics)
        self._mark("delivery_metrics", source="DELIVERY_METRICS")
        self._log({"event": "DELIVERY_METRICS", "metrics": metrics})

    def set_latency_summary(self, summary):
        with self._lock:
            self.latency_summary = copy.deepcopy(summary)
        self._mark("latency_summary", source="DELIVERY_METRICS")
        self._log({"event": "LATENCY_SUMMARY", "summary": summary})

    def update_mission_engine(self, state, progress=None,
                              task_execution_verified=False,
                              survey_execution_verified=False):
        with self._lock:
            self.mission_engine = {"state": state, "progress": progress,
                                   "task_execution_verified": bool(task_execution_verified),
                                   "survey_execution_verified": bool(survey_execution_verified)}
        self._mark("mission_engine", source="MISSION_ENGINE")
        self._log({"event": "MISSION_ENGINE_STATE", "state": state,
                   "progress": progress,
                   "task_execution_verified": task_execution_verified,
                   "survey_execution_verified": survey_execution_verified})

    def record_battery_assessment(self, uav_id, assessment):
        with self._lock:
            self.battery_assessments[str(uav_id)] = copy.deepcopy(assessment)
        self._mark("battery_assessments", source="RESILIENCE_POLICY")
        self._log({"event": "BATTERY_ASSESSMENT", "uav_id": uav_id,
                   "assessment": assessment})

    def _derived_status(self):
        now = time.time()

        def fresh_timestamp(value):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False
            value = float(value)
            return math.isfinite(value) and -1.0 <= now - value <= TELEMETRY_MAX_AGE_S

        telemetry_status = {}
        for uid, item in self.telemetry.items():
            ts = item.get("timestamp")
            telemetry_status[uid] = ("FRESH" if fresh_timestamp(ts) else
                                     "STALE" if isinstance(ts, (int, float)) else "UNKNOWN")
        section_freshness = {}
        for section, meta in self.provenance.items():
            ingested = meta.get("ingested_at")
            section_freshness[section] = ("FRESH" if fresh_timestamp(ingested) else "STALE")
        correlation = {}
        for pid in sorted(set(self.gcs_receipts) | set(self.gcs_acks)):
            receipt = self.gcs_receipts.get(pid)
            ack = self.gcs_acks.get(pid)
            receipt_fresh = fresh_timestamp(self._receipt_ingested.get(pid))
            ack_fresh = fresh_timestamp(self._ack_ingested.get(pid))
            expires = receipt.get("expires_time") if receipt else None
            unexpired = expires is None or (isinstance(expires, (int, float))
                                            and math.isfinite(float(expires))
                                            and float(expires) > now)
            correlated = bool(receipt and ack and receipt_fresh and ack_fresh and unexpired
                              and receipt.get("payload_valid") is True
                              and receipt.get("image_valid") is True
                              and ack.get("payload_sha256") == receipt.get("payload_sha256_computed")
                              and ack.get("image_sha256") == receipt.get("image_sha256_computed")
                              and ack.get("image_valid") is True
                              and ack.get("state") == "RECEIVED_BY_GCS"
                              and receipt.get("observation_id") == ack.get("observation_id")
                              and receipt.get("transfer_id", pid) == ack.get("transfer_id", pid)
                              and (receipt.get("attempt_nonce") is None
                                   or receipt.get("attempt_nonce") == ack.get("attempt_nonce"))
                              and (receipt.get("uav_id") is None
                                   or ack.get("uav_id") is None
                                   or receipt.get("uav_id") == ack.get("uav_id"))
                              and (receipt.get("source_node") is None
                                   or ack.get("source_node") is None
                                   or receipt.get("source_node") == ack.get("source_node")))
            correlation[pid] = "CORRELATED" if correlated else "NOT_CORRELATED"
        delivery_fresh = section_freshness.get("delivery") == "FRESH"
        external = delivery_fresh and any(
            d.get("external_delivery_verified") is True for d in self.delivery)
        localhost = delivery_fresh and any(
            d.get("localhost_gcs_verified") is True for d in self.delivery)
        connected = delivery_fresh and any(
            d.get("external_endpoint_connected") is True for d in self.delivery)
        direct = delivery_fresh and any(
            d.get("direct_ack_correlated") is True for d in self.delivery)
        external_state = ("EXTERNAL_GCS" if external else
                          "EXTERNAL_ENDPOINT_CONNECTED" if connected else
                          "LOCALHOST_GCS" if localhost else
                          "ACK_CORRELATED_UNCLASSIFIED" if direct else "NOT_VERIFIED")
        return {"telemetry_status": telemetry_status,
                "section_freshness": section_freshness,
                "receipt_ack_correlation": correlation,
                "external_state": external_state,
                "mesh_classification": "SIMULATOR_MODEL",
                "runtime_multi_hop_verified": False,
                "reassignment_state": ("REASSIGNED" if self.reassignments else "NONE")}

    def snapshot(self):
        with self._lock:
            return {"nodes": copy.deepcopy(self.nodes),
                    "roles": copy.deepcopy(self.roles),
                    "failed": sorted(self.failed), "ber": self.ber,
                    "ber_semantics": "PACKET_DROP_PROBABILITY_NOT_MEASURED_BER",
                    "physical_safety": dict(PHYSICAL_SAFETY),
                    "max_hop_m": MAX_HOP_M, "max_endurance_s": MAX_ENDURANCE_S,
                    "telemetry": copy.deepcopy(self.telemetry),
                    "detections": copy.deepcopy(self.detections),
                    "assignments": copy.deepcopy(self.assignments),
                    "reassignments": copy.deepcopy(self.reassignments),
                    "mission": copy.deepcopy(self.mission),
                    "relay_topology": copy.deepcopy(self.relay_topology),
                    "delivery": copy.deepcopy(self.delivery),
                    "gcs_receipts": copy.deepcopy(self.gcs_receipts),
                    "gcs_acks": copy.deepcopy(self.gcs_acks),
                    "receipt_history": copy.deepcopy(self.receipt_history),
                    "ack_history": copy.deepcopy(self.ack_history),
                    "latency_by_packet": copy.deepcopy(self.latency_by_packet),
                    "transfer_progress": copy.deepcopy(self.transfer_progress),
                    "link_disturbance": copy.deepcopy(self.link_disturbance),
                    "delivery_metrics": copy.deepcopy(self.delivery_metrics),
                    "latency_summary": copy.deepcopy(self.latency_summary),
                    "mission_engine": copy.deepcopy(self.mission_engine),
                    "battery_assessments": copy.deepcopy(self.battery_assessments),
                    "snapshot_at": time.time(),
                    "provenance": copy.deepcopy(self.provenance),
                    "freshness": copy.deepcopy(self._derived_status()["section_freshness"]),
                    "policy_provenance": {
                        "physical_safety": {"source": "SS_CODE_POLICY", "value": dict(PHYSICAL_SAFETY)},
                        "max_hop_m": {"source": "OFFICIAL_MAX_100M", "value": MAX_HOP_M},
                        "max_endurance_s": {"source": "OFFICIAL_MAX_20_MIN", "value": MAX_ENDURANCE_S},
                        "battery_reserve": {"source": "CONFIGURED_POLICY", "official_reserve": None},
                    },
                    "derived": self._derived_status(),
                    "events": len(self.events)}

    def to_html(self):
        payload = json.dumps(self.snapshot(), indent=2, sort_keys=True)
        return ("<!doctype html><html><head><title>SS MEITY Mission State</title></head>"
                "<body><h1>SS MEITY Mission State</h1><pre>%s</pre></body></html>"
                % payload.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
