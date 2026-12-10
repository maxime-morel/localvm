# Commands

Back to the [README](../README.md#commands). `localvm help COMMAND`, `COMMAND --help` and `-h` show
one command with its options and an example.

## Synopsis

```
Project commands:
  init [--namespace NS] [--mode snapshot|clone]  write a minimal configuration
  config [edit|--path]                           validate and show it; edit it; print its path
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
  review [NAME]         [--no-pager | --export] [--squash]
  apply [NAME]          [--allow-control-files] [--ref BRANCH] [--replace] [--squash]
  destroy [NAME]        [--confirm NAME] [--force]
  status [NAME]         [--json]
  shell [NAME]
  stop [NAME]
  prepare [NAME]        --agent claude|codex [--commit REF] [--port PORT] [--committed-only]
  create [NAME]
  engine|build|test|serve|health [NAME]
  agent-smoke [NAME]
  copy SOURCE DEST
```

`--config FILE`, before the command, selects a [configuration](configuration.md) explicitly.

Aliases use the exact same arguments, checks, lock and help as their full commands:

| Alias | Command |
|---|---|
| `ls` | `list` |
| `cp` | `copy` |
| `ssh` | `shell` (opens the shell through sbx; it uses no SSH server or network port) |
| `start` | `agent` (compatibility alias) |

For example, `localvm ls`, `localvm cp ./data/runs/run-a vm:data/runs/` and `localvm ssh t2` work
inside the project. `localvm help cp` and `localvm cp --help` show the same help as `copy`;
completion supports aliases too, but offers one only when what you typed does not also start its
command: `ss` offers `ssh`, `s` does not.

Bash completion (installed by `install.sh`, or `localvm completion bash`) covers commands, options,
the names of the project's active instances (also after `--from`) and the values of `--note`.

## Instance names

Without NAME, a command acts on the project's only active instance (not destroyed). With several,
name one: short (`t1`) or full (`localvm-demo-t1`). Names are never reused, so the next
`localvm agent claude` after a destroy prepares `t2`. Every lifecycle command ends with `next:` and
what to run, one command per line, ready to copy; `or:` gives an alternative, and `#` an
explanation. `localvm list` shows this project's active instances with their phase, agent, mode,
port and VM state.

## The instance lock

`agent`, `handoff`, `review`, `apply`, `destroy`, `stop`, `prepare` and `create` write the instance's
state or change its VM's lifecycle, so they take the instance lock: one of them at a time per
instance, and `agent` holds it for the whole session. Another one is refused with the command that
holds the lock, as in `t1 is in use by localvm agent (the agent session); quit it first`, or
`t1 is in use by localvm review; wait for it to finish, then retry`.

The other commands (`status`, `shell`, `copy`, `engine`, `build`, `test`, `serve`, `health`,
`agent-smoke`) take no lock: they also run during an agent session. `stop` and `destroy` still
refuse while sbx reports a session in the VM: the agent, a `shell`, or a command such as `serve`
that has not returned.

## Questions

The questions (`destroy`, `apply` with control files, the end of `review`) appear only when both
stdin and stdout are a terminal, and they want a typed answer, never a default yes. Without a
terminal, the same refusals and flags apply as in scripts.

## agent

`agent` opens the agent in an instance; it does not launch your application.

| Invocation | Behavior |
|---|---|
| `localvm agent codex` | Create the next instance with Codex if none is active, or open the only active Codex instance. |
| `localvm agent t2 codex` | Create or open `t2` with Codex. Refuse if it already belongs to Claude. |
| `localvm agent t2` | Open `t2` with its saved agent. |
| `localvm agent` | Open the only active instance with its saved agent. |
| `localvm agent t2 --resume` | Open `t2` and continue its last conversation. |

`claude` works in the same positions. There is no implicit choice between Codex and Claude for a new
instance: choose once, and later `agent` commands use the saved agent. `agent` prints the selected
agent and instance before opening the session.

- **A new instance.** When the instance has no state yet, `agent` prepares it (the agent name is
  then required) and creates its VM, under one lock. Without NAME and with no active instance, it
  picks the next `t<N>`. `--commit`, `--port` and `--committed-only` work as for
  [`prepare`](#prepare-and-create).
- **An existing instance.** An agent name is accepted when it matches the saved agent; a different
  agent requires a new instance ([or a handoff](handoff.md)). `--commit`, `--port` and
  `--committed-only` are refused.
- **Agent names.** The bare words `codex` and `claude` select a provider; to address an instance with
  one of those short names, use its full name, such as `demo-codex`. The `--agent codex` spelling is
  accepted too, for compatibility; combining it with a positional provider is refused.
- **Options.** `--resume` continues the instance's last conversation (Claude `--continue`, Codex
  `resume --last`). `--model` and `--effort` choose the model and reasoning effort for this session
  only; each takes one word, passed as is, and the agent itself refuses an unknown value.
  `--prompt TEXT` sends a first message.
- **Without a terminal**, `agent` refuses before preparing anything; scripts use `prepare`, `create`
  and `agent-smoke`.
- **Sign-in.** Codex needs `sbx secret set openai --oauth` first. Claude signs in with `/login` in
  its first session; sbx keeps the sign-in for every VM (`sbx secret ls` shows `anthropic`), and
  `agent-smoke` needs it.

### Codex terminal options

Codex runs in its text-terminal mode by default (`--no-alt-screen`), which preserves the terminal
scrollback, with automatic copy on selection turned off (see
[Codex clipboard](troubleshooting.md#codex-clipboard)). `--text-terminal` spells out the default;
`--fullscreen` restores the alternate-screen UI. Both flags are Codex-only and cannot be combined.
Existing sessions keep their launch settings until you exit and reopen them. The flags do not enable
host clipboard access or change the sbx host-integration policy. The options are documented in the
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

After a [handoff](handoff.md), one more line names the instance the work came from
(`git log handoff/<source>` shows it) and, when work came back, the ref that holds the previous state.
In clone mode, it also says when carried uncommitted files need a commit to be reviewed.

These instructions and helpers do not modify project `AGENTS.md`, tracked files or the review diff.
They apply on the next session launch, including to an existing VM. The helper is removed when the
session exits; background application containers keep running. Projects without an adapter receive
the VM/Git context and retain their own development commands.

## build, test, serve, health

They run the commands of your project's [adapter](configuration.md#keys) **inside the VM**, after
the guest checks that its Docker Engine is not the host's (`engine` runs that check alone). A
command that is not configured is refused, and `engine` is refused without an adapter. `build` and
`test` stop after 30 minutes.

`serve` runs the `serve` command, then `health` when it is configured, and prints the address:
`ports.url` with `{host}` filled in, or `127.0.0.1:<port>`.

| Result | Output |
|---|---|
| `health` passes | `ready: <address>` |
| `health` fails | `serve ran, but health failed`, non-zero exit |
| no `health` | `started; not checked (no adapter.health): <address>` |

The `serve` command must return: start the application in the background (`docker compose up -d`,
`nohup ... &`). It is stopped after `adapter.serve_timeout` seconds (default 600). `health` alone
prints the address after it passes. `serve` also runs while the agent session is open, from another
terminal; when `ports.url` is set, `agent` shows the address when it opens.

## prepare and create

`prepare` and `create` do the first two steps of `agent` alone, for scripts and for a VM without an
agent session.

- `--commit` defaults to `HEAD`. A dirty working tree is refused; `--committed-only` exports the
  commit without your local changes.
- In clone mode the commit must be the checked-out `HEAD` on a branch, because sbx clones that
  branch.
- Without `--port`, localvm uses the first port of the project's range that is free on the loopback
  and not reserved by another live instance, of any project.

## Other commands

- `config` validates the configuration and shows it. `config edit` opens a copy in your editor
  (`LOCALVM_EDITOR`, `VISUAL` or `EDITOR`), and replaces the file only if the copy is valid; an
  invalid copy is kept, and its path printed, for the next `config edit`. It refuses a change of
  `namespace` or `repo` while instances exist. It needs a terminal, and starts no VM.
  `config --path` prints only the file's path, for scripts. What a change does to existing
  instances: [Changing the configuration](configuration.md#changing-the-configuration).
- `handoff`: continues an instance's work in another instance, usually with the other agent. See
  [Hand over to another agent](handoff.md).
- `review`, `apply`, `destroy`: see [Review, apply and destroy](review-and-apply.md).
- `copy SOURCE DEST`: transfers data between the host and one VM. See
  [Copy runtime data](copy.md).
- `doctor` checks Linux, KVM, free disk, the environment, the sbx version and sign-in, the sbx host
  settings, the global deny-all policy, the provider sign-ins and the configuration. It is
  read-only, prints no sbx output, secret or URL, uploads nothing, and exits non-zero when a check
  fails.
- `init-policy`, once, on an sbx install with no sandbox at all: sets the global deny-all network
  policy and the sbx host settings that localvm checks (host integrations, telemetry and mounts
  over sbx's own state off), and restarts the daemon. It refuses while any sandbox exists.
- `status` says where an instance stands, for people; `status --json` gives the same facts to
  scripts.
- `shell` opens `bash` in the VM, in the agent's working directory, as the agent's user: to inspect
  the work, or to discard uncommitted changes that block `destroy` in clone mode. It needs a
  terminal, like `agent`, and can stay open beside the agent session. A failed last command in that
  shell is not an error of `shell`.
- `stop` stops the VM; its work stays in it.
- `agent-smoke` asks the agent for a fixed marker, without a terminal.
