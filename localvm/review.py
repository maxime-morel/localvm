# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Review and apply the VM's work. What comes back is untrusted; only what was reviewed is applied."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from localvm import clone, project, prompt, vm
from localvm.snapshot import Refusal, clean_env, git, omitted, operator_identity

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


def header_name(line: bytes) -> tuple[str, bool]:
    """The path of a `diff --git` header, and whether it parsed unambiguously."""
    raw = line[len(b'diff --git '):].decode('utf-8', 'backslashreplace')
    match = re.fullmatch(r'a/(.+) b/\1', raw)
    return (match[1], True) if match else (raw, False)


def extra_controls(config: dict) -> list[str]:
    """The project's review.control_paths (validated by project.load); they only add to the lists above."""
    return config.get('review', {}).get('control_paths', [])


def control_paths(diff: bytes, extra=()) -> list[str]:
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
        lower = name.lower()
        parts = lower.split('/')
        if (not parsed or omitted(name) or omitted(lower) or parts[0] in CONTROL_DIRS
                or any(lower.startswith(f) or lower == f[:-1] for f in folders)
                or any(p.startswith(('dockerfile', 'compose.', 'docker-compose.')) for p in parts)
                or parts[-1].endswith(CONTROL_SUFFIXES)
                or any(p in names for p in parts)):
            found.add(name)
    return sorted(found)


def warning(diff: bytes, extra=()) -> str:
    paths = control_paths(diff, extra)
    # Escape controls and Unicode format characters even in malicious filenames.
    inventory = '\n'.join('  ' + json.dumps(p, ensure_ascii=True) for p in paths)
    return ('UNTRUSTED CHANGES: read every line before localvm apply.\n'
            'New agent/MCP settings, hooks, scripts and runtime files CAN be present.\n'
            'Applying control files can execute code on the host; localvm apply refuses them\n'
            'without --allow-control-files.\n'
            'Control or input-excluded paths (remaining paths are also untrusted):\n'
            + (inventory or '  none identified; this is not a safety guarantee'))


def summary(diff: bytes) -> str:
    """One `+added -removed path` line per file of a Git diff."""
    rows: list[list] = []
    in_hunk = False
    for line in diff.split(b'\n'):
        if line.startswith(b'diff --git '):
            rows.append([0, 0, json.dumps(header_name(line)[0], ensure_ascii=True)])
            in_hunk = False
        elif line.startswith(b'@@'):
            in_hunk = True
        elif rows and in_hunk and line[:1] in (b'+', b'-'):
            rows[-1][0 if line[:1] == b'+' else 1] += 1
    return '\n'.join(f'  +{a} -{r}  {n}' for a, r, n in rows) or '  none'


def color_of(line: bytes) -> str:
    if line.startswith(b'diff --git '):
        return '1'
    if line.startswith((b'+++ ', b'--- ')):
        return ''
    return {b'+': '32', b'-': '31', b'@': '36'}.get(line[:1], '')


def render(document: bytes, color: bool) -> str:
    """Escape every terminal control from the VM, then add our own colors only."""
    lines = []
    for line in document.split(b'\n'):
        shown = vm.terminal_text(line.decode('utf-8', 'replace'))
        code = color_of(line) if color else ''
        lines.append(f'\x1b[{code}m{shown}\x1b[0m' if code else shown)
    return '\n'.join(lines)


def show(document: bytes, pager: bool) -> None:
    if pager and sys.stdout.isatty() and shutil.which('less', path=clean_env()['PATH']):
        # -X keeps the text on screen after less quits; -F prints a short review directly.
        # LESSSECURE disables shell escapes, editors and log files inside the pager.
        subprocess.run(['less', '-R', '-X', '-F'], input=render(document, True).encode(),
                       env={**clean_env(), 'LESSSECURE': '1'}, check=False)
    else:
        sys.stdout.write(render(document, False) + '\n')
        sys.stdout.flush()


def review_snapshot(directory: Path, state: dict, extra=()) -> bytes:
    patch = vm.diff(state)
    digest = hashlib.sha256(patch).hexdigest()
    out = directory / ('changes-' + digest[:16] + '.patch')
    project.no_links(out)
    out.write_bytes(patch)
    state['review'] = {'patch': out.name, 'sha256': digest}
    if not patch:
        return f'localvm review {state["name"]} (snapshot)\nno code changes.'.encode()
    # A handed-over instance starts from the same import: this review covers its predecessors' work too.
    lineage = ''.join(f'handed over from {r["from"]} ({r["from_agent"]}): {r["files"]} '
                      f'file{"s" * (r["files"] != 1)} carried ({directory / r["dir"] / "carried.diff"})\n'
                      for r in state.get('handoffs', []) if r.get('carried'))
    return (f'localvm review {state["name"]} (snapshot)\n'
            f'imported commit: {state["source_commit"]}\n{lineage}'
            f'patch: {out}\n'
            f'files:\n{summary(patch)}\n\n{warning(patch, extra)}\n\n').encode() + patch


def review_clone(state: dict, extra=()) -> bytes:
    repo = Path(state['repo'])
    clone.fetch(repo, state['name'])
    work = clone.new_work(repo, state)
    # Only commits come back in clone mode; say so before the operator trusts a short review.
    uncommitted = not clone.vm_clean(state)
    pending = ('' if not uncommitted else
               'WARNING: the VM has uncommitted changes. They are NOT part of this review.\n'
               'Ask the agent to commit them, then review again.\n')
    if not work:
        document = f'localvm review {state["name"]} (clone)\n{pending}no new commits to apply.'.encode()
        state['review'] = {'branches': work, 'sha256': hashlib.sha256(document).hexdigest(),
                           'uncommitted': uncommitted}
        return document
    parts = [f'localvm review {state["name"]} (clone)\n{pending}'
             f'base: {state["branch"]} at {state["base"]}\n'
             f'branches with new commits: {", ".join(work) or "none"}\n'.encode()]
    for branch, commit in sorted(work.items()):
        changes = clone.diff(repo, state, commit)
        parts.append(f'\n=== branch {branch} at {commit}\ncommits:\n'.encode()
                     + clone.log(repo, state, commit)
                     + (f'files:\n{summary(changes)}\n\n{warning(changes, extra)}\n\n'.encode() + changes
                        if changes else b'no file changes in this branch.\n'))
    document = b''.join(parts)
    state['review'] = {'branches': work, 'sha256': hashlib.sha256(document).hexdigest(),
                       'uncommitted': uncommitted}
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


def check_controls(diff: bytes, allowed: bool, extra=()) -> None:
    """Control files need --allow-control-files, or a typed yes on a terminal."""
    paths = control_paths(diff, extra)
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


def target_branch(repo: Path, state: dict, replace: bool) -> tuple[str, bool]:
    """The branch localvm/<name>, and whether it already exists and may be moved:
    --replace, or a typed yes on a terminal."""
    target = f'localvm/{state["name"]}'
    tip = branch_tip(repo, target)
    if not tip:
        return target, False
    if checked_out(repo, target):
        raise Refusal(f'branch {target} is checked out; switch to another branch, then apply again')
    if replace:
        return target, True
    exists = f'branch {target} already exists at {tip[:12]}'
    if not prompt.interactive():
        raise Refusal(f'{exists}; merge it first, or pass --replace to move it to this review')
    print(f'{exists}; to keep that commit, first run: git branch <new-name> {tip[:12]}')
    if prompt.ask('type yes to replace it with this review: ') != 'yes':
        raise Refusal('not applied')
    return target, True


def set_branch(repo: Path, target: str, commit: str, replace: bool) -> str:
    """Create the branch, or move it; -f refuses a branch checked out in any worktree."""
    old = branch_tip(repo, target)
    git(repo, 'branch', '--no-track', *(['-f'] if replace else []), target, commit)
    # The branch reflog goes with the branch on destroy, so name the old commit now.
    return (f'moved branch {target} from {old[:12]} to {commit[:12]}' if replace
            else f'created branch {target} at {commit[:12]}')


def apply_snapshot(directory: Path, state: dict, allow_controls: bool, replace: bool, extra=()) -> str:
    """Commit the reviewed patch on the imported commit, in a private index: the working tree,
    the index and HEAD of the repository are never touched."""
    repo = Path(state['repo'])
    patch = reviewed_patch(directory, state)
    if not patch:
        raise Refusal('the last review found no changes; nothing to apply')
    committer = operator_identity(repo)
    # The VM never saw these tracked files, so a change at their path cannot be merged
    # onto the imported commit: the agent wrote a file the commit already has.
    hidden = sorted({header_name(line)[0] for line in patch.split(b'\n') if line.startswith(b'diff --git ')}
                    & set(state.get('excluded', [])))
    if hidden:
        raise Refusal('the reviewed patch writes paths that the imported commit has but the VM never saw: '
                      + ', '.join(json.dumps(h, ensure_ascii=True) for h in hidden)
                      + f'; copy those changes by hand from {directory / state["review"]["patch"]}')
    # Refusals that ask nothing come first, so no typed answer is followed by one: the tree is built
    # in a private index before the questions, and only the branch is written after them.
    base = state['source_commit']
    index = directory / 'apply.index'
    project.no_links(index)
    index.unlink(missing_ok=True)
    private = {'GIT_INDEX_FILE': str(index)}
    try:
        git(repo, 'read-tree', base, env=private)
        # The verified bytes go through stdin, so the file cannot change between check and use.
        try:
            git(repo, 'apply', '--cached', '-', env=private, input=patch)
        except Refusal:
            raise Refusal('the reviewed patch does not apply to the imported commit (an export-subst or '
                          f'export-ignore file?); read {directory / state["review"]["patch"]}') from None
        tree = git(repo, 'write-tree', env=private).decode().strip()
    finally:
        index.unlink(missing_ok=True)
    target, replace = target_branch(repo, state, replace)
    check_controls(patch, allow_controls, extra)
    # The agent wrote the change and the operator reviewed and accepted it: Git's
    # author/committer pair says exactly that. No signing program runs on the host.
    identity = {'GIT_AUTHOR_NAME': f'{state["agent"]} via localvm',
                'GIT_AUTHOR_EMAIL': f'{state["agent"]}@localvm.invalid', **committer}
    details = f'Instance: {state["name"]}\nReviewed patch: sha256:{state["review"]["sha256"]}'
    lineage = [e for e in state.get('lineage', []) if e['name'] != state['name']]
    if lineage:
        details += '\nHanded over from: ' + ', '.join(f'{e["name"]} ({e["agent"]})' for e in lineage)
    others = sorted({e['agent'] for e in lineage} - {state['agent']})
    trailers = '\n'.join(f'Co-authored-by: {a} via localvm <{a}@localvm.invalid>' for a in others)
    commit = git(repo, 'commit-tree', '--no-gpg-sign', '-p', base,
                 '-m', f'localvm: reviewed work from {state["name"]}', '-m', details,
                 *(['-m', trailers] if trailers else []), tree, env=identity).decode().strip()
    done = set_branch(repo, target, commit, replace)
    return (f'{done}: the reviewed patch on the imported commit {base[:12]}.\n'
            'Your working tree, index and HEAD are unchanged.')


def apply_clone(state: dict, allow_controls: bool, ref: str, replace: bool, extra=()) -> str:
    repo = Path(state['repo'])
    work = state['review']['branches']
    if not work:
        raise Refusal('the last review found no new commits; nothing to apply')
    if ref and ref not in work:
        raise Refusal('not a reviewed branch; reviewed: ' + ', '.join(sorted(work)))
    if not ref and len(work) > 1:
        raise Refusal('several branches carry new commits: ' + ', '.join(sorted(work)) + '; pass --ref BRANCH')
    branch = ref or next(iter(work))
    commit = work[branch]
    try:
        git(repo, 'cat-file', '-e', commit + '^{commit}')
    except Refusal:
        raise Refusal('the reviewed commit is missing from the repository; run localvm review again') from None
    target, replace = target_branch(repo, state, replace)
    check_controls(clone.diff(repo, state, commit), allow_controls, extra)
    done = set_branch(repo, target, commit, replace)
    return (f'{done}: the reviewed tip of the VM branch {branch}.\n'
            'Your working tree, index and HEAD are unchanged.')


def apply(directory: Path, state: dict, allow_controls: bool, ref: str, replace: bool = False, extra=()) -> str:
    """Create the branch localvm/<name> from exactly the last review, in both modes."""
    if state['mode'] == 'snapshot':
        if ref:
            raise Refusal('--ref is only for clone mode')
        return apply_snapshot(directory, state, allow_controls, replace, extra)
    return apply_clone(state, allow_controls, ref, replace, extra)


def tidy(state: dict) -> list[str]:
    """After destroy: delete the refs this instance left in the repository once nothing is lost.

    localvm/<name> and refs/sandboxes/<name>/* (fetched by sbx, kept by sbx rm) go once another
    local branch contains their commit: a detached HEAD does not keep a commit alive. Each
    deletion names the expected old value, so a ref that moved meanwhile is kept."""
    repo, name = Path(state['repo']), state['name']
    lines = []
    target = f'localvm/{name}'
    tip = branch_tip(repo, target)
    if tip:
        holders = set(git(repo, 'for-each-ref', '--format=%(refname)', '--contains', tip, 'refs/heads/')
                      .decode().split()) - {f'refs/heads/{target}'}
        if checked_out(repo, target):
            lines.append(f'kept branch {target}: a worktree has it checked out')
        elif holders:
            git(repo, 'update-ref', '-d', f'refs/heads/{target}', tip)
            lines.append(f'deleted branch {target} ({tip[:12]}), merged into '
                         + ', '.join(sorted(h.removeprefix('refs/heads/') for h in holders)))
        else:
            lines.append(f'kept branch {target}: no other local branch contains it; '
                         f'git merge {target}, then git branch -d {target}')
    listing = git(repo, 'for-each-ref', '--format=%(objectname) %(refname)', f'refs/sandboxes/{name}/').decode()
    # Not splitlines(): ref names may contain U+2028 or U+0085, never a newline.
    for line in filter(None, listing.split('\n')):
        commit, ref = line.split(' ', 1)
        if git(repo, 'for-each-ref', '--contains', commit, '--count=1', 'refs/heads/'):
            git(repo, 'update-ref', '-d', ref, commit)
        else:
            lines.append(f'kept {ref}: no local branch contains it; git branch NAME {ref}')
    if listing and not any(line.startswith('kept refs/') for line in lines):
        lines.append(f'deleted refs/sandboxes/{name}/: every commit is on a local branch')
    return lines
