#!/usr/bin/env python3
"""SS-owned MEITY PPT-aligned survey/revisit adapter.

Uses operational center (0,0), 10 m/s, 100 m lanes, 1080 s conservative sortie
cap, 20% reserve and 45-minute mission deadline. No organizer asset is changed;
no claim of genuine detection or coverage is made.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import r1_forest_coverage_planner as forest
import r1_meity_config as meity
import ss_world_geometry as wg

LANE_SPACING_M = meity.LANE_SPACING_M
OVERLAP_FRACTION = meity.OVERLAP_FRACTION
SEARCH_ALTITUDE_M = meity.SEARCH_ALTITUDE_M
MIN_ALTITUDE_M = meity.MIN_ALTITUDE_M
MAX_ALTITUDE_M = meity.MAX_ALTITUDE_M
SPEED_MS = meity.MAX_SPEED_MS
ENDURANCE_S = meity.CONSERVATIVE_FLIGHT_CAP_S
RESERVE_FRACTION = meity.BATTERY_RESERVE
PLANNING_BUDGET_S = meity.PLANNING_BUDGET_S
MISSION_DEADLINE_S = meity.MISSION_DEADLINE_S
REVISIT_WINDOW_S = meity.REVISIT_WINDOW_S
ASSIGN_RADIUS_M = meity.LANE_SPACING_M
CENTER_ENU = meity.CENTER_ENU


class SurveyIntegrationError(ValueError):
    pass


@dataclass(frozen=True)
class UavSortieAllocation:
    uav_id: int
    waypoints: tuple[tuple[float, float], ...]
    route_m: float
    duration_s: float
    feasible: bool
    reason: str | None = None
    sorties: tuple[dict, ...] = ()

    def summary(self) -> dict:
        return {'uav_id': self.uav_id, 'waypoint_count': len(self.waypoints),
                'route_m': round(self.route_m, 3),
                'duration_s': round(self.duration_s, 3),
                'sortie_count': len(self.sorties),
                'feasible': self.feasible, 'reason': self.reason}


def scenario_gcs_pose(scenario_text: str) -> tuple[float, float]:
    """Read-only parser retained for evidence, not used as launch point."""
    import re
    match = re.search(r'^\s*gcs_pose:\s*\[\s*([-\d.]+)\s*,\s*([-\d.]+)',
                      scenario_text, re.MULTILINE)
    if not match:
        raise SurveyIntegrationError('scenario gcs_pose missing')
    return float(match.group(1)), float(match.group(2))


def _route(points: list[tuple[float, float]], center: tuple[float, float]) -> float:
    if not points:
        return 0.0
    return (math.dist(center, points[0])
            + sum(math.dist(a, b) for a, b in zip(points, points[1:]))
            + math.dist(points[-1], center))


def allocate_sorties(uav_ids: list[int], grid: list[tuple[float, float]], *,
                     center: tuple[float, float] = CENTER_ENU,
                     spawns: dict[int, tuple[float, float]] | None = None,
                     speed_ms: float = SPEED_MS,
                     budget_s: float = PLANNING_BUDGET_S,
                     deadline_s: float = MISSION_DEADLINE_S) -> dict:
    """Partition lanes into per-UAV sorties starting/ending at that UAV's spawn."""
    lanes: dict[float, list[tuple[float, float]]] = {}
    for point in grid:
        lanes.setdefault(point[1], []).append(point)
    rows = [lanes[y] for y in sorted(lanes)]
    if not rows or speed_ms <= 0 or budget_s <= 0:
        raise SurveyIntegrationError('invalid allocation inputs')
    count = len(uav_ids)
    base, remainder = divmod(len(rows), count)
    allocations = []
    all_sorties = []
    cursor = 0
    for index, uid in enumerate(uav_ids):
        take = base + (1 if index < remainder else 0)
        band = rows[cursor:cursor + take]
        cursor += take
        waypoints = [p for row in band for p in row]
        origin = tuple(spawns.get(int(uid), center)[:2]) if spawns else center
        sorties: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        for row in band:
            if _route(current + row, origin) / speed_ms <= budget_s + 1e-9:
                current = current + row
            else:
                if current:
                    sorties.append(current)
                current = list(row)
                if _route(current, origin) / speed_ms > budget_s + 1e-9:
                    raise SurveyIntegrationError('single lane exceeds sortie budget')
        if current:
            sorties.append(current)
        start = 0.0
        sortie_records = []
        for number, points in enumerate(sorties, 1):
            route = _route(points, origin)
            duration = route / speed_ms
            end = start + duration
            if end > deadline_s + 1e-9:
                raise SurveyIntegrationError('sortie schedule exceeds mission deadline')
            sortie_records.append({'uav_id': int(uid), 'sortie_index': number,
                                   'waypoints': tuple(points),
                                   'route_m': round(route, 3),
                                   'duration_s': round(duration, 3),
                                   'start_s': round(start, 3),
                                   'end_s': round(end, 3),
                                   'origin_enu': origin,
                                   'altitude_m': SEARCH_ALTITUDE_M,
                                   'rtl': False})
            start = end
        total_route = sum(s['route_m'] for s in sortie_records)
        total_duration = sum(s['duration_s'] for s in sortie_records)
        allocations.append(UavSortieAllocation(
            uav_id=int(uid), waypoints=tuple(waypoints), route_m=total_route,
            duration_s=total_duration, feasible=bool(sortie_records),
            reason=None if sortie_records else 'NO_SORTIES',
            sorties=tuple(sortie_records)))
        all_sorties.extend(sortie_records)
    return {'allocations': allocations, 'sorties': all_sorties,
            'claimed_complete_coverage': False, 'budget_s': budget_s,
            'deadline_s': deadline_s, 'speed_ms': speed_ms}


def schedule_revisits(sites: list[dict], allocations: dict, *,
                      center: tuple[float, float] = CENTER_ENU,
                      spawns: dict[int, tuple[float, float]] | None = None,
                      speed_ms: float = SPEED_MS,
                      budget_s: float = PLANNING_BUDGET_S,
                      window_s: float = REVISIT_WINDOW_S,
                      deadline_s: float = MISSION_DEADLINE_S) -> dict:
    """Schedule every POI into a feasible active or dedicated revisit sortie."""
    if speed_ms <= 0 or budget_s <= 0 or window_s <= 0:
        raise SurveyIntegrationError('invalid revisit timing parameters')
    sorties = allocations.get('sorties', [])
    entries = []
    for site in sites:
        site_id = site.get('site_id')
        appear = float(site.get('appear_s'))
        sx, sy = float(site['enu'][0]), float(site['enu'][1])
        nearest = None
        for sortie in sorties:
            for wx, wy in sortie['waypoints']:
                d = math.hypot(sx - wx, sy - wy)
                if nearest is None or d < nearest[0]:
                    nearest = (d, sortie)
        if nearest is None:
            entries.append({'site_id': site_id, 'appear_s': appear,
                            'assigned_uav': None, 'sortie_index': None,
                            'visit_s': None, 'feasible': False,
                            'reason': 'NO_ACTIVE_ALLOCATION'})
            continue
        distance_m, nearest_sortie = nearest
        detour_m = 2.0 * distance_m
        origin = tuple(spawns.get(int(nearest_sortie['uav_id']), center)[:2]) if spawns else center
        travel_s = math.hypot(sx - origin[0], sy - origin[1]) / speed_ms \
            + detour_m / speed_ms
        chosen = None
        visit_s = None
        for sortie in sorties:
            start, end = float(sortie['start_s']), float(sortie['end_s'])
            candidate = max(appear, start + travel_s)
            if start <= appear + 1e-9 <= end + 1e-9 \
                    and candidate + travel_s <= end + 1e-9 \
                    and candidate <= appear + window_s + 1e-9:
                chosen, visit_s = sortie, candidate
                break
        if chosen is None:
            start = max(appear, max((s['end_s'] for s in sorties), default=0.0))
            visit_s = start + travel_s
            end = visit_s + travel_s
            if (end - start) > budget_s + 1e-9 or end > deadline_s + 1e-9 \
                    or visit_s > appear + window_s + 1e-9:
                entries.append({'site_id': site_id, 'appear_s': appear,
                                'assigned_uav': nearest_sortie['uav_id'],
                                'sortie_index': None, 'visit_s': None,
                                'feasible': False,
                                'reason': 'NO_FEASIBLE_SORTIE',
                                'nearest_waypoint_distance_m': round(distance_m, 3),
                                'detour_m': round(detour_m, 3)})
                continue
            chosen = {'uav_id': nearest_sortie['uav_id'],
                      'sortie_index': len(sorties) + len(entries) + 1,
                      'start_s': round(start, 3), 'end_s': round(end, 3),
                      'dedicated_revisit': True}
        entries.append({'site_id': site_id, 'appear_s': appear,
                        'assigned_uav': int(chosen['uav_id']),
                        'sortie_index': chosen['sortie_index'],
                        'visit_s': round(visit_s, 3), 'feasible': True,
                        'reason': None,
                        'nearest_waypoint_distance_m': round(distance_m, 3),
                        'detour_m': round(detour_m, 3),
                        'assignment_radius_m': ASSIGN_RADIUS_M,
                        'dedicated_revisit': bool(chosen.get('dedicated_revisit', False))})
    return {'entries': entries,
            'unvisited_sites': [e['site_id'] for e in entries if not e['feasible']],
            'claimed_complete_coverage': False,
            'sortie_budget_s': budget_s, 'mission_deadline_s': deadline_s,
            'assignment_radius_m': ASSIGN_RADIUS_M}


def build_survey_plan(manifest: dict, gt: dict, *, gcs_pose: tuple[float, float] | None = None,
                      spawns: dict[int, tuple[float, float]] | None = None,
                      geometry: Any = None) -> dict:
    """Build PPT-aligned multi-sortie survey with per-UAV manifest spawn returns."""
    geometry = geometry or wg.WorldGeometry()
    vehicles = manifest.get('vehicles', [])
    uav_ids = [int(v['sysid']) for v in vehicles]
    if len(uav_ids) != meity.UAV_COUNT or len(set(uav_ids)) != len(uav_ids):
        raise SurveyIntegrationError('manifest must provide four unique SYSIDs')
    gcs = tuple(float(v) for v in (gcs_pose or CENTER_ENU))
    if spawns is None:
        spawns = {}
        for vehicle in vehicles:
            spawn = vehicle.get('spawn_enu')
            if isinstance(spawn, (list, tuple)) and len(spawn) >= 2:
                spawns[int(vehicle['sysid'])] = (float(spawn[0]), float(spawn[1]))
    launch_spawns = {uid: tuple(float(v) for v in spawns.get(uid, gcs)[:2])
                     for uid in uav_ids}
    grid = forest.full_forest_grid(geometry, lane_spacing_m=LANE_SPACING_M,
                                   overlap_fraction=OVERLAP_FRACTION)
    allocations = allocate_sorties(uav_ids, grid, center=CENTER_ENU,
                                   spawns=launch_spawns)
    sites = []
    for roi in gt.get('rois', []):
        marker = roi.get('marker', {})
        site_id = roi.get('id')
        enu = roi.get('enu')
        try:
            appear_s = float(roi.get('appear_s'))
        except (TypeError, ValueError):
            continue
        if not isinstance(site_id, str) or not site_id or not isinstance(enu, list) or len(enu) < 2:
            continue
        if not 0.0 <= appear_s <= MISSION_DEADLINE_S:
            continue
        sites.append({'site_id': site_id, 'appear_s': appear_s,
                      'enu': (float(enu[0]), float(enu[1])),
                      'aruco_id': marker.get('aruco_id')})
    if len(sites) != meity.POI_COUNT:
        raise SurveyIntegrationError(f'scenario must contain {meity.POI_COUNT} POIs')
    revisits = schedule_revisits(sites, allocations, center=CENTER_ENU,
                                 spawns=launch_spawns)
    revisit_by_id = {e['site_id']: e for e in revisits['entries']}
    poi_plan = []
    for site in sites:
        entry = revisit_by_id[site['site_id']]
        poi_plan.append({'site_id': site['site_id'], 'appear_s': site['appear_s'],
                         'kind': 'RANDOM_TIMED_POI',
                         'feasible': entry['feasible'],
                         'assigned_uav': entry['assigned_uav'],
                         'visit_s': entry['visit_s'],
                         'reason': entry['reason'],
                         'report_sla_s': meity.REPORT_SLA_S})
    return {'grid': grid, 'allocations': allocations, 'revisits': revisits,
            'poi_plan': poi_plan, 'spawn_points': launch_spawns,
            'gcs_pose': gcs, 'altitude_m': SEARCH_ALTITUDE_M,
            'max_altitude_m': MAX_ALTITUDE_M, 'speed_ms': SPEED_MS,
            'reserve_fraction': RESERVE_FRACTION,
            'mission_deadline_s': MISSION_DEADLINE_S,
            'report_sla_s': meity.REPORT_SLA_S,
            'return_to_spawn': True, 'rtl': False,
            'claimed_complete_coverage': False,
            'source': meity.SOURCE}


def accounting(executed_waypoints: list[tuple[float, float]], *,
               geometry: Any = None) -> dict:
    geometry = geometry or wg.WorldGeometry()
    grid = forest.full_forest_grid(geometry, lane_spacing_m=LANE_SPACING_M,
                                   overlap_fraction=OVERLAP_FRACTION)
    return forest.coverage_accounting(grid, executed_waypoints)
