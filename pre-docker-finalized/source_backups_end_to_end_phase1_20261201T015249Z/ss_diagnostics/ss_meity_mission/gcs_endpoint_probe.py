#!/usr/bin/env python3
"""Environment-driven, payload-free GCS endpoint diagnostics."""
from __future__ import annotations

import argparse
import json

from gcs_transport import ExternalGcsSender


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--transport", choices=("tcp", "udp"), default=None)
    parser.add_argument("--timeout-s", type=float, default=None)
    args = parser.parse_args()
    try:
        sender = ExternalGcsSender.from_env()
    except ValueError:
        if args.host is None or args.port is None:
            raise
        sender = ExternalGcsSender(args.host, args.port,
                                   transport=args.transport or "tcp",
                                   timeout_s=args.timeout_s or 3.0)
    if args.host is not None:
        sender.host = args.host
        sender.endpoint_class = ("LOCALHOST_GCS" if args.host in ("127.0.0.1", "localhost", "::1")
                                 else "EXTERNAL_GCS")
    if args.port is not None:
        sender.port = args.port
    if args.transport is not None:
        sender.transport = args.transport
    if args.timeout_s is not None:
        sender.timeout_s = args.timeout_s
    try:
        result = sender.diagnose_connection()
    finally:
        sender.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("reachable") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
