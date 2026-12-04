# localvm

Run **Claude Code or Codex without permission prompts in a Docker Sandboxes microVM**, and bring
back only the changes you reviewed, as a Git branch. For developers on Linux who want an autonomous
coding agent kept away from their workstation.

![localvm: agent, review, apply, merge](docs/demo.gif)

*Text alternative: `localvm agent` creates a VM where Claude adds a route and its test; `localvm review` shows the diff and applies it as the branch `localvm/my-app-t1`; `git merge` brings it in; `localvm destroy` deletes the VM.*

- **Nothing of yours is mounted read-write.** Snapshot mode imports one commit; clone mode mounts
  the repository read-only. Builds and tests run on the VM's own Docker Engine.
- **A branch you review.** The work comes back only through `localvm review`, then `localvm apply`,
  which creates `localvm/<name>`. Your working tree, index and `HEAD` never move.
- **Deny-by-default network.** A global deny-all policy, then only the exact destinations your
  project lists, or an explicit open profile for one instance.
- **Control files called out.** Hooks, CI, build files, agent settings, symlinks and executables in
  the diff are listed, and `apply` refuses them until you confirm.

## Quick start

On Linux with KVM, [sbx](#requirements) v0.54.1 signed in (`sbx login`), Python ≥ 3.12 and Git:

```bash
git clone https://github.com/maxime-morel/localvm.git ~/src/localvm
~/src/localvm/install.sh                  # links ~/.local/bin/localvm
localvm init-policy                       # once, on an sbx install with no sandbox yet
sbx secret set anthropic --oauth          # Claude subscription sign-in
~/src/localvm/examples/init-demo.sh "$HOME/localvm-demo"
cd ~/localvm-demo
localvm agent claude                      # ask for a change, then quit the agent
localvm review                            # read the diff, answer y to apply
git merge localvm/localvm-demo-t1
localvm destroy                           # type t1 to confirm
```

The reasoning, the tests and what went wrong along the way are in the
[write-up](https://mmb.sh/en/posts/docker-sandboxes-ai-agents-microvm/)
([also in French](https://mmb.sh/posts/docker-sandboxes-agents-ia-microvm/)).

## Contents

- [How it works](#how-it-works)
- [Two modes](#two-modes)
- [Requirements](#requirements)
- [Install](#install)
- [The demo, step by step](#the-demo-step-by-step)
- [Commands](#commands)
- [Your own project](#your-own-project)
- [Network profiles](#network-profiles)
- [Review and apply](#review-and-apply)
- [Hand over to another agent](#hand-over-to-another-agent)
- [Copy runtime data](#copy-runtime-data)
- [What this does not protect](#what-this-does-not-protect)
- [Recovering an interrupted creation](#recovering-an-interrupted-creation)
- [Tests](#tests)
- [License](#license)
- Examples and reference: [examples/compose-web-app.md](examples/compose-web-app.md),
  [docs/control-files.md](docs/control-files.md)

## How it works

<p align="center">
  <img src="docs/how-it-works.svg" width="720"
       alt="Snapshot mode sends one commit into the microVM and gets a patch back; clone mode mounts the repository read-only and fetches the agent's commits. Both go through localvm review, then localvm apply creates the branch localvm/&lt;name&gt;, which you merge yourself.">
</p>

In snapshot mode, `git archive` copies one commit to `/home/agent/workspace`, where the VM starts
its own Git history, and what comes back is the agent's commits and uncommitted changes since that commit. In clone mode, sbx mounts the
repository read-only at `/run/sandbox/source`; the agent commits in a private clone at the same path
as on the host, and localvm fetches the remote `sandbox-<name>`. localvm drives the VM with
`sbx exec`, `sbx cp` and `sbx run`, and the service's single port is published on
`127.0.0.1:<port>`.

## Two modes

By default, Docker Sandboxes mounts your project folder read-write into the VM. Docker documents why
that matters: build files, Git hooks, CI configuration or `.claude/` settings modified by the agent
can run code **on your host** the next time you run your usual commands. localvm never mounts a
folder read-write. Each project picks one of two modes with the `mode` key.

**snapshot** (default): nothing from the host is mounted.

- `prepare` exports one commit with `git archive`, never your working tree, `.git` history or local
  config. It refuses submodules, symlinks, files over 16 MiB and recognizable secrets. Agent, editor
  and credential folders (`.claude`, `.codex`, `.ssh`, `.env*`, `.mcp.json`…) are left out even if
  tracked (`localvm/snapshot.py`).
- What comes back is the agent's commits, each as a patch with its message, then its uncommitted
  changes, built in the VM from a disposable Git database that ignores the guest's Git config, hooks,
  filters and replace refs.
- Protects: everything on the host, including untracked and ignored files (`.env`). Costs: the
  agent sees one commit, no history.

**clone**: sbx's clone mode (`sbx create --clone`).

- The repository root is mounted **read-only** at `/run/sandbox/source`. The agent works and commits
  in a private clone inside the VM, at the same absolute path as on the host, on your checked-out
  branch.
- sbx adds a `sandbox-<name>` remote to your repository and fetches it once at creation. localvm
  fetches it again on `review`, through the sbx daemon socket. Nothing else is written to the host.
- Protects: your tracked files, `.git` and working tree (read-only mount). Gives the agent your
  history and other branches.
- Does **not** protect untracked and ignored files: the agent can read them, and it can read files
  you add after `create`, because the mount is live. Before `create`, localvm refuses when any
  untracked or ignored file name looks like a credential (`.env*`, `*.pem`, `*.key`, `id_rsa`,
  `credentials`, `.ssh/`, `.aws/`…). Move them away, or use snapshot mode. Dependency folders may
  trigger it (a `cacert.pem` inside `.venv/`): delete them before `create`, they are rebuilt anyway.
  The agent can also read `.git/config`, including any credential embedded in a remote URL.
- Instances of one project are not isolated from one another's commits: through the mount, every
  clone VM can read what localvm fetched from the others (`refs/sandboxes/<name>/*`).
- Only commits come back. `review` says so when the VM has uncommitted changes.

Both modes:

- `create` makes a VM with no skills, no static MCP, fixed CPU/memory, and a single port published on
  `127.0.0.1`. By default it adds only your project's network destinations to the VM's policy (see
  [Network profiles](#network-profiles)). It then checks all of this again before every command
  (`localvm/vm.py`, `envelope`): the mounts must be exactly none (snapshot) or the one read-only
  source mount (clone).
- `build`, `test`, `serve` and `health` run your adapter's four commands **inside the VM**. The guest
  first checks that its Docker Engine is not the host's (`localvm/guest/guest_common.py`).
- `agent` opens the agent interactively, with the bypass flag its official kit adds (Claude:
  `--dangerously-skip-permissions`). Running them that way is the reason for the box.
- `apply` creates the branch `localvm/<name>` from exactly what you reviewed, and never touches your
  working tree, index or `HEAD`.
- Every host Git command runs with hooks, fsmonitor and the repository's filter drivers disabled.
  Fetched commits are checked with `transfer.fsckObjects`, and diffs never use external diff or
  textconv.

## Requirements

| | |
|---|---|
| OS | Linux, x86_64 or arm64. Docker supports Ubuntu 24.04+ and does not support derivatives. Tested on Kubuntu 26.04. |
| Virtualization | KVM, `/dev/kvm` readable and writable by your user (`kvm` group) |
| sbx | **v0.54.1 exactly**. JSON fields and flags change between releases, so the version is pinned. |
| Docker account | `sbx login` is required by Docker Sandboxes. |
| Tools | Bash ≥ 4.4, Python ≥ 3.12 (standard library only), Git with your `user.name` and `user.email` set, `flock` (util-linux), `less` (optional), 12 GiB free |
| Host Docker | Optional. If readable, its ID is compared with the VM's engine. |
| Agents | Claude Code or Codex, official kits `docker.io/sbx/{claude,codex}`, signed in with a subscription (OAuth) |

Your project must be a Git repository. To use `build`, `test`, `serve` and `health`, it builds and
tests with Docker/Compose, and it exposes at most one service port.

Not covered: macOS and Windows, services running on the host (a local database, Ollama), GPUs,
several published ports, other mounts, local MCP servers and API-key billing.

## Install

```bash
git clone https://github.com/maxime-morel/localvm.git ~/src/localvm
~/src/localvm/install.sh            # links ~/.local/bin/localvm, adds bash completion
~/src/localvm/install.sh --uninstall
```

The installer is optional and idempotent. It symlinks `bin/localvm` into `${BIN_DIR:-~/.local/bin}`
and writes a completion stub that sources `localvm completion bash`. Completion covers commands,
options, the names of the project's active instances (also after `--from`) and the values of
`--note`. The command resolves the symlink and always runs the code of this checkout; it never loads
code from the current directory or from your project.
Without installing, `~/src/localvm/bin/localvm …` works the same.

## The demo, step by step

```bash
# 1. Install sbx (Ubuntu: Docker's apt repository, package docker-sbx) and sign in
sbx version          # must print v0.54.1
sbx login

# 2. Once, on an sbx install with NO existing sandbox: deny-all network, host integrations and telemetry off
localvm init-policy

# 3. Provider sign-in (subscription), before creating a VM
sbx secret set anthropic --oauth     # Claude
sbx secret set openai --oauth        # Codex

# 4. Demo repository and its configuration (add --mode clone for clone mode)
~/src/localvm/examples/init-demo.sh "$HOME/localvm-demo"
cd "$HOME/localvm-demo"
localvm doctor                       # one line per check, with the fix

# 5. Lifecycle
localvm agent claude                 # prepares t1 (HEAD, first free port), creates the VM, opens Claude
localvm test                         # once you quit the agent: the demo's tests, inside the VM
localvm serve                        # prints http://127.0.0.1:<port>/
localvm review                       # summary, warnings and diff; then "apply now? [y/N]"
git merge localvm/localvm-demo-t1    # the branch apply created
localvm destroy                      # type t1 to confirm
```

Without NAME, a command acts on the project's only active instance (not destroyed). With several,
name one: short (`t1`) or full (`localvm-demo-t1`). Names are never reused, so the next
`localvm agent claude` after a destroy prepares `t2`. Every lifecycle command ends with a
`next:` line, and `localvm status` says where an instance stands. `localvm list` shows this
project's instances with their phase, mode, port and VM state.

`init-demo.sh` runs `localvm init`, then adds what the demo needs from `examples/demo-config.json`:
its guest port, the Docker Hub destinations and the adapter.

## Commands

```
Project commands:
  init [--namespace NS] [--mode snapshot|clone]  write a minimal configuration
  config                                         validate it; show path, mode and binding
  doctor                                         check everything the first run needs
  init-policy                                    once, on an sbx install with no VM
  list [--names]                                 this project's instances
  completion bash                                print the bash completion script
  help [COMMAND]                                 this help, or one command's

Instance commands. NAME is short (t1) or full (<namespace>-t1); without NAME,
the project's only active instance:
  agent [NAME] [AGENT]  [--commit REF] [--port PORT] [--committed-only]
                        [--prompt TEXT] [--resume] [--model M] [--effort E]
                        [--text-terminal|--fullscreen]
  handoff [TARGET] [AGENT] --from SOURCE
                        [--note none|generate] [--send] [--model M] [--effort E] [--port PORT]
                        [--committed-only]
  review [NAME]         [--no-pager] [--squash]
  apply [NAME]          [--allow-control-files] [--ref BRANCH] [--replace] [--squash]
  destroy [NAME]        [--confirm NAME]
  status [NAME]         [--json]
  shell [NAME]
  stop [NAME]
  prepare [NAME]        --agent claude|codex [--commit REF] [--port PORT] [--committed-only]
  create [NAME]
  engine|build|test|serve|health [NAME]
  agent-smoke [NAME]
  copy SOURCE DEST
```

`--config FILE`, before the command, selects a configuration explicitly. `localvm help COMMAND`,
`COMMAND --help` and `-h` show one command with its options and an example.
Aliases use the exact same arguments, checks, lock and help as their full commands:

| Alias | Command |
|---|---|
| `ls` | `list` |
| `cp` | `copy` |
| `ssh` | `shell` (opens the shell through sbx; it uses no SSH server or network port) |
| `start` | `agent` (compatibility alias) |

For example, `localvm ls`, `localvm cp ./data/runs/run-a vm:data/runs/` and
`localvm ssh t2` work inside the project. `localvm help cp` and `localvm cp --help`
show the same help as `copy`; completion supports aliases too.

Inside your project, `localvm agent` opens the only active instance using its saved agent.
For example, after creating it with `localvm agent codex`, subsequent `localvm agent`
commands use Codex without repeating its name. There is no implicit choice between Codex and
Claude for a new instance: choose once with `localvm agent codex` or `localvm agent claude`. With several active instances, name one,
as in `localvm agent t1`. `localvm list` shows the agent of each instance, and `agent` prints
the selected agent and instance before opening the session.

| Invocation | Behavior |
|---|---|
| `localvm agent codex` | Create the next instance with Codex if none is active, or open the only active Codex instance. |
| `localvm agent t2 codex` | Create or open `t2` with Codex. Refuse if it already belongs to Claude. |
| `localvm agent t2` | Open `t2` with its saved agent. |
| `localvm agent` | Open the only active instance with its saved agent. |
| `localvm agent t2 --resume` | Open `t2` and continue its last conversation. |

`claude` works in the same positions. The bare words `codex` and `claude` select a provider;
to address an instance with one of those short names, use its full name, such as `demo-codex`.
The `--agent codex` spelling is accepted too, for compatibility; combining it with a positional provider is refused.

- `agent`: when the instance has no state yet, `agent` prepares it (the agent name is then required) and
  creates its VM, under one lock. Without NAME and with no active instance, it picks the next `t<N>`.
  On an existing instance, the positional agent name (or its compatibility spelling `--agent`)
  is accepted when it matches the saved agent. A different agent
  requires a new instance; `--commit`, `--port` and `--committed-only` are refused on an existing one.
  `agent` opens the agent; it does not launch your application. Without a terminal, `agent` refuses
  before preparing anything; scripts use `prepare`, `create` and `agent-smoke`. Codex runs in its
  text-terminal mode by default (`--text-terminal` spells it out); `--fullscreen` opts into the
  alternate screen. `--resume` continues the instance's last conversation (Claude `--continue`, Codex
  `resume --last`). `--model` and `--effort` choose the model and reasoning effort for this session
  only; each takes one word, passed as is, and the agent itself refuses an unknown value.
- `handoff`: continues an instance's work in another instance, usually with the other agent. See
  [Hand over to another agent](#hand-over-to-another-agent).
- `serve`: launches your application inside an existing VM with the configured adapter command,
  then prints its published URL on success. Whether it rebuilds the application or leaves it running
  in the background depends on your configuration. Exit the agent before running `serve`; the VM
  and your work are preserved. If the application runs in the background, you can open the agent
  again with `agent` and keep using the application in your browser.
- `prepare` and `create` do the first two steps alone, for scripts and for a VM without an agent
  session. `--commit` defaults to `HEAD`. A dirty working tree is refused; `--committed-only` exports
  the commit without your local changes. In clone mode the commit must be the checked-out `HEAD` on
  a branch, because sbx clones that branch. Without `--port`, the first port of the range that is free
  on the loopback and not reserved by another live instance, of any project, is used.
- `doctor` checks Linux, KVM, free disk, the environment, the sbx version and sign-in, the sbx host
  settings, the global deny-all policy, the provider sign-ins and the configuration. It is read-only,
  prints no sbx output, secret or URL, uploads nothing, and exits non-zero when a check fails.
- `status` is for people; `status --json` gives the same facts to scripts.
- `agent-smoke` asks the agent for a fixed marker, without a terminal.
- `copy SOURCE DEST` transfers data between the host and one VM, under its lock. See
  [Copy runtime data](#copy-runtime-data) for path rules and examples.
- `shell` opens `bash` in the VM, in the agent's working directory, as the agent's user, under the
  instance lock: to inspect the work, or to discard uncommitted changes that block `destroy` in clone
  mode. It needs a terminal, like `agent`. A failed last command in that shell is not an error of `shell`.
- One command at a time per instance: `agent` and `shell` hold the instance lock for the whole
  session. Another command on that instance is refused with the one that holds it, as in
  `t1 is in use by localvm agent (the agent session); quit it first`, or
  `t1 is in use by localvm review; wait for it to finish, then retry`.
- `destroy` checks the VM's current code changes. With none, no prior review is needed. Changed files
  or new commits require a matching review; pending clone edits or an unfetched HEAD are refused.
  A stopped VM may restart to perform the check. Ignored runtime data is still deleted, so export it
  with `copy` first. On a
  terminal it asks you to type the short name; without one, pass `--confirm NAME`. An instance with no
  VM (prepared but never created, or removed from sbx by hand) is only marked removed, after the same
  confirmation; one left in `creating` keeps its manual recovery.

The questions (`destroy`, `apply` with control files, the end of `review`) appear only when both
stdin and stdout are a terminal, and they want a typed answer, never a default yes. Without a
terminal, the same refusals and flags apply as in scripts.

### Codex terminal and clipboard

`localvm agent` opens Codex with `--no-alt-screen` and `-c 'tui.copy_on_select="never"'` by default.
The first preserves the terminal scrollback; the second disables Codex's automatic clipboard copy
on mouse release. Use the terminal's selection and copy/paste shortcuts (commonly Ctrl+Shift+C and
Ctrl+Shift+V). Hold Shift while selecting if the application captures the mouse. This avoids relying
on a graphical clipboard client inside the VM. A manual in-app clipboard action may still fail when
no clipboard backend is available; a `Broken pipe` message there does not imply that Git work was lost.

`--text-terminal` is the explicit spelling of the default. `localvm agent --fullscreen` restores
the alternate-screen UI. Both flags are Codex-only and cannot be combined. Existing sessions keep
their launch settings until you exit and reopen them. The flags do not enable host clipboard access
or change the sbx host-integration policy. The options are documented in the
[Codex CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli) and its
[configuration schema](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/config.schema.json).

### What the agent knows about its VM

Each new interactive session receives localvm context through Codex `developer_instructions` or
Claude `--append-system-prompt`. It describes snapshot versus clone, the VM workspace and base,
the host-only review/apply/merge boundary, and the configured build/test/serve/health commands.
It adapts branch instructions to snapshot: the host's `main` and history are absent, so a task branch
starts at the current sandbox branch instead. The project's other rules still apply.

With an adapter, localvm supplies a small session helper outside the workspace. Its commands call
the same adapter and private Docker checks as the host CLI. Compose-dependent test scripts still
need the environment their project requires, such as UID and GID. The agent is told that a source
edit or commit does not update a running image: check for active jobs, rebuild/restart with the
configured serve command, then verify the result. An active job should defer restart.

After a [handoff](#hand-over-to-another-agent), one more line names the instance the work came from
(`git log handoff/<source>` shows it) and, when work came back, the ref that holds the previous state.
In clone mode, it also says when carried uncommitted files need a commit to be reviewed.
These instructions and helpers do not modify project `AGENTS.md`, tracked files or the review diff.
They apply on the next session launch, including to an existing VM. The helper is removed when the
session exits; background application containers keep running. Projects without an adapter receive
the VM/Git context and retain their own development commands.

## Your own project

Run `localvm init` from your repository. It writes a minimal
`${XDG_CONFIG_HOME:-~/.config}/localvm/projects/<namespace>.json`: no adapter and no network
destination. It refuses to overwrite one and prints the keys to edit. The configuration lives
**outside the repository**, so the agent can never change it through a patch or a commit. localvm
finds it by matching its `repo` with `git rev-parse --show-toplevel`, and refuses when none or several
match.

State (archives, patches, reviews) lives in `${XDG_STATE_HOME:-~/.local/state}/localvm/<namespace>/`,
at 0700, outside the repository too.

Every key is required except `review`, `adapter`, `network_mode` and `network_udp`.
Unknown keys are refused.

| Key | Meaning |
|---|---|
| `version` | `1` |
| `mode` | `"snapshot"` or `"clone"` (see above). |
| `repo` | Repository root, absolute (or `~/…`) |
| `namespace` | Prefix of every instance name; also the file name and the state folder |
| `ports` | `guest`: the port your service listens on in the VM. `min`/`max`: allowed host ports. `init` picks the first block of 100 from 18400 that no other project's range touches. |
| `resources` | CPUs and memory of the VM (`1g`..`32g`) |
| `agents` | Kit per agent, `:latest` or pinned `@sha256:` |
| `network` | Exact `host:port` destinations your build and tests need (registries, package mirrors). No wildcard, CIDR or URL. |
| `network_mode` | Optional: `"restricted"` (default) or `"open"`. Open allows outbound TCP to all destinations for this instance; its `network` list is retained but does not restrict egress. |
| `network_udp` | Optional boolean, default `false`. Only permitted with `network_mode: "open"`. Requests a scoped UDP allow rule too; both sbx experimental settings must already be enabled by the operator. |
| `review` | Optional. `"squash": true` makes `review` and `apply` write one commit per review by default (see [Review and apply](#review-and-apply)). `"control_paths": [...]`: up to 64 extra control paths, no wildcard (`*?[]{}!\`), no duplicates (compared case-insensitively). A name without `/` is a file name matched at any depth (`deploy.sh`). A path ending in `/` is a folder matched from the repository root (`scripts/`, `tools/ci/`). They only extend the [built-in list](docs/control-files.md); nothing can be removed from it. |
| `adapter` | Optional. `kind: "commands"` and four argv arrays: `build`, `test`, `serve`, `health`. No shell is involved. They run in the VM's working directory: `/home/agent/workspace` (snapshot) or the repository path (clone). Without it, `create` skips the guest engine check and `engine`, `build`, `test`, `serve` and `health` are refused. |

`examples/demo-config.json` holds the demo's adapter and network: a Compose service `app` on port
9010, Python tests, and the Docker Hub destinations its image pull needs.

Any change to the configuration, the mode and the optional keys included, changes its binding hash.
An absent optional key is hashed as absent, so writing a default explicitly (`"network_mode":
"restricted"`) changes the binding too. Existing instances then refuse to run, and you prepare new
ones.

The network list is where most of the adaptation work goes. Start with what your Dockerfile and package
manager download, run `create` and `build`, and read `sbx policy log` to see what was blocked. The rules
that the official kits add themselves (provider APIs, GitHub, `deb.debian.org:80`) are already known.

In snapshot mode, mark project data `export-ignore` in `.gitattributes` to keep it out of the VM, and
keep build outputs in `.gitignore`: the patch holds every file the agent left in the workspace that
is not ignored.

## Network profiles

Each project picks one of two profiles with `network_mode`.

**restricted** (the default, when `network_mode` is absent): only the listed exact TCP destinations
and the known agent-kit destinations are permitted. Unknown grants, including an unexpected wildcard
or UDP grant, are refused.

**open** is a trade-off: the application can reach any destination, and so can the agent, which
can then send anything it reads to any server. Use it only when the application cannot work with a
fixed list.

For an application that discovers its destinations while running, such as a crawler or a tool that
calls URLs its users type, add this to its **external project configuration before preparing a new
instance**:

```json
"network_mode": "open",
"network_udp": false
```

Open adds a TCP `**` allow rule scoped to this instance. It keeps global deny-all, rejects global
allow rules, preserves the kit-integration deny rules, and does not change another VM's rules.
The selected profile is saved in the instance and shown by `config` and `status`. localvm verifies
its grants before running commands. Both the application and the coding agent have the opened access;
the VM still has its existing filesystem, Docker, MCP and loopback-port boundaries. Allowed
destinations can receive any data the agent can read.

Open changes permitted destinations, not the network implementation. Docker Sandboxes proxies TCP;
ICMP remains blocked. Tools that rely on raw packets, ICMP or local-network discovery will see a
different network than on a conventional host; use a dedicated conventional VM for those. See
Docker's [isolation documentation](https://docs.docker.com/ai/sandboxes/security/isolation/).

If the application needs external UDP, also set `"network_udp": true`. localvm checks these sbx
settings and refuses with the missing command instead of enabling installation-wide features itself:

```bash
sbx settings set platform.allowExperimentalFeatures true
sbx settings set feature.udp-egress true
```

These switches enable an experimental capability for the sbx installation; they do not add allow
rules to other VMs. localvm grants UDP only to an instance configured to request it. Docker still
blocks some UDP destinations, notably local-network destinations, even with an open rule. See
[Docker's UDP limitations](https://docs.docker.com/ai/governance/local/network-rules/#allow-outbound-udp).

Changing either key changes the binding. An existing instance must keep its original configuration
to remain usable: finish its review/apply/export/destroy cycle before editing that configuration.
To keep it alongside a new open instance, use a separate external configuration with a different
namespace and select it with `--config`. Do not add wildcard rules manually: a restricted instance
will correctly refuse them. localvm never resets global policy to make a profile work.

## Review and apply

`review [NAME]` takes a fresh snapshot of the VM's work and shows **each commit that `apply` will
write**: a table of the commits (instance, agent, subject, size, control files), the files changed in
total, the control-file warning for every commit, then each commit with its message exactly as it will
be committed, its files and its diff. A commit can add a file that a later commit removes: the total
diff hides it, the history would keep it, so each commit is shown and checked. In `less`, `/===` jumps
from commit to commit. The review is shown in `less -R -X -F` (the text stays on screen, and a short
review is printed directly), or as plain text with `--no-pager` or without a terminal. Every terminal
control coming from the VM is escaped before display, and `less` runs with `LESSSECURE=1`. What `apply`
will use is saved with its digest. On a terminal, `review` then asks `apply now? [y/N]` and runs the
same `apply`, control-file question included, under the same lock.

`review --squash` shows only the total diff, and `apply` then makes one commit for the whole review.
`"review": {"squash": true}` in the project configuration makes it the default. A review falls back to
one commit, and says why, when the VM history does not start from the import (snapshot), has more than
100 commits, or more than 32 MiB of changes in its commits.

What the history keeps of the VM's:

- Merges are followed on their first parent: a merge becomes one commit whose diff is against its first
  parent, so the merged branch's own commits are shown inside it and do not enter your history.
- Messages are cleaned: control and Unicode format characters removed, the subject cut at 200
  characters and the message at 8 KiB. Lines such as `Signed-off-by:` or `Co-authored-by:` are
  removed: the agent cannot certify or credit anyone in your history. localvm adds
  `Instance: <name>` and `Reviewed: sha256:<digest>`.
- The VM's author names are ignored: each commit is authored `<agent> via localvm
  <agent@localvm.invalid>` by the agent of the instance that made it (see
  [Hand over](#hand-over-to-another-agent)), and you are the committer.

When a snapshot has no code changes, review records the empty patch but prints only:

```text
localvm review localvm-demo-t2 (snapshot)
no code changes.
next: localvm destroy t2
```

There is no patch path, empty file inventory or control-file warning to inspect in that case.
A clone with no new commits gets an equally short result; pending uncommitted changes still produce
their warning and a next step to commit or discard them. New commits are kept visible even if their
file diff is empty.

- **snapshot**: the commits of the VM's `HEAD` since the import, then its uncommitted changes as a last
  commit, `localvm: uncommitted work from <name>`. Without any VM commit, this is one commit,
  `localvm: reviewed work from <name>`. The total patch against the imported commit is also saved as
  `changes-<digest>.patch` in the state.
- **clone**: `git fetch sandbox-<name>`, then every branch with commits that are neither the base nor
  a branch the VM was cloned with; each branch from the last commit it shares with them. localvm first checks that the remote is exactly the one sbx writes
  (URL, refspecs, and an upload-pack that runs `sbx upload-pack` through the sandboxd socket); its
  command runs on the host. When the VM has uncommitted changes, the review header says that they are
  not part of it: ask the agent to commit them, then review again.

`apply [NAME]` takes **exactly what was last reviewed** and creates the branch `localvm/<name>`. It
never touches your working tree, index or `HEAD`, so it works on a dirty tree and on any branch. It
refuses when the branch already exists, unless you pass `--replace` or type `yes` on a terminal (the
branch then moves to this review, and apply names its old commit; keep it with `git branch` first if
you want it, since `destroy` deletes the branch and its reflog; a branch that a
worktree has checked out is never moved). It also refuses when the reviewed content touches control
files (hooks, CI, Dockerfile, Compose, build files, agent settings and instructions, links, executable
bits…) unless you pass `--allow-control-files`, or type `yes` on a terminal. That list is a warning, never a safety
guarantee: read every line. The list is the same for `review` and `apply`, and `localvm config` shows
the project's extra paths. Then merge it: `git merge localvm/<name>`.

In both modes, `apply` replays each reviewed patch in turn with `git apply --cached` on a private index
in the state folder, then writes the commits with `git commit-tree`. The committer is your Git identity
(refused, with the command to set it, when `user.name` or `user.email` is unset). The commits are not
signed; no signing program runs. The repository's `apply.whitespace` setting is not used: the lines
are applied as reviewed. Before any question, the commits must add up to the reviewed total. `--squash`
writes one commit for the whole review, even after a review per commit; the control-file check then
covers the total only, since no intermediate commit enters your history.

- **snapshot**: on top of the imported commit. If your branch moved since then, `git merge` merges as
  usual. No VM Git object enters your repository. A patch that writes a path the imported commit has
  but the VM never saw (a tracked `.env.example` left out of the import, an `export-ignore` file) is
  refused with the patch path: copy that change by hand, or `apply --squash` when only an intermediate
  commit touches it.
- **clone**: on top of the commit where the VM branch left your history, and each new commit must have
  exactly the files of the VM commit it replays. The commits on `localvm/<name>` are new ones, not the
  VM's: `refs/sandboxes/<name>/*` keep the VM's. When several branches carry new commits, pick one
  with `--ref BRANCH`.

### Control files

A changed path is a control file when it can run code on your host once applied: CI and Git hooks,
agent instructions and settings, Dockerfiles and Compose files, build, package and test-runner
configuration, the paths the snapshot import leaves out, and any symlink, submodule or executable
file that is added, removed or changed. The full list is in
[docs/control-files.md](docs/control-files.md); `review.control_paths` extends it per project.

### Destroy

`destroy` checks the current VM under its lock before asking for confirmation. With no code changes,
it says `no code changes; review not required` and continues without requiring a previous `review`.
If code changed, snapshot mode requires a patch identical to the last review. In clone mode, sbx
drops the clone on `rm`, so localvm fetches again and requires any new commits to match the review,
a VM `HEAD` that is a fetched branch tip, and no uncommitted changes. Failure to inspect the work
still refuses deletion. `--confirm` supplies the name confirmation; it does not bypass these checks.
An instance whose work was [handed over](#hand-over-to-another-agent) needs no review of its own
while its current work is exactly what was carried and the other instance reached `ready`: its
review covers that work. In clone mode, that means its `HEAD` is still the carried commit, no other
branch has new commits, and its uncommitted changes are none or exactly the carried ones. When current reviewed changes were not applied, `destroy` says where the
reviewed work stays: the patch in the state folder (snapshot), or `refs/sandboxes/<name>/*`, which survive
`rm` (clone). sbx's own warning about clone commits on `rm` is not shown: localvm has checked them
just before, and prints one line once the VM is removed.

The empty-code case still deletes ignored data, containers and images. Export runtime results with
`copy` before destroying. A stopped VM may need to start briefly to inspect its code; `stop` alone
does not make its work inspectable on the host.

After the VM is removed, `destroy` tidies the repository and says what it did. It deletes
`localvm/<name>` once another local branch contains it (merge first, then destroy), unless a worktree
has it checked out, and each `refs/sandboxes/<name>/*` ref whose commit a local branch contains, or
whose commits were applied, as new commits, on a `localvm/<name>` that was then merged. A
detached `HEAD` does not count: it keeps nothing alive. Every other ref is kept and named, with the
command to keep it as a branch. A ref that moved meanwhile is never deleted.

## Hand over to another agent

An instance keeps the agent it was created with: each sandbox runs one kit, with its own image,
network rules and sign-in. To continue the same work with the other agent, for example when one runs
out of quota, hand it over:

```bash
localvm handoff codex --from t1     # t1 (Claude) continues in a new instance with Codex
localvm review t2                   # one review for the work of both agents
```

| Invocation | Behavior |
|---|---|
| `localvm handoff codex --from t1` | Create the next instance with Codex, starting from t1's current work. |
| `localvm handoff t5 claude --from t1` | The same, with a chosen name. The source's own agent is allowed: a fresh session without its history. |
| `localvm handoff t1 --from t2` | Bring t2's work back into t1, which keeps its agent and resumes its conversation. |

**What is carried.** In snapshot mode, the new instance gets the source's import (the same archive,
checked by its digest), the commits of the source's current branch as a Git bundle, and its
uncommitted and untracked files as a patch. They go from VM to VM through private files on the host;
your repository is not touched. Clone mode carries the branch through Git instead (see below). In the target, the tag `handoff/<source>` marks the hand-over point, so its agent finds the
earlier work in `git log`. Not carried: other branches, the stash, ignored files (dependencies,
builds, data) and data copied in with `copy`; `handoff` lists what it leaves behind. The source is only
read: its agent session may stay open, and the source keeps running until you stop it. Work that its
agent is still writing is carried as it is at that moment.

**The note.** The new agent starts without the source's conversation, so `handoff` asks how to start:

- `none` (default): no note; you give your own instructions in the new session.
- `generate`: the source's agent summarizes its own session (goal, state, changes, next steps, last
  tests, pitfalls). It needs quota left, so hand over before the quota runs out. On any failure (quota,
  sign-in, timeout), `handoff` continues without a note, and the agent's output is not shown. The
  agent writes it in a copy of its last conversation (for Codex, the most recently written one), so
  its own conversation, even open, never sees the request.

The note is saved in the target's state folder, never in the workspace, so it never appears in a
review. You can read it, edit it (with `LOCALVM_EDITOR`, `VISUAL` or `EDITOR`; vi-family editors run
without modelines), and send it as the first message, with a model and an effort for that session. A
note over 16 KiB is not sent: paste it yourself. `--note`, `--send`, `--model` and `--effort` answer
these questions in advance. `~/.config/localvm/handoff-prompt.md`, when it exists, replaces the
default request.

**Back to an existing instance.** `localvm handoff t1 --from t2` needs both instances to come from the
same import (snapshot mode; in clone mode, the same project), and t1's session to be closed. t1's
current work, uncommitted changes included, is first saved in its VM as
`refs/localvm/before-handoff-<n>`. If t1 changed after it handed its work over, `handoff` lists the
changed files (clone mode: its new commits, by subject, and whether it has uncommitted changes);
nothing is merged. Then t1's agent resumes its last conversation,
and its context says where the previous state is.

**Review, apply and destroy.** The target starts from the same import as the source (clone mode: from
the source's commits), so its review covers the work of every agent since your original commit, with
every control-file warning, and names the instance the work came from. Each commit keeps the instance that made it, through returns and
further handoffs: `handoff` records which instance made each commit it carries, and `apply` authors
each commit with that instance's agent and names it in `Instance:`. The last commit, the uncommitted
work, is the target's, with a `Co-authored-by` trailer for the agents whose uncommitted files were
carried into it. With `--squash`, the single commit lists the earlier instances
(`Handed over from: …`) and adds a `Co-authored-by` trailer for each other agent. The source
may then be destroyed without its own review, as long as its work is still exactly what was carried.
`status` and `list` show the link on both sides.

**Clone mode.** localvm fetches the source's branch through its `sandbox-<name>` remote, as `review`
does, then the target fetches that branch from the read-only source mount
(`refs/sandboxes/<source>/<branch>`) and checks that it is exactly the commit localvm read. No bundle
and no host file carry the commits. The source must be on a branch: a detached `HEAD` is refused,
since only branches reach the host.

- A new target is a clone of your checked-out branch, as `agent` makes one, with the same checks: a
  dirty working tree needs `--committed-only`. Inside the VM only, its branch then points at the
  source's commits, so it does not have the commits you made after the source was created. Its review
  starts where the agents' commits leave your history, so it shows their work and nothing of yours.
- The uncommitted and untracked files travel as a patch and stay uncommitted in the target. Clone mode
  reviews commits only, so they are not reviewed until an agent commits them: `handoff` says so, and
  so does the target's agent context.

## Copy runtime data

Snapshot imports only committed code. Ignored results, databases and other runtime files are
absent until explicitly copied. `copy` transfers one regular file or directory recursively; it does
not mount anything. Create the VM first, then exit any agent or shell session before copying:

```bash
localvm prepare --agent codex
localvm create
localvm copy ./data/runs/run-a vm:data/runs/
localvm serve
localvm agent
```

Exactly one endpoint must be a VM path:

| Endpoint | Meaning |
|---|---|
| `./data/runs/run-a` | Host path relative to the terminal's current directory; absolute paths also work. |
| `vm:data/runs/` | The project's only active instance; path relative to its workspace root, even from a host subdirectory. |
| `t1:data/runs/` | Explicit short instance name; a full name such as `localvm-demo-t1:` also works. |
| `vm:/home/agent/workspace/data/runs/` | Absolute guest path, still required to be inside its project workspace. |

An existing destination directory receives the source basename. A trailing slash requests a
destination directory and creates missing parents. A missing destination without a trailing slash
names the copied file or directory itself. Existing files or trees are never overwritten or merged,
including when empty. Use a new destination name for another copy. VM-to-VM and host-to-host copies
are refused. For a literal colon in a host filename, prefix the path with `./`.

Export results **before destroying the VM**:

```bash
localvm copy vm:data/runs/run-a ../localvm-exports/
# An explicit instance works in either direction:
localvm copy t1:data/runs/run-a ../localvm-exports-second/
```

Exports into any Git repository require an ignored destination and refuse tracked paths or Git
metadata. For code, continue using `review` and `apply`. An imported data tree should also be ignored
in the guest repository, so it stays out of the code diff. The copied data is readable by the agent;
the originals are unchanged, and guest copies disappear with `destroy`. Review does not back up
ignored runtime data.

Each copy is limited to **1 GiB of file contents and 50,000 entries**. Symlinks, hardlinks, special
files, credential-like paths and Git/agent credential folders are refused. Uploads also use the
recognizable-secret detector; failures identify a file but withhold the value. Downloads are streamed
with a hard size limit, validated before installation, and installed without replacing an existing
path. Files become ordinary non-executable data (0644; directories 0755); ownership, timestamps,
ACLs and executable bits are not preserved.

The instance lock serializes localvm commands, not the application running in the background. Copy
finished results, and stop writers or use an application-native database backup when consistency
matters. A failed transfer may leave newly created parent directories, but installs no partial
destination tree.

For a complete walk-through with a Compose web application and its runtime data, see
[examples/compose-web-app.md](examples/compose-web-app.md).

## What this does not protect

Read Docker's own [isolation](https://docs.docker.com/ai/sandboxes/security/isolation/) and
[network](https://docs.docker.com/ai/governance/local/network-rules/) pages. In short:

- **Allowed destinations can receive data.** The agent sends the code it reads to its model provider.
  Docker Hub, GitHub or PyPI access can also carry data out if the agent holds valid credentials there.
- **Clone mode exposes the whole repository folder**, read-only: untracked and ignored files, files
  added later, and `.git` itself, with the commits fetched from the project's other instances. The
  secret-name check runs once, before `create`.
- **The work is untrusted.** A clean warning list proves nothing. Read every line before applying,
  and before running anything from it on the host.
- **The VM is not a quality gate.** Tests passing inside the VM say nothing about tests the agent
  rewrote.
- **sbx is the trust anchor.** localvm checks what `sbx inspect`, `sbx policy ls` and the remote sbx
  writes report. It cannot attest a hostile guest or a compromised hypervisor.
- Model-provider clients have their own telemetry. Only sbx's is turned off here
  (`SBX_NO_TELEMETRY=1` and `telemetry.disabled`).

## Recovering an interrupted creation

`create` writes the phase `creating` to `state.json` just before asking sbx for the VM. If sbx exits
with an error (a Docker sign-in refresh that fails with 401, for example), localvm checks that no VM
of that name exists and, in clone mode, that the host repository has no `sandbox-<name>` remote. Only
then does it return the instance to `prepared`, so `localvm create <name>` can simply be run again.

If the command times out or is killed, if `sbx ls` cannot be read, or if sbx left a VM or a remote
behind, no VM ID is recorded, the phase stays `creating`, and localvm refuses to adopt or retry.
Ownership can then only be judged on clues, in `sbx inspect <name> --json`:

- `created_at` comes just after the last write of the host's `state.json`;
- `kits` holds the profile's kit;
- `cpus` and `memory` match the project configuration;
- `ports` is `127.0.0.1:<port>-><guest port>/tcp4` (absent or null if the VM is stopped);
- `runtime_mounts` is empty, and `host_mounts` is empty (snapshot) or holds only the read-only
  `/run/sandbox/source` mount of your repository (clone).

These clues make ownership probable, not certain. A name alone proves nothing. If in doubt, delete
nothing. If the VM holds work, export it by hand with `sbx exec` first (in clone mode,
`git fetch sandbox-<name>` from the repository). Only then may you remove it with `sbx rm <name>`, and
prepare a **new** name.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The tests cover configuration discovery and `init`, the modes and the binding, short names and
instance resolution, the archive and the guest export, review and apply in both modes on real Git
repositories, the typed confirmations (on a pseudo-terminal and without one), `doctor`, the host
guards, the installer, the help and completion, and the order of the Bash lifecycle with a recording
fake helper. They also cover the scoped network profiles, UDP opt-in, copy round trips through the
staged guest script, archive traversal/link attacks, size limits and protection of tracked host files.
For `handoff`, the guest script runs on real Git repositories (commits, uncommitted and untracked
files, deletions, the saved previous state; in clone mode, clones sharing the objects of a repository
that stands for the source mount) and the host flow runs against local folders standing in for the
VMs, in both modes: the note, the review of both agents' work, the lineage in `apply`, the return
direction and `destroy`.
They need neither sbx, KVM, Docker nor the network. The shell scripts are checked with ShellCheck:

```bash
shellcheck bin/localvm install.sh examples/init-demo.sh
```

## License

Copyright (c) 2026 Maxime Morel-Bailly. Released under the [MIT License](LICENSE). Provided as is,
as a worked example to read and adapt, not as a product.

localvm is an independent project, not affiliated with or endorsed by Docker, Inc.
