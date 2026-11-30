# compose-web-app: runtime data, preview and network

A walk-through for a common kind of project: a web application built and run with Docker Compose,
whose runtime data lives in folders that Git ignores. Every name below is a placeholder:

| Placeholder | Meaning |
|---|---|
| `~/projects/compose-web-app` | the repository |
| `demo` | its localvm namespace, so instances are `demo-t1`, `demo-t2`… |
| `data/runs/run-a`, `data/runs/run-b` | runtime data folders, listed in `.gitignore` |
| `9010` | the port the service listens on inside the VM |
| `18400` | the first host port of the project's range |

## Configure the project

```bash
cd ~/projects/compose-web-app
localvm init --namespace demo
localvm config            # shows the configuration file: ~/.config/localvm/projects/demo.json
```

Edit that file. A Compose application typically needs its guest port, the registries its images
and packages come from, and an adapter:

```json
"ports": {"guest": 9010, "min": 18400, "max": 18499},
"network": [
  "registry-1.docker.io:443",
  "auth.docker.io:443",
  "production.cloudflare.docker.com:443",
  "pypi.org:443",
  "files.pythonhosted.org:443"
],
"adapter": {
  "kind": "commands",
  "build": ["docker", "compose", "build"],
  "test": ["docker", "compose", "run", "--rm", "--build", "-T", "app", "python", "-m", "unittest"],
  "serve": ["docker", "compose", "up", "-d", "--build", "--wait"],
  "health": ["python3", "-c", "import urllib.request as u; print(u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:9010/health', timeout=10).read().decode())"]
}
```

The health command runs in the VM itself, not in a container; it bypasses the VM's proxy to reach
the published port.

`examples/demo-config.json` holds the complete Docker Hub list. Start with what your Dockerfile
and package manager download, then read `sbx policy log` after a failed `build` to see what was
blocked.

The adapter runs inside the VM, without a shell and without your host `.env`: Compose reads no
`.env` file there. A variable your Compose file needs must have a default in that file, or be
passed in the argv (`["env", "NAME=value", "docker", "compose", …]`). The service must listen on
`0.0.0.0` inside its container, and Compose must publish it on the guest port (`"9010:9010"`), so
that localvm can expose it on the host loopback.

## Create an instance with runtime data

Snapshot mode imports one commit, so ignored folders such as `data/runs/` are absent from the VM.
Create the VM without opening the agent, copy the data in, then start the application:

```bash
localvm prepare --agent codex          # t1, the first free port of the range
localvm create
localvm copy ./data/runs/run-a vm:data/runs/
localvm copy ./data/runs/run-b vm:data/runs/
localvm serve                          # prints http://127.0.0.1:18400/
localvm agent                          # opens Codex in t1
```

`vm:` selects the project's only active instance; with several, name one (`t1:data/runs/`).
`copy` needs the agent and any `localvm shell` to be closed. It never merges into an existing
folder: copy each folder once, under a new name if needed. The data stays out of the code review
as long as the imported `.gitignore` ignores it.

If the Compose file bind-mounts `./data` into the container, the running application sees copied
data at once: refresh the page. Data stored elsewhere (a database volume, for example) needs the
application's own import or backup tools.

## Edit, preview and rebuild

A source edit or a commit in the VM does not change the running application: it still serves the
image built by the last `serve`. Inside a new session, the agent has session-local `build`, `test`,
`serve` and `health` commands that call the same adapter, and it is told to rebuild and check the
result after a change, unless a job is running. From the host, exit the agent first, then:

```bash
localvm serve t1
localvm health t1
```

Refresh the browser. Rebuilding keeps the Compose volumes. Do not restart the service while a
long job still needs it.

## Bring the code back

Exit the agent, then review the VM's current changes:

```bash
localvm review t1          # answer y to apply, or run localvm apply t1 later
```

In snapshot mode, committed and uncommitted changes are both part of the review. `apply` creates a
new commit on `localvm/demo-t1` from the reviewed patch; your `main`, index and working tree do not
move. Run your own checks on that branch before merging:

```bash
git diff main...localvm/demo-t1
git switch localvm/demo-t1
docker compose run --rm --build app python -m unittest    # or your project's full suite
git switch main
git merge --ff-only localvm/demo-t1                       # a plain git merge if main moved
```

## Export results, then destroy

`destroy` deletes the VM with all its runtime data. Export what you want to keep first, to a new
folder outside any Git repository, or to an ignored folder inside one:

```bash
localvm copy t1:data/runs/run-c ../demo-exports/
localvm destroy t1
```

## An instance with open outbound TCP

Some applications discover their destinations while running (a crawler, a link checker, a tool that
calls URLs its users type). The [network profiles](../README.md#network-profiles) describe the open
profile and its trade-off: every destination, for the application and for the agent.

The profile is part of the configuration's binding, so changing it makes existing instances refuse
to run. When `localvm list` shows no instance, or only removed ones, edit the configuration itself:

```json
"network_mode": "open",
"network_udp": false
```

then prepare a new instance as above.

To keep an existing instance alongside an open one, write a second configuration with another
namespace, **outside** `~/.config/localvm/projects/`, so that plain `localvm` commands still select
the first one:

```bash
mkdir -p ~/.config/localvm/profiles
python3 - <<'PY'
import json
from pathlib import Path
base = Path.home() / '.config/localvm'
config = json.loads((base / 'projects/demo.json').read_text())
config.update(namespace='demo-open', network_mode='open', network_udp=False)
with (base / 'profiles/demo-open.json').open('x') as output:
    json.dump(config, output, indent=2)
    output.write('\n')
PY

cd ~/projects/compose-web-app
open=~/.config/localvm/profiles/demo-open.json
localvm --config "$open" prepare --agent codex
localvm --config "$open" create
localvm --config "$open" copy ./data/runs/run-a vm:data/runs/
localvm --config "$open" serve
localvm --config "$open" agent
```

Use `--config` for every operation on that instance, `review`, `copy` and `destroy` included.
`serve` prints its URL: ports held by other live instances are skipped, so with `demo-t1` on 18400
the new instance normally gets 18401.
