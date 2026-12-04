# Snapshot and clone modes

Back to the [README](../README.md#how-it-works).

By default, Docker Sandboxes mounts your project folder read-write into the VM. Docker documents why
that matters: build files, Git hooks, CI configuration or `.claude/` settings modified by the agent
can run code **on your host** the next time you run your usual commands. localvm never mounts a
folder read-write. Each project picks one of two modes with the `mode` key of its
[configuration](configuration.md).

## snapshot (default)

Nothing from the host is mounted.

- `prepare` exports one commit with `git archive` to `/home/agent/workspace`, where the VM starts its
  own Git history. It never exports your working tree, `.git` history or local config. It refuses
  submodules, symlinks, files over 16 MiB and recognizable secrets. Agent, editor and credential
  folders (`.claude`, `.codex`, `.ssh`, `.env*`, `.mcp.json`…) are left out even if tracked
  (`localvm/snapshot.py`).
- What comes back is the agent's commits, each as a patch with its message, then its uncommitted
  changes. They are built in the VM from a disposable Git database that ignores the guest's Git
  config, hooks, filters and replace refs.
- Protects: everything on the host, including untracked and ignored files (`.env`).
- Costs: the agent sees one commit, no history.

## clone

sbx's clone mode (`sbx create --clone`).

- The repository root is mounted **read-only** at `/run/sandbox/source`. The agent works and commits
  in a private clone inside the VM, at the same absolute path as on the host, on your checked-out
  branch.
- sbx adds a `sandbox-<name>` remote to your repository and fetches it once at creation. localvm
  fetches it again on `review`, through the sbx daemon socket. Nothing else is written to the host.
- Only commits come back. `review` says so when the VM has uncommitted changes.
- Protects: your tracked files, `.git` and working tree (read-only mount).
- Gives the agent your history and other branches.
- Does **not** protect untracked and ignored files: the agent can read them, and it can read files
  you add after `create`, because the mount is live. It can also read `.git/config`, including any
  credential embedded in a remote URL.
- Before `create`, localvm refuses when any untracked or ignored file name looks like a credential
  (`.env*`, `*.pem`, `*.key`, `id_rsa`, `credentials`, `.ssh/`, `.aws/`…). Move them away, or use
  snapshot mode. Dependency folders may trigger it (a `cacert.pem` inside `.venv/`): delete them
  before `create`, they are rebuilt anyway.
- Instances of one project are not isolated from one another's commits: through the mount, every
  clone VM can read what localvm fetched from the others (`refs/sandboxes/<name>/*`).

## Both modes

- localvm drives the VM with `sbx exec`, `sbx cp` and `sbx run`.
- `create` makes a VM with no skills, no static MCP, fixed CPU/memory, and a single port published on
  `127.0.0.1:<port>`. By default it adds only your project's network destinations to the VM's policy
  (see [Network profiles](network.md)). localvm checks all of this again before every command
  (`localvm/vm.py`): the mounts must be exactly none (snapshot) or the one read-only source mount
  (clone).
- `build`, `test`, `serve` and `health` run your adapter's four commands **inside the VM**. The guest
  first checks that its Docker Engine is not the host's (`localvm/guest/guest_common.py`).
- `agent` opens the agent interactively, with the bypass flag its official kit adds (Claude:
  `--dangerously-skip-permissions`). Running agents that way is the reason for the box.
- `apply` creates the branch `localvm/<name>` from exactly what you reviewed, and never touches your
  working tree, index or `HEAD` ([Review and apply](review-and-apply.md)).
- Every host Git command runs with hooks, fsmonitor and the repository's filter drivers disabled.
  Fetched commits are checked with `transfer.fsckObjects`, and diffs never use external diff or
  textconv.
