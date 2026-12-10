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

On Linux with KVM, [sbx](#requirements) v0.56.0 or later signed in (`sbx login`), Python ≥ 3.12 and Git:

```bash
git clone https://github.com/maxime-morel/localvm.git ~/src/localvm
~/src/localvm/install.sh                  # links ~/.local/bin/localvm, adds bash completion
localvm init-policy                       # once: deny-all network, sbx integrations and telemetry off
sbx secret set openai --oauth             # Codex only: Claude asks for /login in its first session
~/src/localvm/examples/init-demo.sh "$HOME/localvm-demo"   # add --mode clone for clone mode
cd ~/localvm-demo
localvm doctor                            # one line per check, with the fix
localvm agent claude                      # ask for a change, then quit the agent
localvm test                              # the demo's tests, inside the VM
localvm serve                             # prints ready: http://127.0.0.1:<port>/
localvm review                            # read the diff, answer y to apply
git merge localvm/localvm-demo-t1         # the branch apply created
localvm destroy                           # type t1 to confirm
```

`init-policy` changes the whole sbx installation, so it refuses while any sandbox exists.

The reasoning, the tests and what went wrong along the way are in the
[write-up](https://mmb.sh/en/posts/docker-sandboxes-ai-agents-microvm/)
([also in French](https://mmb.sh/posts/docker-sandboxes-agents-ia-microvm/)).

## How it works

<p align="center">
  <img src="docs/how-it-works.svg" width="720"
       alt="Snapshot mode sends one commit into the microVM and gets a patch back; clone mode mounts the repository read-only and fetches the agent's commits. Both go through localvm review, then localvm apply creates the branch localvm/&lt;name&gt;, which you merge yourself.">
</p>

By default, Docker Sandboxes mounts your project folder read-write into the VM, so a build file, Git
hook or `.claude/` setting changed by the agent can run code on your host later. localvm never
mounts a folder read-write. Each project picks one of two modes:

| | **snapshot** (default) | **clone** |
|---|---|---|
| What enters the VM | One commit, exported with `git archive`: no history, no untracked file | The repository folder, mounted read-only and live |
| Where the agent works | `/home/agent/workspace`, in a fresh Git history | A private clone at the same path as on the host, on your branch |
| What comes back | Its commits and its uncommitted changes | Its commits only, fetched from the `sandbox-<name>` remote |
| Protects | Everything on the host, untracked and ignored files (`.env`) included | Tracked files, `.git` and the working tree |
| Does not protect | | Untracked and ignored files, files added later, `.git/config`: the agent can read them |
| Choose it when | The agent needs only the code | The agent needs history and other branches |

In both modes the VM has no skills, no static MCP and a single port on `127.0.0.1`, and localvm
checks this again before every command. Host Git commands run with hooks and filter drivers
disabled. Details: [docs/modes.md](docs/modes.md).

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

## Requirements

| | |
|---|---|
| OS | Linux, x86_64 or arm64. Docker supports Ubuntu 24.04+ and does not support derivatives. Tested on Kubuntu 26.04. |
| Virtualization | KVM, `/dev/kvm` readable and writable by your user (`kvm` group) |
| sbx | **v0.56.0 or later**, last tested with v0.56.0; older versions are refused. On Ubuntu: Docker's apt repository, package `docker-sbx` ([updating sbx](docs/troubleshooting.md#updating-sbx)). |
| Docker account | `sbx login` is required by Docker Sandboxes. |
| Tools | Bash ≥ 4.4, Python ≥ 3.12 (standard library only), Git with your `user.name` and `user.email` set, `flock` (util-linux), `less` (optional), 12 GiB free |
| Host Docker | Optional. If readable, its ID is compared with the VM's engine. |
| Agents | Claude Code or Codex, official kits `docker.io/sbx/{claude,codex}`, signed in with a subscription (OAuth) |

Your project must be a Git repository. To use `build`, `test`, `serve` and `health`, it builds and
tests with Docker/Compose, and it exposes at most one service port.

Not covered: macOS and Windows, services running on the host (a local database, Ollama), GPUs,
several published ports, other mounts, local MCP servers and API-key billing.

`install.sh` is optional and idempotent; `install.sh --uninstall` removes what it added. It symlinks
`bin/localvm` into `${BIN_DIR:-~/.local/bin}` and writes a bash completion stub. The command always
runs the code of this checkout, never code from the current directory or your project. Without
installing, `~/src/localvm/bin/localvm …` works the same.

## Commands

| Command | What it does |
|---|---|
| [`localvm agent claude`](docs/commands.md#agent) | Open Claude in the active instance, or create the next one (`t1`, `t2`…) |
| `localvm agent t2` | Reopen `t2` with its saved agent |
| `localvm agent t2 --resume` | Continue its last conversation |
| [`localvm test`](docs/commands.md#build-test-serve-health) | Run the project's tests inside the VM |
| `localvm serve` | Start the app, check it, print its address |
| [`localvm review`](docs/review-and-apply.md) | Show each commit `apply` will write, then offer to apply |
| `localvm review --squash` | Show only the total diff; `apply` makes one commit |
| `localvm review --export` | Write the review to a file instead of showing it |
| [`localvm apply`](docs/review-and-apply.md#apply) | Create `localvm/<name>` from the last review; your tree is untouched |
| [`localvm handoff codex --from t1`](docs/handoff.md) | Continue t1's work in a new instance with the other agent |
| [`localvm copy vm:data/runs/a ../exports/`](docs/copy.md) | Copy runtime data out of (or into) the VM |
| [`localvm destroy`](docs/review-and-apply.md#destroy) | Delete the VM once its work is applied |
| `localvm list` · `status` | This project's instances, and where one stands |

Without a name, a command acts on the project's only active instance; with several, name one, short
(`t1`) or full (`localvm-demo-t1`). All commands and options:
[docs/commands.md](docs/commands.md), or `localvm help COMMAND`.

## Your own project

Run `localvm init` in your repository. It writes a minimal configuration to
`~/.config/localvm/projects/<namespace>.json`, **outside the repository**, so the agent can never
change it. Then edit what your project needs:

- `network.allow`: the exact `host:port` destinations your build and tests need. This is where most
  of the work goes: start with what your Dockerfile and package manager download, run `create` and
  `build`, and read `sbx policy log` to see what was blocked. An application that discovers its
  destinations while running needs the [open profile](docs/network.md).
- `adapter`: up to four commands, `build`, `test`, `serve` and `health`, run inside the VM.
- `ports.guest`: the port your service listens on in the VM.
- `mode`: `snapshot` or `clone`.

Edit it with `localvm config edit`; existing instances keep the settings they were created with.
Every key: [docs/configuration.md](docs/configuration.md). A worked example with a
Compose web application and its runtime data: [examples/compose-web-app.md](examples/compose-web-app.md).

## Documentation

- [Snapshot and clone modes](docs/modes.md): what enters the VM, what comes back, the checks
- [Commands](docs/commands.md): every command and option, `agent` in detail
- [Review, apply and destroy](docs/review-and-apply.md): what the review shows, what your history
  keeps, when `destroy` refuses
- [Control files](docs/control-files.md): the paths `apply` refuses until you confirm
- [Hand over to another agent](docs/handoff.md): continue the work with Codex after Claude, or back
- [Copy runtime data](docs/copy.md): data the snapshot leaves out, exports before `destroy`
- [Project configuration](docs/configuration.md) and [network profiles](docs/network.md)
- [Troubleshooting](docs/troubleshooting.md): updating sbx, Codex clipboard, a VM that fails its
  checks, an interrupted `create`

## Tests

```bash
python3 -m unittest discover -s tests -t .
shellcheck bin/localvm install.sh examples/init-demo.sh
```

The tests need neither sbx, KVM, Docker nor the network. They run review, apply and handoff on real
Git repositories, and the Bash lifecycle against a recording fake helper.

## License

Copyright (c) 2026 Maxime Morel-Bailly. Released under the [MIT License](LICENSE). Provided as is,
as a worked example to read and adapt, not as a product.

localvm is an independent project, not affiliated with or endorsed by Docker, Inc.
