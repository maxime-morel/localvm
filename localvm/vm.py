# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Trusted host helpers around the Docker Sandboxes CLI (sbx v0.56.0 or later).

They run from this checkout, never from agent-produced files. No host Docker
mutation, environment-file lifecycle, MCP gateway or unreviewed change reaches the host.
"""
from __future__ import annotations

import codecs
import json
import os
from pathlib import Path
import platform
import re
import selectors as io_selectors
import shutil
import socket
import subprocess
import time
import unicodedata

from localvm.snapshot import Refusal, clean_env

PACKAGE = Path(__file__).resolve().parent
GUEST = PACKAGE / 'guest'
CONTROL_CWD = PACKAGE  # Replaced by the validated private state directory.
SNAPSHOT_WORK = '/home/agent/workspace'
# sbx --clone mounts the repository here read-only and clones it at the host path.
CLONE_SOURCE = '/run/sandbox/source'
# The oldest release this contract was verified with; later ones are accepted, earlier ones refused.
MINIMUM = (0, 56, 0)
# Destinations the official kits need for the agents themselves (observed with sbx 0.55.0).
PROVIDERS = {'codex': {'api.openai.com:443', 'openai.com:443', 'auth.openai.com:443',
                       'chatgpt.com:443', 'files.openai.com:443', 'releases.openai.com:443'},
             'claude': {'api.anthropic.com:443', 'platform.claude.com:443',
                        'claude.com:443', 'downloads.claude.ai:443'}}
BLOCKED_KIT = {'codex': set(), 'claude': {'mcp-proxy.anthropic.com:443', 'bridge.claudeusercontent.com:443'}}
# Rules the official kits add themselves (observed in `sbx policy ls` with sbx 0.55.0).
KIT_DOWNLOADS = {'api.github.com:443', 'github.com:443', 'release-assets.githubusercontent.com:443',
                 'codeload.github.com:443', 'dhi.io:80', 'deb.debian.org:80'}
OUTPUT_LIMIT = 32 * 1024**2
SETTINGS = {'ssh.agentForwardingEnabled': 'false', 'ssh.agentSocketPath': '',
            'browser.enabled': 'false', 'clipboard.imagePaste': 'false', 'clipboard.textCopy': 'false',
            'claude.chrome': 'false', 'claude.remoteControl': 'false',
            'env.rememberHostCommands': 'false', 'telemetry.disabled': 'true',
            'mounts.allowSensitiveState': 'false', 'clone.originFromSource': 'false',
            'secret.allowPlaintextHTTP': 'none'}


class CommandFailed(Refusal):
    """The command ran to completion and reported an error: unlike a timeout, it is no longer acting."""


def terminal_text(text):
    """Render untrusted text without terminal escapes, OSC clipboard or bidi controls."""
    return ''.join(c if c in '\n\t' or not unicodedata.category(c).startswith('C')
                   else f'\\u{ord(c):04x}' for c in text)


def run(args, *, capture=True, timeout=60, cwd=None, interactive=False,
        stdout_file=None, output_limit=None):
    if output_limit is None:
        output_limit = OUTPUT_LIMIT
    if interactive:
        result = subprocess.run(args, env=clean_env(), cwd=cwd or CONTROL_CWD, timeout=timeout)
        code, output = result.returncode, b''
    else:
        # VM output is untrusted. Drain both pipes with a shared bound instead of
        # buffering arbitrary agent output in the host process. No stdin: codex exec waits for its end.
        with subprocess.Popen(args, env=clean_env(), cwd=cwd or CONTROL_CWD, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            chunks, total = [], 0
            decoders = {pipe: codecs.getincrementaldecoder('utf-8')('replace')
                        for pipe in (process.stdout, process.stderr)}
            deadline = time.monotonic() + timeout
            with io_selectors.DefaultSelector() as monitor:
                monitor.register(process.stdout, io_selectors.EVENT_READ)
                monitor.register(process.stderr, io_selectors.EVENT_READ)
                try:
                    while monitor.get_map():
                        if time.monotonic() >= deadline:
                            raise Refusal('command timed out; no host fallback')
                        for key, _ in monitor.select(timeout=0.2):
                            block = os.read(key.fileobj.fileno(), 65536)
                            if not block:
                                if not capture:
                                    print(terminal_text(decoders[key.fileobj].decode(b'', final=True)), end='', flush=True)
                                monitor.unregister(key.fileobj)
                                continue
                            total += len(block)
                            if total > output_limit:
                                size = (f'{output_limit // 1024**2} MiB' if output_limit >= 1024**2
                                        else f'{output_limit // 1024} KiB')
                                raise Refusal(f'command output exceeds {size}; inspect inside VM')
                            if not capture:
                                print(terminal_text(decoders[key.fileobj].decode(block)), end='', flush=True)
                            elif key.fileobj is process.stdout:
                                if stdout_file is None:
                                    chunks.append(block)
                                else:
                                    stdout_file.write(block)
                    code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                    output = b''.join(chunks)
                except BaseException:
                    process.kill()
                    process.wait()
                    raise
    if code:
        # Never echo output that might include a login URL, token or provider body.
        verb = args[2] if len(args) > 2 and args[1] == '--no-input' else args[1]
        hint = ('if sbx was just upgraded, run sbx daemon restart (it stops the running VMs); '
                'if sbx reported a Docker sign-in or authentication error (401, "failed to decrypt secret"), '
                'its credential refresh failed and a retry may work; if it persists, check sbx diagnose; '
                'otherwise run sbx ls or sbx inspect in your terminal'
                if Path(args[0]).name == 'sbx' else 'run the command in your terminal to see why')
        raise CommandFailed(f'{args[0]} {verb} failed (exit {code}); output withheld; {hint}')
    return output


def sbx(*args, **kwargs):
    return run(['sbx', '--no-input', *args], **kwargs)


def shell(state):
    """bash in the VM, in the agent's working directory. Its exit status is the operator's last
    command (126 and 127 included), not a failure; only 125 means that sbx could not run it.
    The image has no /usr/bin/pager, git's default."""
    args = ['sbx', '--no-input', 'exec', '-it', '-e', 'PAGER=less', '-w', state['workdir'], state['name'], 'bash']
    code = subprocess.run(args, env=clean_env(), cwd=CONTROL_CWD).returncode
    if code == 125:
        raise CommandFailed(f'sbx exec failed (exit {code}); run sbx exec -it {state["name"]} sh in your terminal')


def selectors():
    # The SSH socket is deliberately dropped by clean_env(), not imported.
    # Docker/Compose/sbx overrides are a refusal: they could select another engine.
    bad = [k for k in os.environ if k.startswith(('DOCKER_', 'COMPOSE_', 'SANDBOXES_')) and os.environ[k]]
    if bad:
        raise Refusal('external control environment refused: ' + ', '.join(sorted(bad)))


def port_check(port):
    if not 1024 <= port <= 65535:
        raise Refusal('choose a non-privileged port')
    with socket.socket() as sock:
        try:
            sock.bind(('127.0.0.1', port))
        except OSError as exc:
            raise Refusal(f'loopback port {port} unavailable') from exc


def host_engine():
    """ID of the host Docker Engine if one is readable, so the guest can show it uses another one.

    sbx itself needs no host Docker. Without one (or without access to it), the
    comparison is skipped and reported as such; it was never an attestation.
    """
    if not shutil.which('docker', path=clean_env()['PATH']) or not Path('/var/run/docker.sock').exists():
        return ''
    try:
        return run(['docker', '--host', 'unix:///var/run/docker.sock', 'info', '--format', '{{.ID}}']).decode().strip()
    except Refusal:
        return ''


KVM_FIX = '/dev/kvm must be readable and writable; run sudo usermod -aG kvm "$USER", then log in again'
DISK_MIN = 12 * 1024**3


def disk_free() -> int:
    # sbx keeps VM disks and images under the home directory (~/.local/state/sandboxes).
    return shutil.disk_usage(Path.home()).free


def sbx_version() -> str:
    """The sbx version line, refused when it is older than MINIMUM or unreadable."""
    minimum = 'v' + '.'.join(map(str, MINIMUM))
    if not shutil.which('sbx', path=clean_env()['PATH']):
        raise Refusal(f'sbx is not installed; install sbx {minimum} or later (Ubuntu: package docker-sbx)')
    version = sbx('version').decode().strip()
    found = re.match(r'sbx version v([0-9]+)\.([0-9]+)\.([0-9]+) ', version)
    if not found or tuple(map(int, found.groups())) < MINIMUM:
        raise Refusal(f'localvm needs sbx {minimum} or later; got {terminal_text(version)}')
    return version


def requirements():
    selectors()
    errors = []
    if platform.system() != 'Linux':
        errors.append('localvm supports Linux only')
    if not shutil.which('git', path=clean_env()['PATH']):
        errors.append('git CLI missing')
    if not os.access('/dev/kvm', os.R_OK | os.W_OK):
        errors.append(KVM_FIX)
    if disk_free() < DISK_MIN:
        errors.append('less than 12 GiB free; allow room for VM and private images')
    if errors:
        raise Refusal('; '.join(errors) + '; see localvm doctor')
    return {'sbx': sbx_version(), 'host_engine': host_engine(), 'kvm_rw': True}


def signed_in() -> bool:
    """The sign-in check of sbx's own local diagnosis. Its report is never printed or uploaded."""
    report = json.loads(sbx('diagnose', '--json', timeout=120))
    checks = report.get('checks') if isinstance(report, dict) else None
    if not isinstance(checks, list):
        raise Refusal('unrecognized sbx diagnose schema')
    return any(isinstance(c, dict) and c.get('id') == 'authentication' and c.get('status') == 'pass' for c in checks)


def names():
    return sbx('ls', '-q').decode().splitlines()


def listing() -> dict[str, dict]:
    """sbx ls --json keyed by name, for a read-only overview."""
    entries = json.loads(sbx('ls', '--json'))
    if not isinstance(entries, list):
        raise Refusal('unrecognized sbx ls schema')
    return {e.get('name'): e for e in entries if isinstance(e, dict)}


def settings_fixes() -> list[str]:
    """The command that fixes each sbx host setting that differs from SETTINGS."""
    fixes = []
    for key, expected in SETTINGS.items():
        actual = sbx('settings', 'get', key).decode().strip()
        if key == 'ssh.agentSocketPath' and actual == '-':
            actual = ''
        if actual != expected:
            fixes.append(f'sbx settings set {key} {expected!r}')
    return fixes


def settings_check():
    fixes = settings_fixes()
    if fixes:
        raise Refusal(f'sbx host integrations differ; run {"; ".join(fixes)} (or localvm init-policy on a fresh install)')


def credentials_check(state):
    oauth = global_oauth()
    scoped = inventory(sbx('secret', 'ls', '--sandbox', state['name'], '--json'))
    expected = SERVICE[state['agent']]
    for item in scoped['secrets']:
        if (item.get('service') or item.get('name')) != expected:
            raise Refusal('unexpected instance credential service')
        if dynamic(item):
            raise Refusal('host-command credential sources are not permitted')
        display = item.get('secret') or ''
        if (isinstance(display, str) and display.startswith('(') and display != '(stored)'
                and not re.fullmatch(r'\(oauth [^)]+\)', display)):
            raise Refusal('unrecognized scoped credential source; review on host before use')
    return bool(scoped['secrets']) or expected in oauth


SERVICE = {'claude': 'anthropic', 'codex': 'openai'}
SIGN_IN = {'claude': 'sign in once with /login in a localvm agent claude session',
           'codex': 'run sbx secret set openai --oauth in your terminal'}


def dynamic(value):
    """A credential whose value comes from a host command or a secret manager."""
    if isinstance(value, dict):
        return any((k in ('command', 'ref', 'source_command', 'source_ref') and bool(v))
                   or dynamic(v) for k, v in value.items())
    if isinstance(value, list):
        return any(dynamic(v) for v in value)
    if not isinstance(value, str):
        return False
    return value in ('command', 'ref', 'exec') or bool(re.match(
        r'^\(?\s*(?:command\b|ref\b|exec\b|1password\b|op://|arn:aws:secretsmanager:)', value, re.I))


def inventory(raw: bytes) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict) or not all(isinstance(data.get(k), list) for k in ('secrets', 'custom_secrets')):
        raise Refusal('unrecognized credential inventory schema')
    if data.get('custom_secrets') or data.get('env_only_count'):
        raise Refusal('custom/environment credential sources require operator review')
    return data


def global_oauth() -> set[str]:
    """Provider services with a global subscription sign-in; any other global credential is refused."""
    services = set()
    for item in inventory(sbx('secret', 'ls', '--global', '--json'))['secrets']:
        service = item.get('service') or item.get('name')
        kind = item.get('type') or item.get('auth_type')
        # 0.55.0 renders both keys and OAuth as type=service. Its OAuth label
        # is metadata, not the credential. Never print or persist this field.
        oauth = kind == 'oauth' or (kind == 'service' and
                 bool(re.fullmatch(r'\(oauth [^)]+\)', str(item.get('secret') or ''))))
        if service not in SERVICE.values() or not oauth or dynamic(item):
            raise Refusal('global API/custom credentials refused; only verified provider OAuth can be global')
        services.add(service)
    return services


def identifier(info):
    value = info.get('id') or info.get('ID')
    if not isinstance(value, str) or not value:
        raise Refusal('unrecognized sbx inspect identity schema')
    return value


def require_agent_auth(state, session=False):
    """Claude signs in with /login inside its own session (sbx 0.56.0 has no host OAuth for it)."""
    if not credentials_check(state):
        if state['agent'] == 'claude' and session:
            return
        raise Refusal(f'no provider credential; {SIGN_IN[state["agent"]]}')
    info = json.loads(sbx('inspect', state['name'], '--json'))
    if state['agent'] == 'codex' and str(info.get('auth_mode') or '').startswith('oauth'):
        code = ('import pathlib,tomllib,json; p=pathlib.Path.home()/".codex/config.toml"; '
                'd=tomllib.loads(p.read_text()) if p.exists() else {}; '
                'print(json.dumps(d.get("model_provider")))')
        if json.loads(guest(state, 'python3', '-c', code)) != 'sandboxd':
            raise Refusal('Codex VM was initialized before OAuth or its provider changed; '
                          'review its work and prepare a new name after login; nothing is overwritten')


def save(directory, state):
    temporary = directory / 'state.tmp'
    temporary.write_text(json.dumps(state, indent=2) + '\n')
    temporary.replace(directory / 'state.json')


def owned(directory, state):
    if state['name'] not in names():
        raise Refusal('managed VM absent; state kept, no automatic recreation; prepare a new name')
    info = json.loads(sbx('inspect', state['name'], '--json'))
    if not state.get('id') or identifier(info) != state['id']:
        raise Refusal('name belongs to a foreign instance; refusing mutation')
    return info


def expected_mounts(state) -> list[dict]:
    """Snapshot mounts nothing; clone mounts exactly the repository, read-only."""
    if state['mode'] == 'snapshot':
        return []
    return [{'container_target': CLONE_SOURCE, 'host_path': state['repo'], 'read_only': True}]


def envelope(directory, state):
    info = owned(directory, state)
    if state.get('resources') and (info.get('cpus') != state['resources']['cpus']
                                  or info.get('memory') != state['resources']['memory']):
        raise Refusal('VM resources differ from the project envelope')
    if (info.get('host_mounts') != expected_mounts(state) or info.get('runtime_mounts') != []
            or info.get('mcp_mode') != 'static' or info.get('mcp_servers') != []):
        raise Refusal('VM mounts or MCP differ from the authorized envelope')
    if info.get('effective_working_dir') != state['workdir']:
        raise Refusal('VM working directory differs from the authorized envelope')
    if state.get('image_digest') and info.get('image_digest') != state['image_digest']:
        raise Refusal('VM image changed outside the launcher')
    policy_check(state)
    policy = json.loads(sbx('policy', 'ls', state['name'], '--json'))
    if not isinstance(policy, dict) or not isinstance(policy.get('rules'), list):
        raise Refusal('unrecognized instance policy schema')
    denied = {resource for rule in policy['rules'] if rule.get('decision') == 'deny'
              and rule.get('resource_type') == 'network' and rule.get('scope') == 'sandbox:' + state['name']
              for resource in rule.get('resources', [])}
    if not BLOCKED_KIT[state['agent']] <= denied:
        raise Refusal('unwanted kit integrations must have explicit instance deny rules')
    check_network_grants(state, policy['rules'], denied)
    # Stopped VMs report no ports (no key at all in 0.55.0).
    # Start without an agent and check the actual binding before any development
    # command or model session. In clone mode, the start also restores the host remote.
    if info.get('state') == 'stopped' and info.get('ports') is None:
        sbx('run', '-d', '--name', state['name'], timeout=180)
        print(f'started the stopped VM {state["name"]}')
        info = owned(directory, state)
    if info.get('ports') != [f"127.0.0.1:{state['port']}->{state['guest_port']}/tcp4"]:
        raise Refusal('VM ports differ from the authorized loopback binding')
    return info


def udp_check(state):
    if state['network']['udp']:
        for key in ('platform.allowExperimentalFeatures', 'feature.udp-egress'):
            if sbx('settings', 'get', key).decode().strip() != 'true':
                raise Refusal(f'UDP requested but {key} is off; enable it explicitly with: '
                              f'sbx settings set {key} true (installation-wide feature; no rules are added)')


def check_network_grants(state, rules, denied):
    opened = state['network']['mode'] == 'open'
    allowed = set(state['network']['allow']) | PROVIDERS[state['agent']] | KIT_DOWNLOADS
    protocols = {'net:connect:tcp'} | ({'net:connect:udp'} if state['network']['udp'] else set())
    covered = set()
    for rule in rules:
        if rule.get('decision') != 'allow' or rule.get('resource_type') not in ('network', 'http'):
            continue
        resources = set(rule.get('resources', [])) - denied
        actions = set(rule.get('actions', []))
        broad = opened and rule.get('scope') == 'sandbox:' + state['name'] and resources == {'**'}
        if (rule.get('resource_type') != 'network'
                or not (broad or resources <= allowed)
                or not actions or not actions <= (protocols if broad else {'net:connect:tcp'})):
            raise Refusal('unexpected VM network grant; review policy on host')
        if broad:
            covered |= actions
    if opened and not protocols <= covered:
        raise Refusal('open network grant missing; run localvm agent to restore the configured instance rules')
    udp_check(state)


def guest(state, *command, capture=True, timeout=120, workdir=None, output_limit=None):
    # Every command executes in sbx, never in host Docker. No fallback path.
    return sbx('exec', *(['-w', workdir] if workdir else []), state['name'], *command, capture=capture,
               timeout=timeout, output_limit=output_limit)


def development(state, adapter, action, capture=False):
    """Run an adapter action in the VM after its engine check; 'engine' returns the check's JSON.
    The guest enforces the command's own timeout; the margin covers the copies and the engine check."""
    sbx('cp', str(GUEST / 'guest_common.py'), state['name'] + ':/tmp/sandbox_guest_common.py')
    sbx('cp', str(GUEST / 'commands.py'), state['name'] + ':/tmp/sandbox-commands.py')
    timeout = adapter['serve_timeout'] if action == 'serve' else 1800
    return guest(state, 'python3', '/tmp/sandbox-commands.py', action, state['workdir'], state.get('host_engine', ''),
                 json.dumps(adapter), capture=capture, timeout=timeout + 100)


def policy_check(state):
    # Reject unsafe installation-wide grants before adding any scoped grants.
    # A policy decision sample alone cannot prove a restrictive global allowlist.
    overview = json.loads(sbx('policy', 'ls', '--json'))
    if not isinstance(overview, dict) or not isinstance(overview.get('rules'), list):
        raise Refusal('unrecognized policy JSON schema')
    rules = overview['rules']
    if not any(r.get('id') == 'default-deny-all' and r.get('decision') == 'deny' for r in rules):
        raise Refusal('deny-all fallback missing; run localvm init-policy on an sbx install with no VM')
    # Mount-governance permissions do not expose any path in a mountless VM.
    # Scoped grants for another VM do not widen this VM's network.
    if any(r.get('decision') == 'allow' and r.get('resource_type') in ('network', 'http')
           and r.get('scope') == 'global' for r in rules):
        raise Refusal('existing local allow rules require operator review; no global reset or widening')


def create_guard(directory, state):
    """Validate creation/resumption; lifecycle sequencing lives in bin/localvm."""
    if not state.get('id') and state.get('phase') == 'creating':
        raise Refusal('incomplete creation (interrupted, timed out, or sbx left something behind); manual '
                      'recovery required (docs/troubleshooting.md: "Recovering an interrupted creation"); '
                      'no adoption or retry')
    facts = requirements()
    settings_check()
    udp_check(state)
    authenticated = credentials_check(state)
    if state.get('id'):
        owned(directory, state)
        policy_check(state)
        return facts
    if state['name'] in names():
        raise Refusal('name already exists outside localvm; refusing adoption; prepare another name')
    if state['agent'] == 'codex' and not authenticated:
        raise Refusal('connect ChatGPT OAuth before creating a Codex VM (sbx secret set openai --oauth)')
    policy_check(state)
    port_check(state['port'])
    return facts


def sync_network(state):
    """Add only missing instance rules; never duplicate kit/global grants or reset policies."""
    udp_check(state)
    policy = json.loads(sbx('policy', 'ls', state['name'], '--json'))
    existing = {resource for rule in policy['rules']
                if rule.get('decision') == 'allow' and rule.get('resource_type') == 'network'
                for resource in rule.get('resources', [])}
    if state['network']['mode'] == 'open':
        for protocol in ('tcp', 'udp') if state['network']['udp'] else ('tcp',):
            if not any(r.get('scope') == 'sandbox:' + state['name'] and r.get('decision') == 'allow'
                       and r.get('resource_type') == 'network' and r.get('resources') == ['**']
                       and f'net:connect:{protocol}' in r.get('actions', []) for r in policy['rules']):
                sbx('policy', 'allow', 'network', '--sandbox', state['name'], '--protocol', protocol, '**')
        return
    for resource in state['network']['allow']:
        if resource not in existing:
            sbx('policy', 'allow', 'network', '--sandbox', state['name'], resource)


def diff(state):
    """Snapshot mode: the VM's work as a patch against the imported commit."""
    if not re.fullmatch('[0-9a-f]{40,64}', state.get('base', '')):
        raise Refusal('bootstrap incomplete; preserve VM for inspection')
    return changes_since(state, state['base'])


def series(state) -> dict:
    """Snapshot mode: the total patch, each commit of the VM's HEAD with its message, and the uncommitted
    changes, as raw JSON values; review.py checks them."""
    if not re.fullmatch('[0-9a-f]{40,64}', state.get('base', '')):
        raise Refusal('bootstrap incomplete; preserve VM for inspection')
    sbx('cp', str(GUEST / 'export.py'), state['name'] + ':/tmp/sandbox-export.py')
    # Base64 of at most 32 MiB of total patch and 32 MiB of commits, plus messages.
    raw = guest(state, 'python3', '/tmp/sandbox-export.py', 'series', SNAPSHOT_WORK, state['base'],
                output_limit=96 * 1024**2, timeout=300)
    try:
        return json.loads(raw)
    except ValueError:
        raise Refusal('unrecognized export from the VM') from None


def changes_since(state, commit):
    """The VM's work tree, untracked files included, as a patch against one of its commits."""
    sbx('cp', str(GUEST / 'export.py'), state['name'] + ':/tmp/sandbox-export.py')
    patch = guest(state, 'python3', '/tmp/sandbox-export.py', SNAPSHOT_WORK, commit)
    if len(patch) > 32 * 1024**2:
        raise Refusal('patch exceeds 32 MiB; inspect inside VM')
    return patch
