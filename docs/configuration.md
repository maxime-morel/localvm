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

Every key is required except `review` and `adapter`.
Unknown keys are refused.

| Key | Meaning |
|---|---|
| `version` | `1` |
| `mode` | `"snapshot"` or `"clone"` (see [modes](modes.md)). |
| `repo` | Repository root, absolute (or `~/…`) |
| `namespace` | Prefix of every instance name; also the file name and the state folder |
| `ports` | `guest`: the port your service listens on in the VM. `min`/`max`: allowed host ports. `init` picks the first block of 100 from 18400 that no other project's range touches. `url`: optional, the address `serve`, `health`, `status` and `agent` print, such as `"http://{host}/docs"` or `"postgresql://{host}/app"`; it starts with `scheme://{host}`, and `{host}` becomes `127.0.0.1:<port>`. Without it the address is `127.0.0.1:<port>`. |
| `resources` | CPUs and memory of the VM (`1g`..`32g`) |
| `agents` | Kit per agent: the official sbx image (`docker.io/sbx/claude`, `docker.io/sbx/codex`), `:latest` or pinned `@sha256:` |
| `network` | `mode`: `"restricted"` or `"open"` (see [Network profiles](network.md)). `allow`, restricted only: the exact `host:port` destinations your build and tests need (registries, package mirrors), no wildcard, CIDR or URL. `udp`, open only: optional boolean, default `false`. |
| `review` | Optional. `"squash": true` makes `review` and `apply` write one commit per review by default (see [Review and apply](review-and-apply.md)). `"output": "file"` makes `review` write the review to a file, as `--export` does; the default is `"pager"`. `"control_paths": [...]`: up to 64 extra control paths, no wildcard (`*?[]{}!\`), no duplicates (compared case-insensitively). A name without `/` is a file name matched at any depth (`deploy.sh`). A path ending in `/` is a folder matched from the repository root (`scripts/`, `tools/ci/`). They only extend the [built-in list](control-files.md); nothing can be removed from it. |
| `adapter` | Optional. `kind: "commands"` and at least one of four argv arrays: `build`, `test`, `serve`, `health`; a command that is absent is refused when you run it. No shell is involved. They run in the VM's working directory: `/home/agent/workspace` (snapshot) or the repository path (clone). `serve_timeout`: seconds `serve` may run, 60..7200, default 600 (`build` and `test`: 1800). Without an adapter, `create` skips the guest engine check and `engine`, `build`, `test`, `serve` and `health` are refused. |

`examples/demo-config.json` holds the demo's adapter and network: a Compose service `app` on port
9010, Python tests, and the Docker Hub destinations its image pull needs. `examples/init-demo.sh`
runs `localvm init`, then adds these keys.

## Serving the application

`localvm serve` waits for the `serve` command to return, so the command starts the application in
the background, and `health` checks it:

```json
"ports": {"guest": 9010, "min": 18400, "max": 18499, "url": "http://{host}/"},
"adapter": {
  "kind": "commands",
  "serve": ["docker", "compose", "up", "-d", "--build", "--wait"],
  "health": ["python3", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:9010/health', timeout=10)"]
}
```

Without Compose, detach the process yourself: `["sh", "-c", "nohup ./run-server >server.log 2>&1 &"]`.
A slow first build can need a longer `serve_timeout`. Some projects have no service to check: without
`health`, `serve` prints the address as not checked.

## Changing the configuration

`localvm config edit` opens a copy of the file in your editor and saves it only if it is valid. An
instance keeps what it was created with, saved in its state; the configuration applies to new
instances, with three exceptions:

| Key | Existing instances |
|---|---|
| `review`, `adapter`, `ports.url` | Read at each command: a change applies now |
| `network.allow` | An added destination is granted at the next `agent`, `handoff` or `create`; a removed one stays granted |
| `mode`, `ports.guest`, `ports.min`/`max`, `resources`, `agents`, `network.mode`, `network.udp` | Fixed at creation: a change applies to new instances only |
| `namespace`, `repo` | `config edit` refuses a change while instances exist |

To give an instance new settings, create a new one. A handoff stays within one mode: after a change
of `mode`, an instance of the old mode can hand over only to an existing instance of that mode.

## Adapting a project

The `network.allow` list is where most of the adaptation work goes. Start with what your Dockerfile
and package manager download, run `create` and `build`, and read `sbx policy log` to see what was
blocked. The rules that the official kits add themselves (provider APIs, GitHub,
`deb.debian.org:80`) are already known.

In snapshot mode, mark project data `export-ignore` in `.gitattributes` to keep it out of the VM, and
keep build outputs in `.gitignore`: the patch holds every file the agent left in the workspace that
is not ignored.

For a complete walk-through with a Compose web application and its runtime data, see
[examples/compose-web-app.md](../examples/compose-web-app.md).
