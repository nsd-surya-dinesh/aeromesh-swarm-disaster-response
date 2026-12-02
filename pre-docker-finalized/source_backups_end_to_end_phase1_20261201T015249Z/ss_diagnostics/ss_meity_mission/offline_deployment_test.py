#!/usr/bin/env python3
"""Static SS-owned deployment validation. No Docker daemon/build/network use."""
import ast
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

BASE = Path('/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
DEP = BASE / 'deployment'
OUT = Path('/home/surya/pushpak_native/final_evidence/ss_deployment_static_20261126_production_pipeline_source_closure.json')
results = []


def check(name, fn):
    try:
        results.append((name, 'PASS', fn() or {}))
    except Exception as exc:
        results.append((name, 'FAIL', repr(exc)))


def t_dockerfile():
    text = (DEP / 'Dockerfile').read_text()
    assert re.search(r'^FROM python:3\.12\.11-slim@sha256:[0-9a-f]{64}$', text, re.M)
    assert 'install -d -o ssmeity -g ssmeity /evidence' in text
    assert 'USER ssmeity' in text and 'STOPSIGNAL SIGTERM' in text
    assert 'PHYSICAL_ENABLED=false' in text and 'COMMAND_ENABLE=false' in text
    assert 'DRY_RUN=true' in text
    assert not re.search(r'\b(apt-get|pip3?|curl|wget)\b', text)
    assert 'RUN --mount=type=bind,source=.,target=/src,readonly' in text
    modules = ['external_gcs_receiver.py', 'transfer_protocol.py', 'relay_node.py',
               'gcs_config.py', 'clock_sync.py', 'delivery_evidence.py']
    assert all('/src/%s' % name in text for name in modules)
    assert not re.search(r'^COPY\\s', text, re.M)
    return {'base_digest_pinned': True, 'non_root_evidence_owner': True,
            'copied_modules': modules, 'copy_layer_eliminated': True}


def t_effective_ignore():
    text = (DEP / 'Dockerfile.dockerignore').read_text().splitlines()
    active = [line.strip() for line in text if line.strip() and not line.lstrip().startswith('#')]
    assert active[0] == '**'
    assert set(active[1:]) == {'!external_gcs_receiver.py', '!transfer_protocol.py',
                               '!relay_node.py', '!gcs_config.py', '!clock_sync.py',
                               '!delivery_evidence.py'}
    assert 'Dockerfile.dockerignore' in (DEP / '.dockerignore').read_text()
    return {'effective_ignore': 'Dockerfile.dockerignore', 'allowlisted_modules': 6}


def t_compose():
    cfg = yaml.safe_load((DEP / 'compose.yaml').read_text())
    assert cfg['name'] == 'ss-meity-complete-acceptance'
    services = cfg['services']
    assert all(service['platform'] == 'linux/amd64' for service in services.values())
    assert all(service['pull_policy'] == 'never' for service in services.values())
    assert 'build' in services['gcs'] and 'build' not in services['relay1']
    assert services['gcs']['build']['provenance'] is False
    assert services['gcs']['build']['sbom'] is False
    assert services['gcs']['build']['args']['SOURCE_DATE_EPOCH'] == '1795651200'
    assert set(services) == {'gcs', 'relay1', 'relay2'}
    assert 'ports' not in services['gcs'] and 'ports' not in services['relay1']
    assert len(services['relay2']['ports']) == 1
    assert '127.0.0.1' in services['relay2']['ports'][0]
    assert 'CONTAINER_INTEGRATION' in services['gcs']['command']
    assert 'SS_CONTAINER_ACCEPTANCE_GCS' in services['gcs']['command']
    for name in ('relay1', 'relay2'):
        assert 'POSITIONS_JSON_B64' in services[name]['environment']
        assert '--positions-json' not in services[name]['command']
        assert 'CONTAINER_INTEGRATION' in services[name]['command']
    for name, service in services.items():
        assert service['restart'] == 'no'
        assert service['init'] is True and service['read_only'] is True
        assert service['cap_drop'] == ['ALL']
        assert service['stop_grace_period'] == '30s'
        assert service['healthcheck']['start_period'] == '5s'
        assert service['environment']['PHYSICAL_ENABLED'] == 'false'
        assert service['environment']['COMMAND_ENABLE'] == 'false'
        assert service['environment']['DRY_RUN'] == 'true'
        assert 'volumes' in service
    assert all(net.get('internal') is True for net in cfg['networks'].values())
    assert set(services['gcs']['networks']) == {'relay1-gcs'}
    assert set(services['relay1']['networks']) == {'relay1-gcs', 'relay1-relay2'}
    assert set(services['relay2']['networks']) == {'relay1-relay2'}
    durations = {name: int(service['command'][-1].split(':-')[1].rstrip('}'))
                 for name, service in services.items()}
    assert durations['relay2'] < durations['relay1'] < durations['gcs']
    return {'services': sorted(services), 'internal_networks': sorted(cfg['networks']),
            'ingress': 'relay2_loopback_only', 'durations': durations}


def t_python_sources_and_safety():
    for name in ('external_gcs_receiver.py', 'transfer_protocol.py', 'relay_node.py',
                 'gcs_config.py', 'clock_sync.py', 'delivery_evidence.py'):
        ast.parse((BASE / name).read_text())
    forbidden = ('pymavlink', 'MAVLink', 'arm(', 'takeoff(', 'set_mode_apm(')
    for name in ('external_gcs_receiver.py', 'relay_node.py'):
        text = (BASE / name).read_text()
        assert not any(token in text for token in forbidden)
    sums = DEP / 'SOURCE_SHA256SUMS'
    if sums.exists():
        for line in sums.read_text().splitlines():
            digest, name = line.split(None, 1)
            name = name.strip()
            actual = hashlib.sha256((BASE / name).read_bytes()).hexdigest()
            assert actual == digest, name
    verifier = (DEP / 'verify_external_evidence_bundle.py').read_text()
    assert not any(token in verifier for token in (
        'from clock_sync', 'from delivery_evidence', 'from gcs_config',
        'from transfer_protocol', 'import gcs_transport', 'import pipeline'))
    assert 'verify_external_evidence_bundle.py' not in (DEP / 'Dockerfile').read_text()
    assert 'verify_external_evidence_bundle.py' not in (DEP / 'Dockerfile.dockerignore').read_text()
    assert 'BEGIN PRIVATE KEY' not in verifier
    return {'ast_valid': True, 'actuation_path_found': False,
            'source_manifest_verified': sums.exists(),
            'standalone_verifier_no_production_imports': True,
            'verifier_absent_from_runtime_image': True}


def t_no_embedded_credentials():
    files = [DEP / 'Dockerfile', DEP / 'compose.yaml', DEP / 'README.md']
    pattern = re.compile(r'(?i)(password|api[_-]?key|secret|token)\s*[:=]\s*[^\s${]+')
    for path in files:
        assert not pattern.search(path.read_text()), path.name
    return {'embedded_credentials': False}


for name, fn in [
    ('dockerfile_digest_ownership_safety', t_dockerfile),
    ('effective_build_context_ignore', t_effective_ignore),
    ('compose_network_health_lifecycle', t_compose),
    ('python_ast_and_no_actuation', t_python_sources_and_safety),
    ('no_embedded_credentials', t_no_embedded_credentials),
]:
    check(name, fn)

OUT.write_text(json.dumps([{'name': n, 'status': s, 'detail': d}
                           for n, s, d in results], indent=2, sort_keys=True))
for name, status, detail in results:
    print(status, name, detail)
print('TOTAL', len(results), 'PASS', sum(1 for _, s, _ in results if s == 'PASS'),
      'FAIL', sum(1 for _, s, _ in results if s == 'FAIL'))
if any(s != 'PASS' for _, s, _ in results):
    raise SystemExit(1)
