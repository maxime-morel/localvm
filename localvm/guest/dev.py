#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Session-local entry point for the project's configured VM adapter."""
import json
from pathlib import Path
import sys

from sandbox_commands import main


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in ('engine', 'build', 'test', 'serve', 'health'):
        raise SystemExit('usage: python3 dev.py engine|build|test|serve|health')
    data = json.loads(Path(__file__).with_name('session.json').read_text())
    sys.argv = [sys.argv[0], sys.argv[1], data['workdir'], data['host_engine'], json.dumps(data['adapter'])]
    main()
