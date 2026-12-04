# Copy runtime data

Back to the [README](../README.md#commands).

Snapshot imports only committed code. Ignored results, databases and other runtime files are
absent until explicitly copied. `copy SOURCE DEST` transfers one regular file or directory
recursively between the host and one VM, under the instance lock; it does not mount anything. Create
the VM first, then exit any agent or shell session before copying:

```bash
localvm prepare --agent codex
localvm create
localvm copy ./data/runs/run-a vm:data/runs/
localvm serve
localvm agent
```

## Paths

Exactly one endpoint must be a VM path:

| Endpoint | Meaning |
|---|---|
| `./data/runs/run-a` | Host path relative to the terminal's current directory; absolute paths also work. |
| `vm:data/runs/` | The project's only active instance; path relative to its workspace root, even from a host subdirectory. |
| `t1:data/runs/` | Explicit short instance name; a full name such as `localvm-demo-t1:` also works. |
| `vm:/home/agent/workspace/data/runs/` | Absolute guest path, still required to be inside its project workspace. |

- An existing destination directory receives the source basename.
- A trailing slash requests a destination directory and creates missing parents.
- A missing destination without a trailing slash names the copied file or directory itself.
- Existing files or trees are never overwritten or merged, including when empty. Use a new
  destination name for another copy.
- VM-to-VM and host-to-host copies are refused.
- For a literal colon in a host filename, prefix the path with `./`.

## Export before destroying

`destroy` deletes ignored data with the VM. Export results first:

```bash
localvm copy vm:data/runs/run-a ../localvm-exports/
# An explicit instance works in either direction:
localvm copy t1:data/runs/run-a ../localvm-exports-second/
```

Exports into any Git repository require an ignored destination and refuse tracked paths or Git
metadata. For code, use `review` and `apply`. An imported data tree should also be ignored in the
guest repository, so it stays out of the code diff. The copied data is readable by the agent; the
originals are unchanged, and guest copies disappear with `destroy`. Review does not back up ignored
runtime data.

## Limits and checks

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
[examples/compose-web-app.md](../examples/compose-web-app.md).
