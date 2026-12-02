#!/usr/bin/env python3
"""SS-owned sim_vehicle.py wrapper.

Appends an SS-owned param file that disables only the SITL IMU consistency
pre-arm check, then delegates to the real ArduPilot sim_vehicle.py. Physical
actuation is unaffected; no organizer file is modified.
"""
import os
import runpy
import sys

REAL = "/home/surya/ardupilot/Tools/autotest/sim_vehicle.py"
EXTRA_PARAM = ("/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission/"
               "ss_sitl_overrides.parm")

if not os.path.isfile(REAL):
    raise SystemExit("real sim_vehicle.py not found: %s" % REAL)
sys.path.insert(0, os.path.dirname(REAL))
sys.argv = [REAL] + sys.argv[1:] + ["--add-param-file=" + EXTRA_PARAM]
runpy.run_path(REAL, run_name="__main__")
