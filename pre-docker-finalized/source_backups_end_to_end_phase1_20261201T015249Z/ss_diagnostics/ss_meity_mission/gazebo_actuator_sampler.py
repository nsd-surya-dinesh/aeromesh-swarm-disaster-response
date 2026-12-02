#!/usr/bin/env python3
"""Read-only Gazebo sampler for the bounded actuator diagnostic."""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

TOPICS = [
    "/world/rescue/stats",
    "/world/rescue/model/ardupilot_iris_gimbal_0/joint_state",
    "/model/ardupilot_iris_gimbal_0/joint/iris_with_standoffs::rotor_0_joint/cmd_force",
    "/model/ardupilot_iris_gimbal_0/joint/iris_with_standoffs::rotor_1_joint/cmd_force",
    "/model/ardupilot_iris_gimbal_0/joint/iris_with_standoffs::rotor_2_joint/cmd_force",
    "/model/ardupilot_iris_gimbal_0/joint/iris_with_standoffs::rotor_3_joint/cmd_force",
]


def run(args):
    if args.duration <= 0 or args.duration > 120:
        raise RuntimeError("duration must be in (0, 120] seconds")
    if args.topic_timeout <= 0 or args.topic_timeout > 5:
        raise RuntimeError("topic_timeout must be in (0, 5] seconds")
    out = Path(args.evidence_file)
    out.parent.mkdir(parents=True, exist_ok=True)
    end = time.time() + args.duration
    sample = 0
    with out.open("w") as f:
        while time.time() < end:
            sample += 1
            for topic in TOPICS:
                try:
                    proc = subprocess.run(
                        ["gz", "topic", "-e", "-t", topic, "-n", "1"],
                        capture_output=True, text=True,
                        timeout=args.topic_timeout)
                    row = {"sample": sample, "wall_time": time.time(),
                           "topic": topic, "returncode": proc.returncode,
                           "stdout": proc.stdout, "stderr": proc.stderr}
                except subprocess.TimeoutExpired as exc:
                    row = {"sample": sample, "wall_time": time.time(),
                           "topic": topic, "returncode": None,
                           "stdout": "", "stderr": "TIMEOUT",
                           "timeout_stdout": exc.stdout or "",
                           "timeout_stderr": exc.stderr or ""}
                except Exception as exc:
                    row = {"sample": sample, "wall_time": time.time(),
                           "topic": topic, "returncode": None,
                           "stdout": "", "stderr": repr(exc)}
                f.write(json.dumps(row, sort_keys=True) + "\n")
                f.flush()
            time.sleep(1.0)
    print(json.dumps({"samples": sample, "topics": len(TOPICS),
                      "evidence_file": str(out)}, sort_keys=True))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=80.0)
    ap.add_argument("--topic-timeout", type=float, default=1.0)
    ap.add_argument("--evidence-file", required=True)
    run(ap.parse_args())


if __name__ == "__main__":
    main()
