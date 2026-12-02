#!/usr/bin/env python3
"""SS-owned reusable terrain acquisition interface (offline safe).

Terrain acquisition is kept separate from ENU projection. The current official
world exposes no depth/range sensor and no independently approved terrain
reference; this module therefore reports TERRAIN_INPUT_UNAVAILABLE rather than
inventing an elevation or using flat visual ground geometry as mission input.

No socket, process, MAVLink command, simulator ground truth or hidden world
state is read. Future depth/LiDAR/multi-ray/fused providers can implement the
same protocol without changing the ENU layer.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import r1_dynamic_terrain_enu as dyn

OPTIN_ENV = 'SS_TERRAIN_PROVIDER_ENABLED'
REFERENCE_FILE_ENV = 'SS_TERRAIN_REFERENCE_FILE'
REFERENCE_JSON_ENV = 'SS_TERRAIN_REFERENCE_JSON'
CLASSIFICATION = 'SS_APPROVED_TERRAIN_PROVIDER'
UNAVAILABLE = 'TERRAIN_INPUT_UNAVAILABLE'
INTEGRITY_FIELDS = ('x', 'y', 'z', 'uncertainty_m', 'source',
                    'observed_at_wall', 'max_age_s', 'provenance')


class TerrainProviderError(RuntimeError):
    pass


class TerrainProvider(Protocol):
    """Reusable interface: acquisition only, no projection or truth access."""

    source_id: str

    def sample(self, x: float, y: float, at_wall: float) -> dict:
        """Return an approved TerrainSample at (x, y) and wall time."""
        ...

    def update(self, samples: list[dict]) -> dict:
        """Install a new approved sample epoch; fail closed on invalid input."""
        ...

    def integrity_digest(self) -> str:
        """SHA256 of the currently approved sample set."""
        ...


@dataclass(frozen=True)
class TerrainSample:
    x: float
    y: float
    z: float
    uncertainty_m: float
    source_identity: str
    provenance: str
    observed_at_wall: float
    valid_from_wall: float
    valid_to_wall: float
    integrity_sha256: str
    approval_status: str = 'OPERATOR_APPROVED'
    ground_truth_read: bool = False

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sample_integrity_sha256(sample: dict) -> str:
    """Integrity digest over the operator-declared sample payload."""
    if not isinstance(sample, dict):
        raise TerrainProviderError('terrain sample not an object')
    missing = [field for field in INTEGRITY_FIELDS if field not in sample]
    if missing:
        raise TerrainProviderError('terrain sample integrity fields missing')
    return hashlib.sha256(_canonical({field: sample[field] for field in INTEGRITY_FIELDS})).hexdigest()


def _validated_field(samples: list[dict], now_wall: float) -> dyn.TerrainField:
    """Validate every sample and build the existing approved TerrainField."""
    if not isinstance(samples, list) or not samples:
        raise TerrainProviderError('terrain samples missing')
    checked = []
    for sample in samples:
        if not isinstance(sample, dict):
            raise TerrainProviderError('terrain sample not an object')
        declared = sample.get('sha256')
        actual = sample_integrity_sha256(sample)
        if (not isinstance(declared, str) or declared.lower() != actual):
            raise TerrainProviderError('terrain sample integrity hash mismatch')
        if not isinstance(sample.get('provenance'), str) or not sample['provenance'].strip():
            raise TerrainProviderError('terrain provenance missing')
        checked.append(dict(sample))
    try:
        return dyn.TerrainField(checked, now_wall=now_wall)
    except dyn.DynamicTerrainError as exc:
        raise TerrainProviderError(str(exc)) from exc


class ApprovedSampleTerrainProvider:
    """TerrainProvider backed exclusively by operator-approved sample data."""

    def __init__(self, samples: list[dict], *, now_wall: float,
                 source_identity: str = 'OPERATOR_APPROVED_TERRAIN_REFERENCE'):
        if not isinstance(source_identity, str) or not source_identity.strip():
            raise TerrainProviderError('source identity missing')
        self.source_id = source_identity
        self._now_wall = float(now_wall)
        self._field = _validated_field(samples, self._now_wall)
        self._samples = list(samples)

    def sample(self, x: float, y: float, at_wall: float) -> dict:
        result = self._field.sample(x, y, at_wall)
        indices = result['sample_indices']
        base = self._samples[indices[0]] if indices else self._samples[0]
        at = float(at_wall)
        return TerrainSample(
            x=float(x), y=float(y), z=result['z'],
            uncertainty_m=result['uncertainty_m'],
            source_identity=self.source_id,
            provenance=str(base.get('provenance', '')),
            observed_at_wall=float(base.get('observed_at_wall', at)),
            valid_from_wall=at - float(base.get('max_age_s', 0.0)),
            valid_to_wall=at,
            integrity_sha256=result['reference_sha256'],
            ground_truth_read=False,
        ).to_dict()

    def update(self, samples: list[dict]) -> dict:
        """Replace the sample epoch only after full validation; fail closed."""
        candidate = _validated_field(samples, self._now_wall)
        self._field = candidate
        self._samples = list(samples)
        return {'status': 'TERRAIN_UPDATED', 'source_id': self.source_id,
                'integrity_digest': self.integrity_digest(),
                'sample_count': len(self._samples)}

    def integrity_digest(self) -> str:
        return self._field.reference_sha256


def current_world_availability(*, env: dict | None = None) -> dict:
    """Report whether this world has a legitimate approved terrain source.

    Only operator-supplied reference files/environment are considered. World
    geometry, collision shapes, visual terrain and hidden simulator state are
    never inspected as mission input.
    """
    source = os.environ if env is None else env
    name = source.get(REFERENCE_FILE_ENV)
    inline = source.get(REFERENCE_JSON_ENV)
    if not name and not inline:
        return {
            'status': UNAVAILABLE,
            'missing_input': ('operator-approved terrain reference samples: no '
                              'approved depth/range sensor and no approved terrain '
                              'reference file; set SS_TERRAIN_REFERENCE_FILE or '
                              'SS_TERRAIN_REFERENCE_JSON with validated samples'),
            'fixed_height_used': False, 'ground_truth_read': False,
            'coordinates_invented': False,
        }
    try:
        if inline:
            doc = json.loads(inline)
        else:
            doc = json.loads(Path(name).read_text(encoding='utf-8'))
        samples = doc.get('samples') if isinstance(doc, dict) else None
        source_identity = doc.get('source_identity') if isinstance(doc, dict) else None
        if not samples or not source_identity:
            return {'status': UNAVAILABLE,
                    'missing_input': 'terrain reference requires samples and source_identity',
                    'fixed_height_used': False, 'ground_truth_read': False}
        provider = ApprovedSampleTerrainProvider(
            samples, now_wall=__import__('time').time(),
            source_identity=source_identity)
        return {'status': 'TERRAIN_AVAILABLE', 'source_id': provider.source_id,
                'integrity_digest': provider.integrity_digest(),
                'fixed_height_used': False, 'ground_truth_read': False}
    except Exception as exc:
        return {'status': UNAVAILABLE,
                'missing_input': 'invalid terrain reference: ' + type(exc).__name__,
                'fixed_height_used': False, 'ground_truth_read': False}
