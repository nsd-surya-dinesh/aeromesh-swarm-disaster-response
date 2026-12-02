#!/usr/bin/env python3
"""Secure operator-managed Gemini credential resolver (presence only).

The credential VALUE is never printed, logged, hashed, or written to source.
Supported sources, in order:
  1. `GEMINI_API_KEY` / `GOOGLE_API_KEY` environment variable (already present).
  2. `SS_GEMINI_KEY_FILE` environment variable naming an operator-managed file
     outside the repository. The file is read at call time and its contents
     are returned only to the SDK client constructor.
"""
from __future__ import annotations

import os
from pathlib import Path

KEY_ENV = 'GEMINI_API_KEY'
ALT_KEY_ENV = 'GOOGLE_API_KEY'
FILE_ENV = 'SS_GEMINI_KEY_FILE'


class CredentialResolutionError(RuntimeError):
    pass


def source() -> str:
    if os.environ.get(KEY_ENV) or os.environ.get(ALT_KEY_ENV):
        return 'ENVIRONMENT_VARIABLE'
    if os.environ.get(FILE_ENV):
        return 'OPERATOR_MANAGED_FILE'
    return 'NOT_AVAILABLE'


def present() -> bool:
    """Presence check only; never reveals or validates the value."""
    if os.environ.get(KEY_ENV) or os.environ.get(ALT_KEY_ENV):
        return True
    name = os.environ.get(FILE_ENV)
    if not name or not isinstance(name, str):
        return False
    try:
        path = Path(name)
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def resolve() -> str:
    """Return the credential to the SDK caller only. Never log the result."""
    value = os.environ.get(KEY_ENV) or os.environ.get(ALT_KEY_ENV)
    if value:
        return value
    name = os.environ.get(FILE_ENV)
    if not name:
        raise CredentialResolutionError('approved credential unavailable')
    try:
        path = Path(name)
        if not path.is_file():
            raise CredentialResolutionError('operator credential file unavailable')
        value = path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise CredentialResolutionError('operator credential file unreadable') from exc
    if not value:
        raise CredentialResolutionError('operator credential file empty')
    return value
