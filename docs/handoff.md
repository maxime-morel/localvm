# Hand over to another agent

Back to the [README](../README.md#commands).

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

## What is carried

In snapshot mode, the new instance gets:

- the source's import (the same archive, checked by its digest);
- the commits of the source's current branch, as a Git bundle;
- its uncommitted and untracked files, as a patch.

They go from VM to VM through private files on the host; your repository is not touched. Clone mode
carries the branch through Git instead (see [Clone mode](#clone-mode)).

In the target, the tag `handoff/<source>` marks the hand-over point, so its agent finds the earlier
work in `git log`.

Not carried: other branches, the stash, ignored files (dependencies, builds, data) and data copied in
with `copy`; `handoff` lists what it leaves behind. The source is only read: its agent session may
stay open, and the source keeps running until you stop it. Work that its agent is still writing is
carried as it is at that moment.

## The note

The new agent starts without the source's conversation, so `handoff` asks how to start:

- `none` (default): no note; you give your own instructions in the new session.
- `generate`: the source's agent summarizes its own session (goal, state, changes, next steps, last
  tests, pitfalls). It needs quota left, so hand over before the quota runs out. On any failure
  (quota, sign-in, timeout), `handoff` continues without a note, and the agent's output is not shown.
  The agent writes it in a copy of its last conversation (for Codex, the most recently written one),
  so its own conversation, even open, never sees the request.

The note is saved in the target's state folder, never in the workspace, so it never appears in a
review. You can read it, edit it (with `LOCALVM_EDITOR`, `VISUAL` or `EDITOR`; vi-family editors run
without modelines), and send it as the first message, with a model and an effort for that session. A
note over 16 KiB is not sent: paste it yourself. `--note`, `--send`, `--model` and `--effort` answer
these questions in advance. `~/.config/localvm/handoff-prompt.md`, when it exists, replaces the
default request.

## Back to an existing instance

`localvm handoff t1 --from t2` needs both instances to come from the same import (snapshot mode; in
clone mode, the same project), and t1's session to be closed.

t1's current work, uncommitted changes included, is first saved in its VM as
`refs/localvm/before-handoff-<n>`. If t1 changed after it handed its work over, `handoff` lists the
changed files (clone mode: its new commits, by subject, and whether it has uncommitted changes);
nothing is merged. Then t1's agent resumes its last conversation, and its context says where the
previous state is.

## Review, apply and destroy

The target starts from the same import as the source (clone mode: from the source's commits), so its
review covers the work of every agent since your original commit, with every control-file warning,
and names the instance the work came from.

Each commit keeps the instance that made it, through returns and further handoffs: `handoff` records
which instance made each commit it carries, and `apply` authors each commit with that instance's
agent and names it in `Instance:`. The last commit, the uncommitted work, is the target's, with a
`Co-authored-by` trailer for the agents whose uncommitted files were carried into it. With
`--squash`, the single commit lists the earlier instances (`Handed over from: …`) and adds a
`Co-authored-by` trailer for each other agent.

The source may then be destroyed without its own review, as long as its work is still exactly what
was carried ([details](review-and-apply.md#destroy)). `status` and `list` show the link on both
sides.

A handoff carries the source's work whether or not it was applied. When it was, `handoff` says so:
that work shows again in the target's review, and in the branch that `apply` creates for the target.

## Clone mode

localvm fetches the source's branch through its `sandbox-<name>` remote, as `review` does, then the
target fetches that branch from the read-only source mount (`refs/sandboxes/<source>/<branch>`) and
checks that it is exactly the commit localvm read. No bundle and no host file carry the commits. The
source must be on a branch: a detached `HEAD` is refused, since only branches reach the host.

- A new target is a clone of your checked-out branch, as `agent` makes one, with the same checks: a
  dirty working tree needs `--committed-only`. Inside the VM only, its branch then points at the
  source's commits, so it does not have the commits you made after the source was created. Its
  review starts where the agents' commits leave your history, so it shows their work and nothing of
  yours.
- The uncommitted and untracked files travel as a patch and stay uncommitted in the target. Clone
  mode reviews commits only, so they are not reviewed until an agent commits them: `handoff` says
  so, and so does the target's agent context.
