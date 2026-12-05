# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Strict project data and private host state; never source or execute configuration.

The configuration and the state live outside the repository, so an agent's patch
or commit can never change what the next run is allowed to do.
"""
from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import re

from localvm.snapshot import Refusal, git

ENDPOINT = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?:[0-9]{1,5}')
NAMESPACE = re.compile(r'[a-z][a-z0-9-]{0,18}[a-z0-9]')
MODES = ('snapshot', 'clone')
ACTIONS = ('build', 'test', 'serve', 'health')
URL = re.compile(r'[a-z][a-z0-9+.-]*://\{host\}')
KEYS = ('version', 'mode', 'repo', 'namespace', 'ports', 'resources', 'agents', 'network')
OPTIONAL_KEYS = ('review', 'adapter')
# A file name (no slash), or a folder from the repository root ending in '/'. No wildcard.
CONTROL_ENTRY = re.compile(r'[^/*?\[\]{}\\!]+|(?:[^/*?\[\]{}\\!]+/)+')
TEMPLATE = Path(__file__).resolve().parent / 'project.template.json'


def xdg(variable: str, default: str) -> Path:
    # The XDG spec says to ignore relative values.
    value = os.environ.get(variable, '')
    return (Path(value) if value.startswith('/') else Path.home() / default) / 'localvm'


def projects_dir() -> Path:
    return xdg('XDG_CONFIG_HOME', '.config') / 'projects'


def state_home() -> Path:
    return xdg('XDG_STATE_HOME', '.local/state')


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal('duplicate configuration key')
        result[key] = value
    return result


def keys(value, expected, optional=()):
    if not isinstance(value, dict) or not set(expected) <= set(value) <= {*expected, *optional}:
        raise Refusal('missing or unknown configuration keys; see docs/configuration.md')


def text(value):
    if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal('expected nonempty text without controls')
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Refusal(f'expected integer in {low}..{high}')
    return value


def no_links(path: Path) -> None:
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise Refusal(f'symlink in trusted host path: {path}')


def private(path: Path) -> None:
    no_links(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise Refusal(f'{path} must be private (0700) and owned by this user; run chmod 700 on it')


def network(value) -> dict:
    """The network profile, with every key filled in: allow only for restricted, udp only for open."""
    keys(value, ('mode',), ('allow', 'udp'))
    if value['mode'] not in ('restricted', 'open'):
        raise Refusal('network.mode must be "restricted" or "open"')
    if 'allow' in value and value['mode'] != 'restricted':
        raise Refusal('network.allow is only for mode "restricted"; open already permits every destination')
    if 'udp' in value and value['mode'] != 'open':
        raise Refusal('network.udp is only for mode "open"')
    if type(value.get('udp', False)) is not bool:
        raise Refusal('network.udp must be a boolean')
    return {'mode': value['mode'], 'allow': allow(value.get('allow', [])), 'udp': value.get('udp', False)}


def allow(value):
    """Exact host:port destinations only: no wildcard, CIDR, scheme or path."""
    if not isinstance(value, list) or len(value) > 64:
        raise Refusal('network.allow must be a list of at most 64 host:port entries')
    for entry in value:
        if not ENDPOINT.fullmatch(text(entry)) or '..' in entry:
            raise Refusal(f'network.allow entry must be an exact lowercase host:port: {entry!r}')
        integer(int(entry.rsplit(':', 1)[1]), 1, 65535)
    if len(set(value)) != len(value):
        raise Refusal('duplicate network.allow entry')
    return value


def control_paths(value):
    """Extra control paths: they only extend the built-in lists of review.py, never shrink them."""
    if not isinstance(value, list) or len(value) > 64:
        raise Refusal('review.control_paths must be a list of at most 64 paths')
    for entry in value:
        if (len(text(entry)) > 255 or not CONTROL_ENTRY.fullmatch(entry)
                or any(part.strip() in ('', '.', '..') for part in entry.rstrip('/').split('/'))):
            raise Refusal('review.control_paths entry must be a file name, or a folder from the repository '
                          f'root ending in /, with no wildcard: {entry!r}')
    if len({entry.lower() for entry in value}) != len(value):
        raise Refusal('duplicate review.control_paths entry (names are compared case-insensitively)')
    return value


def repo_root(cwd: Path) -> Path:
    """The Git top level of the working directory: the project localvm acts on."""
    try:
        return Path(git(cwd, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    except Refusal:
        raise Refusal('not inside a Git repository; cd into your project first') from None


def read_json(path: Path) -> dict:
    no_links(path)
    if path.stat().st_size > 65536:
        raise Refusal(f'{path} exceeds 64 KiB')
    try:
        data = json.loads(path.read_text(), object_pairs_hook=no_duplicates)
    except ValueError as exc:
        raise Refusal(f'{path} is not valid JSON ({exc}); fix or remove it') from None
    if not isinstance(data, dict):
        raise Refusal(f'{path} must hold a JSON object')
    return data


def matching(root: Path) -> list[Path]:
    """Configurations in the projects directory whose repo is this repository root."""
    directory = projects_dir()
    matches = []
    for path in sorted(directory.glob('*.json')) if directory.is_dir() else ():
        data = read_json(path)
        if isinstance(data.get('repo'), str) and Path(data['repo']).expanduser().resolve() == root:
            if data.get('namespace') != path.stem:
                raise Refusal(f'{path}: file name must be <namespace>.json')
            matches.append(path)
    return matches


def discover(cwd: Path) -> Path:
    """The single configuration of the current repository."""
    root = repo_root(cwd)
    matches = matching(root)
    if not matches:
        raise Refusal(f'no configuration for {root} in {projects_dir()}; run localvm init, or pass --config FILE')
    if len(matches) > 1:
        raise Refusal('several configurations select this repository: '
                      + ', '.join(map(str, matches)) + '; remove all but one, or pass --config FILE')
    return matches[0]


def load(config: Path) -> dict:
    config = config.absolute()
    data = read_json(config)
    keys(data, KEYS, OPTIONAL_KEYS)
    if type(data['version']) is not int or data['version'] != 1:
        raise Refusal('unsupported project configuration version')
    if data['mode'] not in MODES:
        raise Refusal('mode must be "snapshot" or "clone"')
    repo = Path(text(data['repo'])).expanduser()
    if not repo.is_absolute():
        raise Refusal('repo must be an absolute path')
    no_links(repo)
    data['repo'] = str(repo.resolve())
    if repo_root(repo) != Path(data['repo']):
        raise Refusal('repo must select the exact repository root')
    if config.is_relative_to(data['repo']):
        raise Refusal('the configuration must live outside the repository')
    if not NAMESPACE.fullmatch(text(data['namespace'])):
        raise Refusal('namespace must be 2–20 lowercase letters, digits or internal hyphens')
    keys(data['ports'], ('guest', 'min', 'max'), ('url',))
    for key in ('guest', 'min', 'max'):
        integer(data['ports'][key], 1024, 65535)
    if data['ports']['min'] > data['ports']['max']:
        raise Refusal('invalid host port range')
    if 'url' in data['ports'] and not (len(text(data['ports']['url'])) <= 200 and URL.match(data['ports']['url'])):
        raise Refusal('ports.url must start with scheme://{host}, such as "http://{host}/docs", in at most '
                      '200 characters')
    keys(data['resources'], ('cpus', 'memory'))
    integer(data['resources']['cpus'], 1, 16)
    if not re.fullmatch(r'(?:[1-9]|[12][0-9]|3[0-2])g', text(data['resources']['memory'])):
        raise Refusal('memory must be 1g..32g')
    agents = data['agents']
    if not isinstance(agents, dict) or not agents or not set(agents) <= {'claude', 'codex'}:
        raise Refusal('only explicit Claude/Codex kit profiles are supported')
    for agent, kit in agents.items():
        if not re.fullmatch(r'docker\.io/sbx/' + agent + r'(?::latest|@sha256:[0-9a-f]{64})', text(kit)):
            raise Refusal('only official named agent kits are permitted')
    data['network'] = network(data['network'])
    if 'review' in data:
        keys(data['review'], (), ('control_paths', 'squash', 'output'))
        if not data['review']:
            raise Refusal('review must set control_paths, squash or output')
        if 'control_paths' in data['review']:
            control_paths(data['review']['control_paths'])
        if type(data['review'].get('squash', False)) is not bool:
            raise Refusal('review.squash must be a boolean')
        if data['review'].get('output', 'pager') not in ('pager', 'file'):
            raise Refusal('review.output must be "pager" or "file"')
    if 'adapter' in data:
        adapter_commands(data['adapter'])
    data['config'] = str(config)
    data['state_root'] = str(state_home() / data['namespace'])
    if Path(data['state_root']).is_relative_to(data['repo']):
        raise Refusal('the state directory must live outside the repository; check XDG_STATE_HOME')
    return data


def adapter_commands(adapter):
    """Optional bounded argv arrays, run inside the VM only; no shell is involved. Fills in serve_timeout."""
    if not isinstance(adapter, dict) or adapter.get('kind') != 'commands':
        raise Refusal('adapter must be {"kind": "commands", ...}')
    keys(adapter, ('kind',), (*ACTIONS, 'serve_timeout'))
    if not any(action in adapter for action in ACTIONS):
        raise Refusal('adapter needs at least one of build, test, serve and health')
    timeout = adapter.setdefault('serve_timeout', 600)
    if type(timeout) is not int or not 60 <= timeout <= 7200:
        raise Refusal('adapter.serve_timeout must be an integer number of seconds in 60..7200')
    for argv in [adapter[action] for action in ACTIONS if action in adapter]:
        if not isinstance(argv, list) or not 1 <= len(argv) <= 32:
            raise Refusal('adapter commands must be bounded argv arrays (guest only)')
        if any(len(text(a)) > 4096 for a in argv):
            raise Refusal('adapter argument too long')
        if not re.fullmatch(r'[a-zA-Z0-9_./-]+', argv[0]) or argv[0].startswith('-'):
            raise Refusal('invalid guest executable')


def default_namespace(root: Path) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', root.name.lower()).strip('-')[:20].rstrip('-')
    if not NAMESPACE.fullmatch(slug):
        raise Refusal(f'cannot derive a namespace from {root.name!r}; pass --namespace NAME')
    return slug


PORT_BLOCK = 100


def free_range(directory: Path, first: int) -> dict:
    """The first block of 100 host ports, from the template's, that no other project's range touches:
    each project keeps stable ports, and instances of two projects never compete for one."""
    taken = []
    for path in sorted(directory.glob('*.json')):
        ports = read_json(path).get('ports')
        if isinstance(ports, dict) and type(ports.get('min')) is int and type(ports.get('max')) is int:
            taken.append((ports['min'], ports['max']))
    for low in range(first, 65536 - PORT_BLOCK + 1, PORT_BLOCK):
        high = low + PORT_BLOCK - 1
        if all(high < start or low > end for start, end in taken):
            return {'min': low, 'max': high}
    raise Refusal(f'no free block of {PORT_BLOCK} host ports above {first}; edit ports.min/max of a project')


def init(cwd: Path, namespace: str, mode: str) -> Path:
    """Write a minimal configuration for the current repository; never overwrite one."""
    root = repo_root(cwd)
    namespace = namespace or default_namespace(root)
    if not NAMESPACE.fullmatch(namespace):
        raise Refusal('namespace must be 2–20 lowercase letters, digits or internal hyphens')
    if mode not in MODES:
        raise Refusal('mode must be snapshot or clone')
    existing = matching(root)
    if existing:
        raise Refusal(f'this repository already has a configuration: {existing[0]}')
    directory = projects_dir()
    private(directory)
    path = directory / f'{namespace}.json'
    if path.exists():
        raise Refusal(f'{path} already exists (another repository?); choose another --namespace')
    data = json.loads(TEMPLATE.read_text())
    data.update(mode=mode, repo=str(root), namespace=namespace)
    data['ports'].update(free_range(directory, data['ports']['min']))
    with path.open('x') as out:
        json.dump(data, out, indent=2)
        out.write('\n')
    try:
        load(path)
    except Refusal:
        path.unlink()  # Never leave a configuration that would block the next init.
        raise
    return path


def name(config, value):
    if not re.fullmatch(re.escape(config['namespace']) + r'-[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?', value):
        raise Refusal(f'instance names must look like {config["namespace"]}-<lowercase-name>, or the short '
                      '<lowercase-name>')
    return value


def expand(config, value: str) -> str:
    """A short name gets the namespace prefix; a name that already starts with it is taken as full."""
    prefix = config['namespace'] + '-'
    return name(config, value if value.startswith(prefix) else prefix + value)


def short(config, full: str) -> str:
    """The name without its namespace prefix, as hints and listings show it."""
    prefix = config['namespace'] + '-'
    return full[len(prefix):] if full.startswith(prefix) else full


def saved_states(root: Path) -> Iterator[tuple[Path, dict]]:
    """Every instance state in a namespace, removed ones included."""
    for state_file in sorted(root.glob('*/state.json')):
        no_links(state_file)
        try:
            yield state_file.parent, json.loads(state_file.read_text())
        except ValueError:
            raise Refusal(f'{state_file} is not valid JSON; restore it, or remove its instance folder') from None


def read_state(config, instance):
    name(config, instance)
    directory = Path(config['state_root']) / instance
    if not (directory / 'state.json').exists():
        raise Refusal(f'no instance {short(config, instance)}; run localvm agent {short(config, instance)} '
                      'codex (or claude)')
    no_links(directory / 'state.json')
    state = json.loads((directory / 'state.json').read_text())
    if state.get('name') != instance:
        raise Refusal('state/name mismatch')
    return directory, state


def address(config, port) -> str:
    """Where the operator reaches the published port: ports.url with {host} filled in, or host:port."""
    host = f'127.0.0.1:{port}'
    return config['ports']['url'].replace('{host}', host, 1) if 'url' in config['ports'] else host


def check_port(config, port):
    integer(port, config['ports']['min'], config['ports']['max'])
