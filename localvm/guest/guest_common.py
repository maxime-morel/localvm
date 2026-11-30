# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""VM-side Docker configuration check shared by adapters; a consistency check, not an attestation."""
import json
import os
from pathlib import Path
import subprocess


def engine(host_id: str) -> dict:
    if any(k.startswith(('DOCKER_', 'COMPOSE_')) and v for k, v in os.environ.items()):
        raise RuntimeError('external Docker selector refused')
    if not Path('/var/run/docker.sock').is_socket():
        raise RuntimeError('internal Docker socket missing; no host fallback')
    result = subprocess.run(['docker', '--host', 'unix:///var/run/docker.sock', 'info', '--format', '{{json .}}'],
                            check=True, capture_output=True, text=True, timeout=30)
    actual = json.loads(result.stdout)
    if not actual.get('ID'):
        raise RuntimeError('internal Docker engine has no identity')
    if host_id and actual['ID'] == host_id:
        raise RuntimeError('guest reaches the host Docker engine; refusing')
    return {'internal_engine': actual['ID'], 'name': actual['Name'],
            'host_engine_different': True if host_id else 'not compared (no readable host Docker)'}
