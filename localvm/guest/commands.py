#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Generic argv adapter: executes only inside the VM, never on the operator host."""
import json
import os
import subprocess
import sys

from sandbox_guest_common import engine


def main():
    action, workdir, host_engine, raw = sys.argv[1:5]
    # Every action checks the engine first; only 'engine' reports it, for the host to summarize.
    facts = engine(host_engine)
    if action == 'engine':
        print(json.dumps(facts))
        return
    adapter = json.loads(raw)
    if action not in adapter:
        raise SystemExit(f'no adapter.{action} in the project configuration')
    command = adapter[action]
    timeout = adapter['serve_timeout'] if action == 'serve' else 1800
    # No shell expansion, configuration sourcing or host environment files.
    env = {k: v for k, v in os.environ.items() if k.upper() in {'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY'}}
    env.update(PATH='/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', HOME='/home/agent',
               DOCKER_HOST='unix:///var/run/docker.sock', COMPOSE_ENV_FILES='/dev/null',
               COMPOSE_DISABLE_ENV_FILE='true', GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
    try:
        subprocess.run(command, cwd=workdir, env=env, check=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        hint = ('; start the app in the background (docker compose up -d, nohup ... &), or raise adapter.serve_timeout'
                if action == 'serve' else '')
        raise SystemExit(f'{action} did not return within {timeout} s{hint}') from None


if __name__ == '__main__':
    main()
