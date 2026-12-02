#!/usr/bin/env python3
"""Offline MAVProxy periodic-event clock regression check."""
import contextlib
import importlib
import io
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
wrapper = importlib.import_module('mavproxy')
assert hasattr(wrapper, '_ClampedPeriodicEvent')
real_time = time.time
seq = [100.0, 99.0, 99.5, 101.0]
time.time = lambda: seq.pop(0) if seq else 101.0
try:
    event = wrapper._ClampedPeriodicEvent(1.0)
    event.last_time = 100.0
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        values = (event.trigger(), event.trigger(), event.trigger())
finally:
    time.time = real_time
assert buf.getvalue() == '' and values == (False, False, True)
assert event.last_time == 101.0
seq = [200.0, 199.0]
time.time = lambda: seq.pop(0) if seq else 199.0
try:
    event2 = wrapper._ClampedPeriodicEvent(1.0)
    event2.last_time = 200.0
    assert event2.trigger() is False and event2.last_time == 200.0
finally:
    time.time = real_time
print('CLOCK_CLAMP_OFFLINE PASS')
print('TOTAL 1 PASS 1 FAIL 0')
