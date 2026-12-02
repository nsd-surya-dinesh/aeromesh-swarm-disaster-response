#!/usr/bin/env python3
"""SS-owned MEITY sample-scenario configuration (PPT-aligned).

Source: `/mnt/c/Users/umash/Downloads/sample scenario for GC 1.pptx`, SHA256
`fdae2c88725f13e1d3cba51092093698f02c5347391d7dce46a5e6353cb9aa7b`.
This file changes no organizer or protected asset and grants no runtime
authorization. It is engineering configuration only.
"""
from __future__ import annotations

AREA_M = (1000.0, 1000.0)
CENTER_ENU = (0.0, 0.0)                  # takeoff/landing operational center
MISSION_DEADLINE_S = 2700.0              # 45 minutes
UAV_COUNT = 4
MAX_SPEED_MS = 10.0
MAX_FLIGHT_TIME_S = 1200.0               # 20 minutes, organizer limit
CONSERVATIVE_FLIGHT_CAP_S = 1080.0       # 18 minutes, SS cap
BATTERY_RESERVE = 0.20
PLANNING_BUDGET_S = 864.0                # 1080 * (1 - 0.20)
MAX_ALTITUDE_M = 100.0
MIN_ALTITUDE_M = 10.0
SEARCH_ALTITUDE_M = 15.0
MIN_SEPARATION_M = 20.0
MAX_HOP_M = 100.0
POI_COUNT = 10
REPORT_SLA_S = 10.0
LANE_SPACING_M = 100.0
OVERLAP_FRACTION = 0.0
REVISIT_WINDOW_S = 300.0
SOURCE = 'MEITY sample scenario PPT (uploaded), SS-owned alignment module'
