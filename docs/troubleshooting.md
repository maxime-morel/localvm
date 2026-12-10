# Troubleshooting

Back to the [README](../README.md).

## Updating sbx

localvm needs sbx v0.56.0 or later: releases before v0.55.0 are affected by
[CVE-2026-136998](https://docs.docker.com/security/security-announcements/), which let a modified
kit send credentials managed by the sbx proxy to another destination, and v0.56.0 adds the
`secret.allowPlaintextHTTP` setting that localvm requires to be `none` (credentials injected over
HTTPS only). localvm was last tested with v0.56.0 and follows the releases of Docker's apt repository (stable channel, package `docker-sbx`).
It relies on JSON fields, flags and the rules the official kits add, which can change between
releases: a newer release may be refused by a check, such as an unexpected VM network grant, until
localvm supports it.

After an update, every sbx command fails until its daemon restarts, which stops the running VMs
(their disks are kept):

```bash
sbx daemon restart
```

A stopped VM that the new daemon has never started reports no MCP servers at all, so localvm refuses
it (`VM mounts or MCP differ from the authorized envelope`). Start it once with
`sbx run -d --name <VM>`: the daemon then reports it again.

## Codex clipboard

`localvm agent` opens Codex with `--no-alt-screen` and `-c 'tui.copy_on_select="never"'` by default.
The first preserves the terminal scrollback; the second disables Codex's automatic clipboard copy
on mouse release. Use the terminal's selection and copy/paste shortcuts (commonly Ctrl+Shift+C and
Ctrl+Shift+V). Hold Shift while selecting if the application captures the mouse. This avoids relying
on a graphical clipboard client inside the VM. A manual in-app clipboard action may still fail when
no clipboard backend is available; a `Broken pipe` message there does not imply that Git work was
lost. See also the [Codex terminal options](commands.md#codex-terminal-options).

## A VM that no longer passes the checks

Before using a VM, localvm checks it against what it created: resources, mounts, MCP, network rules.
A VM that fails these checks cannot be reviewed or destroyed normally, for example one created
before an sbx update and never started by the new daemon (`sbx inspect` then omits
`mcp_servers`). If its work does not matter, `localvm destroy <name> --force` deletes it without
starting it or reading its work. Otherwise, export the work by hand first, as for an
[interrupted creation](#recovering-an-interrupted-creation).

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
