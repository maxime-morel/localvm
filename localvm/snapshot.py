# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Export a committed tree without sharing its Git database or local files."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile


class Refusal(RuntimeError):
    """An unmet isolation prerequisite; callers must never fall back to the host."""


def clean_env() -> dict[str, str]:
    """Child environment without provider tokens, SSH socket, Docker selectors, Git config or proxies."""
    keep = ("HOME", "USER", "LOGNAME", "TERM", "LANG", "DISPLAY", "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", SBX_NO_TELEMETRY="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return env


GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def without_filters(repo: Path) -> tuple[str, ...]:
    """Config that turns off every filter driver the repository defines.

    Git runs them on archive, status, apply and checkout. The global and system
    configurations are already ignored, so only the repository's own remain.
    """
    listing = subprocess.run([*GIT, "config", "--null", "--name-only", "--list"], cwd=repo, env=clean_env(),
                             capture_output=True, timeout=60)
    if listing.returncode:
        raise Refusal(f"git config failed (exit {listing.returncode}) in {repo}")
    drivers = {key.rsplit(".", 1)[0] for key in listing.stdout.decode().split("\0")
               if key.startswith("filter.") and key.count(".") >= 2}
    return tuple(arg for driver in sorted(drivers)
                 for setting in ("clean=", "smudge=", "process=", "required=false")
                 for arg in ("-c", f"{driver}.{setting}"))


def git(repo: Path, *args: str, timeout: int = 60, env: dict[str, str] | None = None,
        input: bytes | None = None) -> bytes:
    """Host Git with hooks, fsmonitor and filters disabled; the error never echoes Git's output."""
    result = subprocess.run([*GIT, *without_filters(repo), *args], cwd=repo, env={**clean_env(), **(env or {})},
                            input=input, capture_output=True, timeout=timeout)
    if result.returncode:
        raise Refusal(f"git {args[0]} failed (exit {result.returncode}) in {repo}")
    return result.stdout


IDENTITY_FIX = {"user.name": 'git config --global user.name "Your Name"',
                "user.email": "git config --global user.email you@example.com"}


def operator_identity(repo: Path) -> dict[str, str]:
    """The operator's Git identity, read as `git commit` would: system, global and repository config.

    Only these two keys are read with the operator's configuration; reading
    configuration runs nothing, unlike the commands that git() hardens.
    """
    env = {k: v for k, v in clean_env().items() if k not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    values = []
    for key, fix in IDENTITY_FIX.items():
        result = subprocess.run([*GIT, "config", "--get", key], cwd=repo, env=env, capture_output=True, timeout=60)
        value = result.stdout.decode("utf-8", "replace").strip()
        if result.returncode or not value or any(ord(c) < 32 or c in "<>" for c in value):
            raise Refusal(f"your Git identity has no usable {key}; set it with: {fix}")
        values.append(value)
    return {"GIT_COMMITTER_NAME": values[0], "GIT_COMMITTER_EMAIL": values[1]}


# Local agent, editor, credential and sandbox configuration never enters the VM,
# even when it is tracked. Use `export-ignore` in .gitattributes for project data.
OMITTED_DIRS = {".git", ".claude", ".codex", ".cursor", ".gemini", ".ssh", ".aws", ".docker", ".sbx",
                ".vscode", ".idea", "__pycache__", ".venv", "node_modules"}
OMITTED_FILES = {".mcp.json", "sandbox.yaml", "sandbox.yml", "sbx.yaml", "sbx.yml"}
SECRET_DIRS = {".ssh", ".aws", ".docker"}
SECRET_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials", "auth.json",
                ".netrc", ".git-credentials", ".pgpass"}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}


def omitted(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return (any(p in OMITTED_DIRS for p in parts)
            or any(p.startswith(".env") or p in OMITTED_FILES for p in parts)
            or name.endswith((".log", ".jsonl", ".pyc")))


def secret_name(name: str) -> bool:
    """A path whose name alone says it probably holds a credential."""
    path = PurePosixPath(name)
    return (path.suffix.lower() in SECRET_SUFFIXES or path.name in SECRET_NAMES
            or any(p in SECRET_DIRS or p.startswith(".env") for p in path.parts))


SECRET = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|"
                    rb"\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}\b|"
                    rb"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{40,}\b")


def dirty(repo: Path) -> bool:
    return bool(git(repo, "status", "--porcelain"))


def untracked_secrets(repo: Path) -> list[str]:
    """Untracked and ignored files whose names look like credentials.

    Clone mode mounts the whole repository folder, so the agent can read these.
    Every file is listed (no directory collapsing), so a key inside an ignored
    folder is still found; the cost is false positives in dependency folders.
    Git lists a nested repository as one `dir/` entry, so those are walked here.
    """
    names = []
    for entry in git(repo, "ls-files", "-z", "--others").decode("utf-8", "backslashreplace").split("\0"):
        if entry.endswith("/"):
            for folder, _, files in os.walk(repo / entry):
                names += [str((Path(folder) / f).relative_to(repo)) for f in files]
        elif entry:
            names.append(entry)
    return sorted(n for n in names if secret_name(n))


# A submodule path is matched as a prefix of `diff --git` headers, quoted or not: Git never escapes
# printable ASCII other than the quote and the backslash.
SUBMODULE_PATH = re.compile(r"[ !#-\[\]-~]+")


def tree_files(repo: Path, commit: str, prefix: str = "") -> tuple[list, list, list, list]:
    """The regular files of a commit under prefix, after the checks of archive(); returns
    (payloads, included, excluded, submodules), each submodule as (path, commit)."""
    entries = git(repo, "ls-tree", "-r", "-z", commit).split(b"\0")
    submodules = []
    for entry in filter(None, entries):
        meta, raw_name = entry.split(b"\t", 1)
        name = prefix + raw_name.decode("utf-8")
        if meta.startswith(b"160000"):
            submodules.append((name, meta.split()[2].decode()))
        # Also check omitted links: an outgoing symlink is never silently accepted.
        if meta.startswith(b"120000"):
            target = git(repo, "cat-file", "blob", meta.split()[2].decode()).decode()
            resolved = PurePosixPath(raw_name.decode("utf-8")).parent / target
            depth = 0
            for part in resolved.parts:
                depth += -1 if part == ".." else (0 if part == "." else 1)
                if depth < 0 or resolved.is_absolute():
                    raise Refusal(f"outgoing symlink refused: {name}")
            if not omitted(name):
                raise Refusal(f"symlink requires review (regular files only): {name}")
    raw = git(repo, "archive", "--format=tar", commit)
    included, excluded, payloads = [], [], []
    with tarfile.open(fileobj=io.BytesIO(raw)) as source:
        for member in source:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise Refusal("unsafe archive path")
            name = prefix + member.name
            if omitted(name):
                excluded.append(name)
                continue
            if member.isdir():
                continue
            if not member.isfile() or member.size > 16 * 1024 * 1024:
                raise Refusal(f"not a bounded regular file: {name}")
            data = source.extractfile(member).read()
            if secret_name(name) or SECRET.search(data):
                raise Refusal(f"potential tracked secret requires review: {name} (value withheld)")
            payloads.append((name, member.mode, data))
            included.append(name)
    return payloads, included, excluded, submodules


def submodule_repo(repo: Path, path: str, commit: str = "") -> Path:
    """The local repository of a submodule, checked out at its path; with commit, it must hold it.

    Only local objects are read: localvm never reads the URL in .gitmodules nor contacts it.
    """
    if not SUBMODULE_PATH.fullmatch(path):
        raise Refusal(f"submodule path must be printable ASCII without quotes or backslashes: "
                      f"{json.dumps(path, ensure_ascii=True)}")
    child = repo / path
    if (not (child / ".git").exists() or child.resolve() != repo.resolve() / path
            or git(child, "rev-parse", "--show-toplevel").decode().strip() != str(child.resolve())):
        raise Refusal(f"submodule {path} is not initialized on this host; run git submodule update --init {path}")
    if commit:
        try:
            git(child, "cat-file", "-e", f"{commit}^{{commit}}")
        except Refusal:
            raise Refusal(f"submodule {path} does not have its recorded commit {commit[:12]}; "
                          f"run git submodule update --init {path}") from None
    return child


def archive(repo: Path, revision: str, destination: Path, *, allow_dirty: bool = False) -> dict:
    """Write a new tar of regular files; reject links and recognizable secrets.

    Each submodule"s recorded commit is read from its local repository and written under its path, with
    the same checks; nested submodules are refused. Dirty input is only an explicit opt-in to export the
    COMMIT, never the working tree. No extraction, hooks, filters or signing run on the host. Git archive
    honors tracked export-ignore/export-subst attributes and local archive settings; this is not a
    byte-for-byte copy of every tree entry.
    """
    if not revision or revision.startswith("-"):
        raise Refusal("an explicit commit/ref is required")
    was_dirty = dirty(repo)
    if was_dirty and not allow_dirty:
        raise Refusal("the working tree is dirty; commit first, or pass --committed-only to export "
                      "the commit without local changes")
    commit = git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").decode().strip()
    payloads, included, excluded, links = tree_files(repo, commit)
    submodules = []
    for path, child_commit in links:
        files = tree_files(submodule_repo(repo, path, child_commit), child_commit, path + "/")
        if files[3]:
            raise Refusal(f"nested submodule refused: {files[3][0][0]}")
        payloads += files[0]
        included += files[1]
        excluded += files[2]
        submodules.append({"path": path, "commit": child_commit})
    if not included:
        raise Refusal("snapshot is empty after exclusions")
    with destination.open("xb") as out, tarfile.open(fileobj=out, mode="w") as target:
        for name, mode, data in payloads:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if mode & 0o111 else 0o644
            target.addfile(info, io.BytesIO(data))
    return {"source_commit": commit, "uncommitted_omitted": was_dirty, "files": included,
            "excluded": excluded, "submodules": submodules,
            "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}
