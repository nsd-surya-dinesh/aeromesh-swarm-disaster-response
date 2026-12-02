#!/usr/bin/env python3
"""SS-owned default-disabled wrappers for the official uavsim lifecycle.

No subprocess is launched while disabled. No organizer file is edited. These
wrappers only construct/validate official commands and would invoke the
organizer-owned CLI only after explicit future authorization.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

UAVSIM_CLI = Path('/home/surya/pushpak_native/uavsim/bin/uavsim')
SCENARIO = Path('/home/surya/pushpak_native/uavsim/scenarios/forest_rescue.yaml')
SCENARIO_SHA256 = '05300bc490a3ed87302bfad1a6a816d7abf2f830c10cc23c919595f4de4d1e0a'
LIFECYCLE_ENABLED = False


class LifecycleError(RuntimeError):
    pass


def validate_scenario(path: str | Path = SCENARIO) -> dict:
    target = Path(path)
    if not target.is_file():
        raise LifecycleError('scenario missing')
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest != SCENARIO_SHA256:
        raise LifecycleError('scenario SHA256 mismatch')
    return {'path': str(target), 'sha256': digest}


def plan_cmd(path: str | Path = SCENARIO) -> list[str]:
    validate_scenario(path)
    return [str(UAVSIM_CLI), 'plan', str(path)]


def up_cmd(path: str | Path = SCENARIO, *, team: str, seed: int | None = None) -> list[str]:
    validate_scenario(path)
    if not isinstance(team, str) or not team:
        raise LifecycleError('team name required')
    cmd = [str(UAVSIM_CLI), 'up', str(path), '--team', team]
    if seed is not None:
        if int(seed) < 0:
            raise LifecycleError('seed must be non-negative')
        cmd += ['--seed', str(int(seed))]
    return cmd


def down_cmd(path: str | Path = SCENARIO) -> list[str]:
    validate_scenario(path)
    return [str(UAVSIM_CLI), 'down', str(path)]


def review_cmd(log: str | Path | None = None) -> list[str]:
    cmd = [str(UAVSIM_CLI), 'review']
    if log is not None:
        cmd.append(str(log))
    return cmd


def _run(cmd: list[str], timeout_s: int) -> dict:
    if not LIFECYCLE_ENABLED:
        raise LifecycleError('uavsim lifecycle wrappers disabled')
    result = subprocess.run(cmd, check=False, capture_output=True, text=True,
                            timeout=timeout_s)
    return {'command': cmd, 'returncode': result.returncode,
            'stdout': result.stdout[:2000], 'stderr': result.stderr[:2000]}


def plan(path: str | Path = SCENARIO, timeout_s: int = 120) -> dict:
    return _run(plan_cmd(path), timeout_s)


def up(path: str | Path = SCENARIO, *, team: str, seed: int | None = None,
       timeout_s: int = 600) -> dict:
    return _run(up_cmd(path, team=team, seed=seed), timeout_s)


def down(path: str | Path = SCENARIO, timeout_s: int = 300) -> dict:
    return _run(down_cmd(path), timeout_s)


def review(log: str | Path | None = None, timeout_s: int = 300) -> dict:
    return _run(review_cmd(log), timeout_s)
