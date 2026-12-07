# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Review and apply the VM's work. What comes back is untrusted; only what was reviewed is applied."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import unicodedata

from localvm import clone, project, prompt, vm
from localvm.snapshot import Refusal, clean_env, git, omitted, operator_identity, submodule_repo

# Files that make a tool, a hook, a build or the agent itself run code on the host
# once the change is applied and someone runs the usual commands there.
# Names are compared in lower case: make, for one, also reads `makefile`.
CONTROL_DIRS = {'.github', '.gitlab', '.agents', '.githooks', '.devcontainer', '.husky', '.circleci', '.cargo',
                '.mvn', '.gradle'}
CONTROL_NAMES = {'.gitattributes', '.gitignore', '.gitmodules', '.gitconfig', '.envrc', '.npmrc', '.pypirc',
                 '.yarnrc', '.yarnrc.yml', '.gitlab-ci.yml', 'makefile', 'gnumakefile', 'justfile',
                 'taskfile.yml', 'taskfile.yaml', 'rakefile', 'package.json', 'pyproject.toml', 'setup.py',
                 'setup.cfg', 'tox.ini', 'noxfile.py', 'conftest.py', 'build.rs', 'build.gradle',
                 'build.gradle.kts', 'settings.gradle', 'settings.gradle.kts', 'gradlew', 'mvnw', 'mise.toml',
                 '.mise.toml', '.tool-versions', '.pre-commit-config.yaml', 'agents.md', 'claude.md',
                 'claude.local.md', 'gemini.md', 'cargo.toml', 'gemfile', 'cmakelists.txt', 'meson.build',
                 'pom.xml', 'build.sbt', 'composer.json', 'pytest.ini', '.pnpmfile.cjs', '.eslintrc.js',
                 '.eslintrc.cjs'}
# JavaScript tool configurations (vite.config.ts, eslint.config.mjs…) are code that the tool runs.
CONTROL_SUFFIXES = tuple(f'.config.{ext}' for ext in ('js', 'mjs', 'cjs', 'ts', 'mts', 'cts'))
# A symlink, a submodule or an executable file that is added, removed, changed or retargeted.
# Git names the mode on these lines; an unchanged mode appears only on the index line.
SPECIAL_MODE = re.compile(rb'(?:new file mode|new mode|old mode|deleted file mode|index [0-9a-f]+\.\.[0-9a-f]+) '
                          rb'(?:120000|160000|100755)')
GITLINK = re.compile(rb'(?:new file mode|new mode|old mode|deleted file mode|index [0-9a-f]+\.\.[0-9a-f]+) 160000')


def header_name(line: bytes) -> tuple[str, bool]:
    """The path of a `diff --git` header, and whether it parsed unambiguously."""
    raw = line[len(b'diff --git '):].decode('utf-8', 'backslashreplace')
    match = re.fullmatch(r'a/(.+) b/\1', raw)
    return (match[1], True) if match else (raw, False)


def extra_controls(config: dict) -> list[str]:
    """The project's review.control_paths (validated by project.load); they only add to the lists above."""
    return config.get('review', {}).get('control_paths', [])


def squash_default(config: dict) -> bool:
    """The project's review.squash (validated by project.load): one commit per review by default."""
    return config.get('review', {}).get('squash', False)


def output_default(config: dict) -> str:
    """The project's review.output (validated by project.load): pager, or file for --export."""
    return config.get('review', {}).get('output', 'pager')


def controlled(name: str, names: set[str], folders: tuple[str, ...]) -> bool:
    lower = name.lower()
    parts = lower.split('/')
    return (omitted(name) or omitted(lower) or parts[0] in CONTROL_DIRS
            or any(lower.startswith(f) or lower == f[:-1] for f in folders)
            or any(p.startswith(('dockerfile', 'compose.', 'docker-compose.')) for p in parts)
            or parts[-1].endswith(CONTROL_SUFFIXES)
            or any(p in names for p in parts))


def control_paths(diff: bytes, extra=(), roots=()) -> list[str]:
    """The control files of a diff. A path inside a submodule (roots) is also checked from the submodule's
    root, where its folders such as .github/ act."""
    # Git quotes unusual names. Keep the entire escaped header when parsing is
    # ambiguous: this is a warning inventory, never an allowlist for application.
    names = CONTROL_NAMES | {e.lower() for e in extra if not e.endswith('/')}
    folders = tuple(e.lower() for e in extra if e.endswith('/'))
    found = set()
    name = None
    for line in diff.split(b'\n'):
        if not line.startswith(b'diff --git '):
            if name and SPECIAL_MODE.fullmatch(line):
                found.add(name)
            continue
        name, parsed = header_name(line)
        inside = [name[len(root) + 1:] for root in roots if name.startswith(root + '/')]
        if not parsed or any(controlled(n, names, folders) for n in [name, *inside]):
            found.add(name)
    return sorted(found)


def gitlinks(diff: bytes) -> list[str]:
    """The paths where a diff adds, removes or changes a submodule entry."""
    found, name = set(), None
    for line in diff.split(b'\n'):
        if line.startswith(b'diff --git '):
            name = header_name(line)[0]
        elif name and GITLINK.fullmatch(line):
            found.add(name)
    return sorted(found)


def split(patch: bytes, roots) -> tuple[bytes, dict[str, bytes]]:
    """The project's part of a patch and each submodule's part, by the path of each `diff --git` header.

    A submodule path is printable ASCII without quotes (snapshot.SUBMODULE_PATH), so it starts the
    header as is, whether Git quotes the rest of the name or not."""
    project_part, parts = [], {root: [] for root in roots}
    # A line from a file's content starts with a space, + or -: only headers start with `diff`.
    for chunk in re.split(rb'(?m)^(?=diff --git )', patch):
        for root in roots:
            raw = root.encode()
            if chunk.startswith((b'diff --git a/' + raw + b'/', b'diff --git "a/' + raw + b'/')):
                parts[root].append(chunk)
                break
            if chunk.startswith(b'diff --git a/' + raw + b' b/' + raw + b'\n'):
                raise Refusal(f'the reviewed changes replace the submodule {root} with a file; '
                              'restore its folder in the VM, then review again')
        else:
            project_part.append(chunk)
    return b''.join(project_part), {root: b''.join(chunks) for root, chunks in parts.items()}


def shown(path: str) -> str:
    """A path as is, or quoted with JSON escapes when it holds anything else than printable ASCII
    (controls, Unicode format characters, quotes, backslashes)."""
    quoted = json.dumps(path, ensure_ascii=True)
    return path if quoted == f'"{path}"' else quoted


def plural(count: int, word: str) -> str:
    return f'{count} {word}{"s" * (count != 1)}'


def home(path: Path) -> str:
    """A host path, with the home folder written ~ as the shell reads it back."""
    return f'~/{path.relative_to(Path.home())}' if path.is_relative_to(Path.home()) else str(path)


def fields(*pairs: tuple[str, str]) -> bytes:
    return ''.join(f'  {label:<10}{value}\n' for label, value in pairs).encode()


def rows(diff: bytes) -> list[list]:
    """[added, removed, path] per file of a Git diff."""
    found: list[list] = []
    in_hunk = False
    for line in diff.split(b'\n'):
        if line.startswith(b'diff --git '):
            found.append([0, 0, header_name(line)[0]])
            in_hunk = False
        elif line.startswith(b'@@'):
            in_hunk = True
        elif found and in_hunk and line[:1] in (b'+', b'-'):
            found[-1][0 if line[:1] == b'+' else 1] += 1
    return found


def summary(diff: bytes) -> str:
    """One `+added -removed path` line per file of a Git diff, the counts aligned."""
    found = rows(diff)
    if not found:
        return '  none\n'
    added, removed = [f'+{a}' for a, _, _ in found], [f'-{r}' for _, r, _ in found]
    width_a, width_r = max(map(len, added)), max(map(len, removed))
    return ''.join(f'  {a:>{width_a}}  {r:>{width_r}}  {shown(path)}\n'
                   for a, r, (_, _, path) in zip(added, removed, found))


def changes(total: bytes, checked: bytes, extra=(), title='Files changed', roots=()) -> list:
    """The files changed, then the control files found in them: one line when there are none."""
    parts = [('title', f'{title}\n'.encode()), ('', summary(total).encode() + b'\n')]
    paths = control_paths(checked, extra, roots)
    untrusted = b'Untrusted changes from the VM: read every line before localvm apply.\n'
    if not paths:
        return parts + [('', b'Control files: none detected (not a safety guarantee).\n' + untrusted)]
    listing = ''.join(f'  {shown(p)}\n' for p in paths)
    return parts + [('alert', f'Control files (or paths excluded from the VM\'s input):\n{listing}'
                              'They can run code on this host once applied and used: localvm apply refuses them\n'
                              'without --allow-control-files.\n'.encode() + untrusted)]


# Our own lines on a terminal. A part from the VM is only colored as a diff (color_of): whatever
# its text, it never looks like a title, a commit or a warning of localvm.
STYLES = {'title': '1', 'commit': '1;33', 'alert': '31'}


def text(document: list) -> bytes:
    """The review without its styles: what is hashed, exported and compared."""
    return b''.join(data for _, data in document)


def color_of(line: bytes) -> str:
    if line.startswith(b'diff --git '):
        return '1'
    if line.startswith((b'+++ ', b'--- ')):
        return ''
    return {b'+': '32', b'-': '31', b'@': '36'}.get(line[:1], '')


def render(document: list, color: bool) -> str:
    """Escape every terminal control from the VM, then add our own colors only."""
    out = []
    for style, data in document:
        lines = []
        for line in data.split(b'\n'):
            visible = vm.terminal_text(line.decode('utf-8', 'replace'))
            code = (STYLES.get(style) or color_of(line)) if color else ''
            lines.append(f'\x1b[{code}m{visible}\x1b[0m' if code and visible else visible)
        out.append('\n'.join(lines))
    # Without its trailing empty lines: what follows starts with exactly one.
    return ''.join(out).rstrip('\n')


def show(document: list, pager: bool) -> None:
    if pager and sys.stdout.isatty() and shutil.which('less', path=clean_env()['PATH']):
        # -X keeps the text on screen after less quits; -F prints a short review directly.
        # LESSSECURE disables shell escapes, editors and log files inside the pager.
        subprocess.run(['less', '-R', '-X', '-F'], input=(render(document, True) + '\n').encode(),
                       env={**clean_env(), 'LESSSECURE': '1'}, check=False)
    else:
        sys.stdout.write(render(document, False) + '\n')
        sys.stdout.flush()


def export(directory: Path, document: list) -> Path:
    """The review as plain text in the state folder, named after its digest."""
    out = directory / f'review-{hashlib.sha256(text(document)).hexdigest()[:16]}.txt'
    project.no_links(out)
    out.write_bytes((render(document, False) + '\n').encode())
    return out


MAX_COMMITS = 100
MAX_PATCHES = 32 * 1024**2
MAX_PATCH = 32 * 1024**2
MAX_SUBJECT = 200
MAX_MESSAGE = 8 * 1024
COMMIT_ID = re.compile(r'[0-9a-f]{40,64}')
# Lines such as Signed-off-by or Co-authored-by say who certifies or co-wrote a commit. An agent can
# neither sign the Developer Certificate of Origin for the operator nor name co-authors: such lines
# are removed, and the author of every applied commit already names the agent.
IDENTITY_TRAILER = re.compile(r'[ \t]*[A-Za-z0-9][A-Za-z0-9-]*-by[ \t]*:', re.IGNORECASE)


def clean_message(raw: bytes) -> str:
    """An agent's commit message as it enters the history: no control or format characters,
    no identity trailers, bounded in size."""
    text = raw.decode('utf-8', 'replace').replace('\r\n', '\n').replace('\r', '\n').replace('\t', ' ')
    text = ''.join(c for c in text if c == '\n' or not unicodedata.category(c).startswith('C'))
    lines = [line.rstrip() for line in text.split('\n') if not IDENTITY_TRAILER.match(line)]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    if not text:
        return 'localvm: commit without message'
    subject, newline, body = text.partition('\n')
    if len(subject) > MAX_SUBJECT:
        subject = subject[:MAX_SUBJECT - 1] + '…'
    text = subject + newline + body
    if len(text.encode()) > MAX_MESSAGE:
        text = text.encode()[:MAX_MESSAGE].decode('utf-8', 'ignore').rstrip() + '\n\n[message cut by localvm]'
    return text


def encoded(data: bytes) -> str:
    return base64.b64encode(data).decode()


def decoded(value, what: str = 'unrecognized export from the VM') -> bytes:
    if not isinstance(value, str):
        raise Refusal(what)
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        raise Refusal(what) from None


def exported(raw) -> dict:
    """The VM's export, checked: the host keeps only bytes and commit ids from it."""
    bad = 'unrecognized export from the VM'
    if (not isinstance(raw, dict) or not COMMIT_ID.fullmatch(str(raw.get('head')))
            or not isinstance(raw.get('commits'), list) or len(raw['commits']) > MAX_COMMITS
            or not isinstance(raw.get('squashed'), str) or len(raw['squashed']) > 200):
        raise Refusal(bad)
    commits = []
    for item in raw['commits']:
        if not isinstance(item, dict) or not COMMIT_ID.fullmatch(str(item.get('id'))):
            raise Refusal(bad)
        commits.append({'id': item['id'], 'message': decoded(item.get('message')), 'patch': decoded(item.get('patch'))})
    total = decoded(raw.get('total'))
    if len(total) > MAX_PATCH:
        raise Refusal('patch exceeds 32 MiB; inspect inside VM')
    return {'total': total, 'uncommitted': decoded(raw.get('uncommitted')), 'commits': commits,
            'squashed': raw['squashed']}


def carried_authors(state: dict) -> dict[str, str]:
    """The instance that made each commit carried in by a handoff; any other commit is this instance's."""
    found: dict[str, str] = {}
    for record in state.get('handoffs', []):
        if record.get('carried'):
            found.update(record.get('authors', {}))
    return found


def agent_of(state: dict, instance: str) -> str:
    agents = {e['name']: e['agent'] for e in state.get('lineage', [])}
    agents[state['name']] = state['agent']
    return agents.get(instance, 'unknown')


def entry(instance: str, agent: str, message: str, patch: bytes, vm_commit=None, tree=None, co_authors=()) -> dict:
    return {'vm': vm_commit, 'tree': tree, 'instance': instance, 'agent': agent, 'message': message,
            'co_authors': sorted(co_authors), 'patch': encoded(patch)}


def save_series(directory: Path, state: dict, branches: dict) -> str:
    """Save what apply will use, messages and authors included, under one digest."""
    data = json.dumps({'version': 1, 'name': state['name'], 'branches': branches}, sort_keys=True).encode()
    digest = hashlib.sha256(data).hexdigest()
    out = directory / f'series-{digest[:16]}.json'
    project.no_links(out)
    out.write_bytes(data)
    state['review'].update(series=out.name, series_sha256=digest)
    return digest


def co_author(agent: str) -> str:
    return f'Co-authored-by: {agent} via localvm <{agent}@localvm.invalid>'


def commit_message(item: dict, digest: str) -> str:
    trailers = [f'Instance: {item["instance"]}', f'Reviewed: sha256:{digest}', *map(co_author, item['co_authors'])]
    return item['message'] + '\n\n' + '\n'.join(trailers) + '\n'


def commit_table(commits: list, patches: list) -> str:
    """One line per commit: number, VM commit, agent, +added -removed, files and subject, aligned."""
    table = []
    for number, (item, patch) in enumerate(zip(commits, patches), 1):
        found = rows(patch)
        table.append([f'{number}/{len(commits)}', (item['vm'] or 'uncommitted')[:11], item['agent'],
                      f'+{sum(r[0] for r in found)}', f'-{sum(r[1] for r in found)}', plural(len(found), 'file'),
                      item['message'].partition('\n')[0]])
    width = [max(len(line[i]) for line in table) for i in range(6)]
    return ''.join(f'  {n:>{width[0]}}  {vm_commit:<{width[1]}}  {agent:<{width[2]}}  {a:>{width[3]}} {r:<{width[4]}}  '
                   f'{files:<{width[5]}}  {subject}\n' for n, vm_commit, agent, a, r, files, subject in table)


def series_document(series: dict, digest: str, extra=(), roots=()) -> list:
    """Every commit that apply will write, each with its message as committed and its diff; with several
    commits, each also lists its files."""
    commits = series['commits']
    patches = [decoded(c['patch']) for c in commits]
    count = len(commits)
    parts = [('', commit_table(commits, patches).encode() + b'\n'),
             *changes(decoded(series['total']), b'\n'.join(patches), extra, roots=roots)]
    for number, (item, patch) in enumerate(zip(commits, patches), 1):
        message = ''.join(f'    {line}\n' if line else '\n'
                          for line in commit_message(item, digest).rstrip('\n').split('\n'))
        parts += [('', b'\n'), ('commit', f'=== commit {number}/{count}  {(item["vm"] or "uncommitted")[:11]}  '
                                          f'{item["instance"]} ({item["agent"]})\n'.encode()),
                  ('', message.encode() + b'\n')]
        if count > 1:
            controls = control_paths(patch, extra, roots)
            parts.append(('', summary(patch).encode()))
            if controls:
                parts.append(('alert', f'Control files: {", ".join(map(shown, controls))}\n'.encode()))
            parts.append(('', b'\n'))
        parts.append(('', patch))
    return parts


def snapshot_commits(state: dict, data: dict) -> list[dict]:
    """The VM's commits, then its uncommitted changes; none when the VM has no commit of its own."""
    if not data['commits']:
        return []
    carried = carried_authors(state)
    found = []
    for item in data['commits']:
        instance = carried.get(item['id'], state['name'])
        found.append(entry(instance, agent_of(state, instance), clean_message(item['message']), item['patch'],
                           item['id']))
    if data['uncommitted']:
        # Uncommitted files carried by a handoff are part of this last commit.
        others = {r['from_agent'] for r in state.get('handoffs', [])
                  if r.get('carried') and r.get('uncommitted_files')} - {state['agent']}
        found.append(entry(state['name'], state['agent'], f'localvm: uncommitted work from {state["name"]}',
                           data['uncommitted'], co_authors=others))
    return found


def review_snapshot(directory: Path, state: dict, extra=(), squash: bool = False) -> list:
    data = ({'total': vm.diff(state), 'uncommitted': b'', 'commits': [], 'squashed': ''} if squash
            else exported(vm.series(state)))
    patch = data['total']
    digest = hashlib.sha256(patch).hexdigest()
    out = directory / ('changes-' + digest[:16] + '.patch')
    project.no_links(out)
    out.write_bytes(patch)
    state['review'] = {'patch': out.name, 'sha256': digest}
    title = ('title', f'localvm review {state["name"]} (snapshot)\n'.encode())
    if not patch:
        return [title, ('', b'no code changes.')]
    roots = [s['path'] for s in state.get('submodules', [])]
    commits = snapshot_commits(state, data)
    series = {'start': state['source_commit'], 'tip': None, 'tree': None, 'total': encoded(patch),
              'squashed': data['squashed'], 'commits': commits}
    series_digest = save_series(directory, state, {'HEAD': series})
    # A handed-over instance starts from the same import: this review covers its predecessors' work too.
    lineage = [('from', f'{r["from"]} ({r["from_agent"]}), {plural(r["files"], "file")} carried: '
                        f'{home(directory / r["dir"] / "carried.diff")}')
               for r in state.get('handoffs', []) if r.get('carried')]
    submodules = [('submodule', f'{s["path"]} at {s["commit"][:12]}, its changes applied in its own repository')
                  for s in state.get('submodules', [])]
    head = [title, ('', fields(('imported', state['source_commit'][:12]), *submodules, *lineage,
                               ('patch', home(out))) + b'\n')]
    if commits:
        return [*head, ('title', f'{plural(len(commits), "commit")}, applied one by one\n'.encode()),
                *series_document(series, series_digest, extra, roots)]
    note = f'History not kept ({data["squashed"]}).\n' if data['squashed'] else ''
    return [*head, ('', note.encode()), *changes(patch, patch, extra, 'Files changed, applied as one commit', roots),
            ('', b'\n' + patch)]


def message_of(repo: Path, commit: str) -> bytes:
    raw = git(repo, 'cat-file', 'commit', commit)
    return raw.split(b'\n\n', 1)[1] if b'\n\n' in raw else b''


def clone_series(repo: Path, state: dict, branch: str, tip: str, squash: bool) -> dict:
    """The new commits of a VM branch, following first parents from its tip to the first known commit."""
    new = git(repo, 'rev-list', '--first-parent', tip, *clone.exclusions(state)).decode().split()
    parents = git(repo, 'rev-list', '--parents', '-n', '1', new[-1]).decode().split()[1:]
    if not parents:
        raise Refusal(f'the VM branch {json.dumps(branch, ensure_ascii=True)} does not start from this '
                      f'repository\'s history; ask the agent to rebase it on {state["branch"]}, then review again')
    start = parents[0]
    tree = git(repo, 'rev-parse', tip + '^{tree}').decode().strip()
    total = git(repo, *clone.SAFE, 'diff', *clone.DIFF, '--binary', start, tip)
    reason, commits, size, parent = '', [], 0, start
    carried = carried_authors(state)
    if len(new) > MAX_COMMITS:
        reason = f'more than {MAX_COMMITS} commits'
    for commit in ([] if squash or reason else reversed(new)):
        patch = git(repo, *clone.SAFE, 'diff', *clone.DIFF, '--binary', parent, commit)
        size += len(patch)
        if size > MAX_PATCHES:
            reason, commits = 'the commits exceed 32 MiB of changes', []
            break
        instance = carried.get(commit, state['name'])
        commits.append(entry(instance, agent_of(state, instance), clean_message(message_of(repo, commit)), patch,
                             commit, git(repo, 'rev-parse', commit + '^{tree}').decode().strip()))
        parent = commit
    return {'start': start, 'tip': tip, 'tree': tree, 'total': encoded(total), 'squashed': reason,
            'commits': commits}


def review_clone(directory: Path, state: dict, extra=(), squash: bool = False) -> list:
    repo = Path(state['repo'])
    clone.fetch(repo, state['name'])
    work = clone.new_work(repo, state)
    # Only commits come back in clone mode; say so before the operator trusts a short review.
    uncommitted = not clone.vm_clean(state)
    pending = [('', b'\n'), ('alert', b'The VM has uncommitted changes: they are NOT part of this review.\n'
                                     b'Ask the agent to commit them, then review again.\n')] if uncommitted else []
    state['review'] = {'branches': work, 'uncommitted': uncommitted}
    title = ('title', f'localvm review {state["name"]} (clone)\n'.encode())
    if not work:
        document = [title, *pending, ('', b'no new commits to apply.')]
        state['review']['sha256'] = hashlib.sha256(text(document)).hexdigest()
        return document
    series = {branch: clone_series(repo, state, branch, commit, squash) for branch, commit in sorted(work.items())}
    digest = save_series(directory, state, series)
    # A handed-over instance reviews its predecessors' commits too; each commit names its instance.
    lineage = [('from', f'{r["from"]} ({r["from_agent"]}) at {r["head"][:12]}')
               for r in state.get('handoffs', []) if r.get('carried')]
    document = [title, ('', fields(('base', f'{state["branch"]} at {state["base"][:12]}'), *lineage)), *pending]
    for branch, commit in sorted(work.items()):
        item = series[branch]
        what = (f'{plural(len(item["commits"]), "commit")} on {item["start"][:12]}, applied one by one'
                if item['commits'] else f'commits on {item["start"][:12]}, applied as one commit')
        document += [('', b'\n'), ('title', f'Branch {shown(branch)}: {what}\n'.encode())]
        if item['commits']:
            document += series_document(item, digest, extra)
            continue
        changed = decoded(item['total'])
        note = f'History not kept ({item["squashed"]}).\n' if item['squashed'] else ''
        document.append(('', note.encode() + clone.log(repo, state, commit) + b'\n'))
        document += ([*changes(changed, changed, extra), ('', b'\n' + changed)] if changed
                     else [('', b'No file changes in this branch.\n')])
    state['review']['sha256'] = hashlib.sha256(text(document)).hexdigest()
    return document


EMPTY = hashlib.sha256(b'').hexdigest()


def has_work(state: dict) -> bool:
    """Whether the last review found anything to apply."""
    reviewed = state['review']
    return bool(reviewed['branches']) if state['mode'] == 'clone' else reviewed['sha256'] != EMPTY


def applied(state: dict) -> bool:
    """Whether the work of the last review is already on the localvm/<name> branch.

    Judged on content, not on the review document: reviewing the same work again
    (without the warning about uncommitted VM changes, say) changes the document.
    """
    done, reviewed = state.get('applied'), state.get('review')
    if not done or not reviewed:
        return False
    if state['mode'] == 'clone':
        return done['commit'] in reviewed['branches'].values()
    return done['commit'] == reviewed['sha256']


def reviewed_patch(directory: Path, state: dict) -> bytes:
    review = state['review']
    if Path(review.get('patch', '')).name != review.get('patch'):
        raise Refusal('invalid reviewed patch path')
    path = directory / review['patch']
    project.no_links(path)
    patch = path.read_bytes() if path.is_file() else b''
    if hashlib.sha256(patch).hexdigest() != review.get('sha256'):
        raise Refusal('the reviewed patch changed on disk; run localvm review again')
    return patch


def check_controls(diff: bytes, allowed: bool, extra=(), roots=()) -> None:
    """Control files need --allow-control-files, or a typed yes on a terminal."""
    paths = control_paths(diff, extra, roots)
    if not paths or allowed:
        return
    listing = ('the reviewed changes touch control files:\n'
               + '\n'.join('  ' + json.dumps(p, ensure_ascii=True) for p in paths))
    if not prompt.interactive():
        raise Refusal(listing + '\nread them again, then pass --allow-control-files')
    print(listing + '\nthey can run code on this host once applied and used; read them again first.')
    if prompt.ask('type yes to apply anyway: ') != 'yes':
        raise Refusal('not applied')


def branch_tip(repo: Path, branch: str) -> str:
    """The commit of a local branch, or '' when there is none."""
    return git(repo, 'for-each-ref', '--format=%(objectname)', f'refs/heads/{branch}').decode().strip()


def checked_out(repo: Path, branch: str) -> bool:
    """Whether a worktree of the repository has this branch checked out."""
    lines = git(repo, 'worktree', 'list', '--porcelain').decode().split('\n')
    return f'branch refs/heads/{branch}' in lines


def where(path: str) -> str:
    """Words after a branch name: nothing for the project, the submodule otherwise."""
    return f' in submodule {path}' if path else ''


def target_branch(repos: list[tuple[Path, str]], state: dict, replace: bool) -> tuple[str, bool]:
    """The branch localvm/<name>, and whether it already exists and may be moved: --replace, or a typed
    yes on a terminal. repos: each repository with its submodule path, '' for the project; one answer
    covers them all."""
    target = f'localvm/{state["name"]}'
    tips = [(repo, path, branch_tip(repo, target)) for repo, path in repos]
    tips = [(repo, path, tip) for repo, path, tip in tips if tip]
    if not tips:
        return target, False
    for repo, path, _ in tips:
        if checked_out(repo, target):
            raise Refusal(f'branch {target}{where(path)} is checked out; switch to another branch, then apply again')
    if replace:
        return target, True
    _, path, tip = tips[0]
    exists = f'branch {target}{where(path)} already exists at {tip[:12]}'
    if not prompt.interactive():
        raise Refusal(f'{exists}; merge it first, or pass --replace to move it to this review')
    command = f'git -C {shlex.quote(path)}' if path else 'git'
    print(f'{exists}; to keep that commit, first run: {command} branch <new-name> {tip[:12]}')
    if prompt.ask('type yes to replace it with this review: ') != 'yes':
        raise Refusal('not applied')
    return target, True


def set_branch(repo: Path, target: str, commit: str, replace: bool, path: str = '') -> str:
    """Create the branch, or move it; -f refuses a branch checked out in any worktree."""
    old = branch_tip(repo, target)
    git(repo, 'branch', '--no-track', *(['-f'] if replace else []), target, commit)
    # The branch reflog goes with the branch on destroy, so name the old commit now.
    return (f'moved branch {target}{where(path)} from {old[:12]} to {commit[:12]}' if old
            else f'created branch {target}{where(path)} at {commit[:12]}')


class NotApplied(Refusal):
    def __init__(self, number: int):
        super().__init__(f'patch {number} does not apply')
        self.number = number


@contextlib.contextmanager
def private_index(directory: Path):
    """The environment of a private index in the state folder: the working tree, the index and HEAD of
    the repository are never touched."""
    index = directory / 'apply.index'
    project.no_links(index)
    index.unlink(missing_ok=True)
    try:
        yield {'GIT_INDEX_FILE': str(index)}
    finally:
        index.unlink(missing_ok=True)


def replay(repo: Path, directory: Path, start: str, patches: list[bytes], strip: int = 1) -> list[str]:
    """The tree after each patch, applied in turn to start in a private index. strip removes that many
    leading path components (git apply -p): 2 for a patch of the submodule sub, written a/sub/..."""
    trees = []
    with private_index(directory) as private:
        git(repo, 'read-tree', start, env=private)
        for number, patch in enumerate(patches, 1):
            if patch:
                # The verified bytes go through stdin, so a file cannot change between check and use.
                # --whitespace=nowarn: a repository's apply.whitespace=fix would change the reviewed lines.
                try:
                    git(repo, 'apply', '--cached', '--whitespace=nowarn', f'-p{strip}', '-', env=private,
                        input=patch)
                except Refusal:
                    raise NotApplied(number) from None
            trees.append(git(repo, 'write-tree', env=private).decode().strip())
    return trees


def linked(repo: Path, directory: Path, tree: str, links: dict[str, str]) -> str:
    """The tree with each submodule entry pointing to the given commit."""
    with private_index(directory) as private:
        git(repo, 'read-tree', tree, env=private)
        for path, commit in links.items():
            git(repo, 'update-index', '--cacheinfo', f'160000,{commit},{path}', env=private)
        return git(repo, 'write-tree', env=private).decode().strip()


def load_series(directory: Path, state: dict) -> dict:
    review = state['review']
    name = review.get('series', '')
    if not re.fullmatch(r'series-[0-9a-f]{16}\.json', name):
        raise Refusal(f'this review predates the saved commits; run localvm review {state["name"]} again')
    path = directory / name
    project.no_links(path)
    data = path.read_bytes() if path.is_file() else b''
    if hashlib.sha256(data).hexdigest() != review.get('series_sha256'):
        raise Refusal('the reviewed commits changed on disk; run localvm review again')
    return json.loads(data)


def squash_message(state: dict, series_digest: str) -> list[str]:
    """The -m arguments of a single commit for the whole review."""
    reviewed = (f'Reviewed patch: sha256:{state["review"]["sha256"]}' if state['mode'] == 'snapshot'
                else f'Reviewed: sha256:{series_digest}')
    details = f'Instance: {state["name"]}\n{reviewed}'
    lineage = [e for e in state.get('lineage', []) if e['name'] != state['name']]
    if lineage:
        details += '\nHanded over from: ' + ', '.join(f'{e["name"]} ({e["agent"]})' for e in lineage)
    others = sorted({e['agent'] for e in lineage} - {state['agent']})
    trailers = '\n'.join(map(co_author, others))
    return ['-m', f'localvm: reviewed work from {state["name"]}', '-m', details, *(['-m', trailers] if trailers else [])]


def write_commit(repo: Path, parent: str, tree: str, item: dict | None, state: dict, digest: str,
                 committer: dict) -> str:
    """One reviewed commit, or with no item the single commit of the whole review. The agent wrote the
    change and the operator reviewed and accepted it: Git's author/committer pair says exactly that.
    No signing program runs on the host."""
    agent = item['agent'] if item else state['agent']
    identity = {'GIT_AUTHOR_NAME': f'{agent} via localvm', 'GIT_AUTHOR_EMAIL': f'{agent}@localvm.invalid',
                **committer}
    if item:
        return git(repo, 'commit-tree', '--no-gpg-sign', '-p', parent, '-F', '-', tree, env=identity,
                   input=commit_message(item, digest).encode()).decode().strip()
    return git(repo, 'commit-tree', '--no-gpg-sign', '-p', parent, *squash_message(state, digest), tree,
               env=identity).decode().strip()


def apply_series(directory: Path, state: dict, key: str, allow_controls: bool, replace: bool, extra,
                 squash: bool) -> tuple[list[str], str, int, list[str]]:
    """Write the reviewed commits, or one commit for all of them, on the commit the review started from.
    A submodule's part of each commit is written in its own repository, and the project's commit points
    to it. Returns the branch lines, that commit, the number of commits written and the submodules
    that received commits."""
    repo = Path(state['repo'])
    series = load_series(directory, state)['branches'].get(key)
    if not series:
        raise Refusal(f'the saved review has nothing for {key}; run localvm review again')
    start = state['source_commit'] if state['mode'] == 'snapshot' else series['start']
    total = decoded(series['total'], 'invalid saved review')
    commits = [] if squash else series['commits']
    patches = [decoded(c['patch'], 'invalid saved review') for c in commits] or [total]
    committer = operator_identity(repo)
    # A submodule entry written in the VM points to a commit that exists only there.
    links = gitlinks(b'\n'.join(patches))
    if links:
        raise Refusal('the reviewed changes add, remove or change a submodule entry: '
                      + ', '.join(json.dumps(link, ensure_ascii=True) for link in links)
                      + '; its commits cannot come back: undo it in the VM, then review again')
    if state['mode'] == 'snapshot':
        # The VM never saw these tracked files, so a change at their path cannot be merged
        # onto the imported commit: the agent wrote a file the commit already has.
        touched = {header_name(line)[0] for p in patches for line in p.split(b'\n') if line.startswith(b'diff --git ')}
        hidden = sorted(touched & set(state.get('excluded', [])))
        if hidden:
            names = ', '.join(json.dumps(h, ensure_ascii=True) for h in hidden)
            in_total = {header_name(line)[0] for line in total.split(b'\n') if line.startswith(b'diff --git ')}
            hint = ('; or apply --squash: the final changes do not touch them' if commits and not in_total & set(hidden)
                    else '')
            raise Refusal('the reviewed patch writes paths that the imported commit has but the VM never saw: '
                          f'{names}; copy those changes by hand from {directory / state["review"]["patch"]}{hint}')
    roots = [s['path'] for s in state.get('submodules', [])]
    parts = [split(p, roots) for p in patches]
    total_parts = split(total, roots)
    # Refusals that ask nothing come first, so no typed answer is followed by one: the trees are built
    # in a private index before the questions, and only the commits and branches are written after them.
    what = 'commit {} of the review' if commits else 'the reviewed patch'
    try:
        trees = replay(repo, directory, start, [own for own, _ in parts])
    except NotApplied as failed:
        if state['mode'] == 'snapshot':
            raise Refusal(f'{what.format(failed.number)} does not apply to the imported commit (an export-subst '
                          f'or export-ignore file?); read {directory / state["review"]["patch"]}') from None
        raise Refusal(f'{what.format(failed.number)} does not apply to {start[:12]}; '
                      'run localvm review again') from None
    if commits and replay(repo, directory, start, [total_parts[0]])[-1] != trees[-1]:
        raise Refusal('the reviewed commits do not add up to the reviewed changes; run localvm review again')
    # Clone mode: each replayed commit must have exactly the files of the VM commit it stands for.
    pairs = zip([c['tree'] for c in commits], trees) if commits else [(series['tree'], trees[-1])]
    if any(expected and expected != built for expected, built in pairs):
        raise Refusal("replaying the reviewed changes does not give the VM's files; run localvm review again")
    children = []
    for submodule in state.get('submodules', []):
        path, base = submodule['path'], submodule['commit']
        own = [part[path] for _, part in parts]
        if not any(own):
            continue
        child = submodule_repo(repo, path, base)
        strip = 2 + path.count('/')
        try:
            child_trees = replay(child, directory, base, own, strip)
        except NotApplied as failed:
            raise Refusal(f'{what.format(failed.number)} does not apply to the submodule {path} at {base[:12]}; '
                          f'read {directory / state["review"]["patch"]}') from None
        if commits and replay(child, directory, base, [total_parts[1][path]], strip)[-1] != child_trees[-1]:
            raise Refusal('the reviewed commits do not add up to the reviewed changes; run localvm review again')
        children.append((path, base, child, child_trees))
    target, replace = target_branch([(repo, ''), *((child, path) for path, _, child, _ in children)], state,
                                    replace)
    check_controls(b'\n'.join(patches), allow_controls, extra, roots)
    digest = state['review']['series_sha256']
    items = commits or [None]
    lines, steps, received = [], [{} for _ in items], []
    for path, base, child, child_trees in children:
        parent, previous, written_here = base, git(child, 'rev-parse', base + '^{tree}').decode().strip(), 0
        for step, (item, tree) in enumerate(zip(items, child_trees)):
            if tree != previous:
                parent, previous = write_commit(child, parent, tree, item, state, digest, committer), tree
                written_here += 1
            steps[step][path] = parent
        if not written_here:
            continue
        received.append(path)
        lines.append(f'{set_branch(child, target, parent, replace, path)}: {plural(written_here, "commit")} '
                     f'on {base[:12]}.')
    parent = start
    for item, tree, links in zip(items, trees, steps):
        parent = write_commit(repo, parent, linked(repo, directory, tree, links) if links else tree, item, state,
                              digest, committer)
    return [set_branch(repo, target, parent, replace), *lines], start, len(commits), received


def written(count: int) -> str:
    return f'{count} reviewed commit{"s" * (count != 1)}' if count else 'the reviewed work as one commit'


def applied_lines(done: list[str], first: str) -> str:
    """The project's branch line ending with first, then one line per submodule branch."""
    return '\n'.join([f'{done[0]}: {first}', *done[1:]])


def apply(directory: Path, state: dict, allow_controls: bool, ref: str, replace: bool = False, extra=(),
          squash: bool = False) -> str:
    """Create the branch localvm/<name> from exactly the last review, in both modes, and record it."""
    if state['mode'] == 'snapshot':
        if ref:
            raise Refusal('--ref is only for clone mode')
        if not reviewed_patch(directory, state):
            raise Refusal('the last review found no changes; nothing to apply')
        done, start, count, children = apply_series(directory, state, 'HEAD', allow_controls, replace, extra,
                                                    squash)
        marker = state['review']['sha256']
        line = applied_lines(done, f'{written(count)} on the imported commit {start[:12]}.' if count
                             else f'the reviewed patch on the imported commit {start[:12]}.')
    else:
        work = state['review']['branches']
        if not work:
            raise Refusal('the last review found no new commits; nothing to apply')
        if ref and ref not in work:
            raise Refusal('not a reviewed branch; reviewed: ' + ', '.join(sorted(work)))
        if not ref and len(work) > 1:
            raise Refusal('several branches carry new commits: ' + ', '.join(sorted(work)) + '; pass --ref BRANCH')
        branch = ref or next(iter(work))
        done, start, count, children = apply_series(directory, state, branch, allow_controls, replace, extra,
                                                    squash)
        # applied() compares the VM commit that was reviewed, not the commits written here.
        marker = work[branch]
        line = applied_lines(done, f'{written(count)} of the VM branch {branch}, on {start[:12]}.')
    state['applied'] = {'branch': f'localvm/{state["name"]}', 'commit': marker,
                        **({'submodules': children} if children else {})}
    return line + '\nYour working tree, index and HEAD are unchanged.'


def contains(repo: Path, ancestor: str, commit: str) -> bool:
    try:
        git(repo, 'merge-base', '--is-ancestor', ancestor, commit)
    except Refusal:
        return False
    return True


def tidy_branch(repo: Path, target: str, path: str = '') -> tuple[list[str], bool]:
    """Delete the branch once another local branch contains it; returns the lines and whether it was merged."""
    tip = branch_tip(repo, target)
    if not tip:
        return [], False
    holders = set(git(repo, 'for-each-ref', '--format=%(refname)', '--contains', tip, 'refs/heads/')
                  .decode().split()) - {f'refs/heads/{target}'}
    if checked_out(repo, target):
        return [f'kept branch {target}{where(path)}: a worktree has it checked out'], bool(holders)
    if holders:
        git(repo, 'update-ref', '-d', f'refs/heads/{target}', tip)
        return [f'deleted branch {target}{where(path)} ({tip[:12]}), merged into '
                + ', '.join(sorted(h.removeprefix('refs/heads/') for h in holders))], True
    if path:
        command = f'git -C {shlex.quote(path)}'
        return [f'kept branch {target}{where(path)}: no other branch of the submodule contains it; '
                f'merge it into one of its branches, then {command} branch -d {target}'], False
    return [f'kept branch {target}: no other local branch contains it; '
            f'git merge {target}, then git branch -d {target}'], False


def tidy(state: dict, sources=()) -> list[str]:
    """After destroy: delete the refs this instance left in the repository once nothing is lost.

    localvm/<name> goes once another local branch contains it: a detached HEAD does not keep a commit
    alive. refs/sandboxes/<name>/* (fetched by sbx, kept by sbx rm) go once a local branch contains
    their commit, or once the commits they hold were applied, as new commits, on a branch that was then
    merged; once it is merged, the refs of the sources that handed work over to it get the same test.
    A submodule's localvm/<name> follows the rule of the project's, in its own repository.
    Each deletion names the expected old value, so a ref that moved meanwhile is kept."""
    repo, name = Path(state['repo']), state['name']
    target = f'localvm/{name}'
    lines, merged = tidy_branch(repo, target)
    for submodule in state.get('submodules', []):
        path = submodule['path']
        try:
            child = submodule_repo(repo, path)
        except Refusal:
            if path in (state.get('applied') or {}).get('submodules', []):
                lines.append(f'could not check branch {target}{where(path)}: it is not initialized on this host')
            continue
        lines += tidy_branch(child, target, path)[0]
    applied_tip = (state.get('applied') or {}).get('commit', '') if merged and state['mode'] == 'clone' else ''
    for owner in [name, *(sources if merged else [])]:
        prefix = f'refs/sandboxes/{owner}/'
        listing = git(repo, 'for-each-ref', '--format=%(objectname) %(refname)', prefix).decode()
        kept = False
        # Not splitlines(): ref names may contain U+2028 or U+0085, never a newline.
        for line in filter(None, listing.split('\n')):
            commit, ref = line.split(' ', 1)
            if (git(repo, 'for-each-ref', '--contains', commit, '--count=1', 'refs/heads/')
                    or (applied_tip and contains(repo, commit, applied_tip))):
                git(repo, 'update-ref', '-d', ref, commit)
            else:
                kept = True
                lines.append(f'kept {ref}: no local branch contains it; git branch NAME {ref} to keep it, '
                             f'or git update-ref -d {ref}')
        if listing and not kept:
            lines.append(f'deleted {prefix}: every commit is on a local branch or was applied and merged')
    return lines
