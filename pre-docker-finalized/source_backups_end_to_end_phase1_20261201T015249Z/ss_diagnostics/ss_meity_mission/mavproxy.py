#!/usr/bin/env python3
"""SS-owned MAVProxy wrapper: clamp wall-clock regressions in pymavlink timers.

No system clock, WSL, driver or organizer file is changed. This only prevents
pymavlink's PeriodicEvent from resetting its timer when time.time() moves
backwards, which was flooding the SITL console.
"""
import os
import runpy
import sys
import time

REAL = "/home/surya/.local/bin/mavproxy.py"
if not os.path.isfile(REAL):
    raise SystemExit("real mavproxy.py not found: " + REAL)

from pymavlink import mavutil


class _ClampedPeriodicEvent(mavutil.periodic_event):
    def trigger(self):
        tnow = time.time()
        if tnow < self.last_time:
            # Clamp to the last accepted timestamp.  Do not move last_time
            # backwards: doing so would reset the timer and defeat the clamp.
            tnow = self.last_time
        if self.last_time + (1.0 / self.frequency) <= tnow:
            self.last_time = tnow
            return True
        return False


mavutil.periodic_event = _ClampedPeriodicEvent

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(REAL))
    sys.argv = [REAL] + sys.argv[1:]
    runpy.run_path(REAL, run_name="__main__")
