# Project configuration

Back to the [README](../README.md#your-own-project).

## Where it lives

Run `localvm init` from your repository. It writes a minimal
`${XDG_CONFIG_HOME:-~/.config}/localvm/projects/<namespace>.json`: no adapter and no network
destination. It refuses to overwrite one and prints the keys to edit. The configuration lives
**outside the repository**, so the agent can never change it through a patch or a commit. localvm
finds it by matching its `repo` with `git rev-parse --show-toplevel`, and refuses when none or several
match. `--config FILE`, before the command, selects one explicitly.

State (archives, patches, reviews) lives in `${XDG_STATE_HOME:-~/.local/state}/localvm/<namespace>/`,
at 0700, outside the repository too.

## Keys

Every key is required except `review`, `adapter`, `network_mode` and `network_udp`.
Unknown keys are refused.

| Key | Meaning |
|---|---|
| `version` | `1` |
| `mode` | `"snapshot"` or `"clone"` (see [modes](modes.md)). |
| `repo` | Repository root, absolute (or `~/…`) |
| `namespace` | Prefix of every instance name; also the file name and the state folder |
| `ports` | `guest`: the port your service listens on in the VM. `min`/`max`: allowed host ports. `init` picks the first block of 100 from 18400 that no other project's range touches. |
| `resources` | CPUs and memory of the VM (`1g`..`32g`) |
| `agents` | Kit per agent: the official sbx image (`docker.io/sbx/claude`, `docker.io/sbx/codex`), `:latest` or pinned `@sha256:` |
| `network` | Exact `host:port` destinations your build and tests need (registries, package mirrors). No wildcard, CIDR or URL. |
| `network_mode` | Optional: `"restricted"` (default) or `"open"`. See [Network profiles](network.md). |
| `network_udp` | Optional boolean, default `false`. Only permitted with `network_mode: "open"`. See [Network profiles](network.md). |
| `review` | Optional. `"squash": true` makes `review` and `apply` write one commit per review by default (see [Review and apply](review-and-apply.md)). `"control_paths": [...]`: up to 64 extra control paths, no wildcard (`*?[]{}!\`), no duplicates (compared case-insensitively). A name without `/` is a file name matched at any depth (`deploy.sh`). A path ending in `/` is a folder matched from the repository root (`scripts/`, `tools/ci/`). They only extend the [built-in list](control-files.md); nothing can be removed from it. |
| `adapter` | Optional. `kind: "commands"` and four argv arrays: `build`, `test`, `serve`, `health`. No shell is involved. They run in the VM's working directory: `/home/agent/workspace` (snapshot) or the repository path (clone). Without it, `create` skips the guest engine check and `engine`, `build`, `test`, `serve` and `health` are refused. |

`examples/demo-config.json` holds the demo's adapter and network: a Compose service `app` on port
9010, Python tests, and the Docker Hub destinations its image pull needs. `examples/init-demo.sh`
runs `localvm init`, then adds these keys.

## Changing the configuration

`localvm config edit` opens a copy of the file in your editor and saves it only if it is valid. An
instance keeps what it was created with, saved in its state; the configuration applies to new
instances, with three exceptions:

| Key | Existing instances |
|---|---|
| `review`, `adapter` | Read at each command: a change applies now |
| `network` | An added destination is granted at the next `agent`, `handoff` or `create`; a removed one stays granted |
| `mode`, `ports`, `resources`, `agents`, `network_mode`, `network_udp` | Fixed at creation: a change applies to new instances only |
| `namespace`, `repo` | `config edit` refuses a change while instances exist |

To give an instance new settings, create a new one. A handoff stays within one mode: after a change
of `mode`, an instance of the old mode can hand over only to an existing instance of that mode.

## Adapting a project

The network list is where most of the adaptation work goes. Start with what your Dockerfile and
package manager download, run `create` and `build`, and read `sbx policy log` to see what was
blocked. The rules that the official kits add themselves (provider APIs, GitHub,
`deb.debian.org:80`) are already known.

In snapshot mode, mark project data `export-ignore` in `.gitattributes` to keep it out of the VM, and
keep build outputs in `.gitignore`: the patch holds every file the agent left in the workspace that
is not ignored.

For a complete walk-through with a Compose web application and its runtime data, see
[examples/compose-web-app.md](../examples/compose-web-app.md).
