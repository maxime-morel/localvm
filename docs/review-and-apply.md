# Review, apply and destroy

Back to the [README](../README.md#commands).

## Review

`review [NAME]` takes a fresh snapshot of the VM's work and shows **each commit that `apply` will
write**, in this order:

1. a header: the imported commit, each submodule and the saved patch (snapshot), or the base (clone),
   and the instances that handed work over;
2. a table of the commits: number, VM commit, agent, lines added and removed, files, subject;
3. the files changed in total;
4. the control files found in any commit, or one line when there are none;
5. each commit with its message exactly as it will be committed, its files (when there are several
   commits) and its diff.

```text
localvm review my-app-t1 (snapshot)
  imported  7f7cd276d3fa
  patch     ~/.local/state/localvm/my-app/my-app-t1/changes-cf6331051c4b07a8.patch

1 commit, applied one by one
  1/1  0022ed82690  codex  +25 -2  3 files  Move report run actions below the lifecycle banner

Files changed
   +6  -1  docs/state.md
   +1  -1  app/ui.py
  +18  -0  tests/test_ui.py

Control files: none detected (not a safety guarantee).
Untrusted changes from the VM: read every line before localvm apply.

=== commit 1/1  0022ed82690  my-app-t1 (codex)
    Move report run actions below the lifecycle banner
...
```

A commit can add a file that a later commit removes: the total diff hides it, the history would keep
it, so each commit is shown and checked. In `less`, `/===` jumps from commit to commit. Clone mode
has one such section per VM branch, under `Branch <name>: ...`.

A path is shown as is, or quoted with JSON escapes when it holds anything else than printable ASCII.
On a terminal, titles are bold, `=== commit` lines colored and control files red; text from the VM
only gets diff colors, so it can never pass for one of these lines.

### On screen or in a file

The review is shown in `less -R -X -F`: the text stays on screen, and a short review is printed
directly. `--no-pager`, or the absence of a terminal, prints plain text. Every terminal control
coming from the VM is escaped before display, and `less` runs with `LESSSECURE=1`.

`--export` writes the same plain text to `review-<digest>.txt` in the instance's state folder (mode
0600), prints its path and asks nothing: read it in your editor, then run `localvm apply`.
`"review": {"output": "file"}` in the project configuration makes it the default; `--no-pager` then
prints instead. `--no-pager` and `--export` together are refused. The file is only for reading:
`apply` uses the review saved by `review`, never this file.

What `apply` will use is saved with its digest. On a terminal, `review` without `--export` then asks
`apply now? [y/N]` and runs the same `apply`, control-file question included, under the same lock.

### What is reviewed

- **snapshot**: the commits of the VM's `HEAD` since the import, then its uncommitted changes as a
  last commit, `localvm: uncommitted work from <name>`. Without any VM commit, this is one commit,
  `localvm: reviewed work from <name>`. The total patch against the imported commit is also saved as
  `changes-<digest>.patch` in the state.
- **clone**: `git fetch sandbox-<name>`, then every VM branch with new commits, that is, commits that
  are neither the base nor on a branch the VM was cloned with. Each branch is reviewed from the last
  commit it shares with those. localvm first checks that the remote is exactly the one sbx writes
  (URL, refspecs, and an upload-pack that runs `sbx upload-pack` through the sandboxd socket); its
  command runs on the host. When the VM has uncommitted changes, the review header says that they
  are not part of it: ask the agent to commit them, then review again.

When a snapshot has no code changes, review records the empty patch but prints only:

```text
localvm review localvm-demo-t2 (snapshot)
no code changes.

next: localvm destroy t2
```

A clone with no new commits gets an equally short result; pending uncommitted changes still produce
their warning and a next step to commit or discard them. New commits are kept visible even if their
file diff is empty.

### One commit or several

`review --squash` shows only the total diff, and `apply` then makes one commit for the whole review.
`"review": {"squash": true}` in the project configuration makes it the default. A review falls back
to one commit, and says why, when the VM history does not start from the import (snapshot), has more
than 100 commits, or more than 32 MiB of changes in its commits.

### What your history keeps of the VM's

- Merges are followed on their first parent: a merge becomes one commit whose diff is against its
  first parent, so the merged branch's own commits are shown inside it and do not enter your history.
- Messages are cleaned: control and Unicode format characters removed, the subject cut at 200
  characters and the message at 8 KiB. Lines such as `Signed-off-by:` or `Co-authored-by:` are
  removed: the agent cannot certify or credit anyone in your history. localvm adds
  `Instance: <name>` and `Reviewed: sha256:<digest>`.
- The VM's author names are ignored: each commit is authored `<agent> via localvm
  <agent@localvm.invalid>` by the agent of the instance that made it (see
  [Hand over](handoff.md)), and you are the committer.

## Apply

`apply [NAME]` takes **exactly what was last reviewed** and creates the branch `localvm/<name>`. It
never touches your working tree, index or `HEAD`, so it works on a dirty tree and on any branch. Then
merge it: `git merge localvm/<name>`.

It refuses in two cases unless you confirm:

- **The branch already exists.** With `--replace`, or `yes` typed on a terminal, the branch moves to
  this review and apply prints its old commit. Keep that commit with `git branch` first if you want
  it: `destroy` deletes the branch and its reflog. A branch checked out in a worktree is never moved.
- **The reviewed content touches [control files](#control-files).** Pass `--allow-control-files`, or
  type `yes` on a terminal. That list is a warning, never a safety guarantee: read every line.

`apply` replays each reviewed patch in turn with `git apply --cached` on a private index in the state
folder, then writes the commits with `git commit-tree`.

- The committer is your Git identity (refused, with the command to set it, when `user.name` or
  `user.email` is unset). The commits are not signed; no signing program runs.
- The repository's `apply.whitespace` setting is not used: the lines are applied as reviewed.
- Before any question, the commits must add up to the reviewed total.
- `--squash` writes one commit for the whole review, even after a review per commit; the control-file
  check then covers the total only, since no intermediate commit enters your history.

Per mode:

- **snapshot**: on top of the imported commit. If your branch moved since then, `git merge` merges as
  usual. No VM Git object enters your repository. A patch that writes a path the imported commit has
  but the VM never saw (a tracked `.env.example` left out of the import, an `export-ignore` file) is
  refused with the patch path: copy that change by hand, or `apply --squash` when only an
  intermediate commit touches it.
- **snapshot with [submodules](modes.md#submodules)**: each reviewed patch is split by path. The
  part inside a submodule is replayed in the submodule's repository, on its recorded commit, as a
  commit with the same message and author, and gives the branch `localvm/<name>` there; a commit that
  does not touch the submodule gives none. Each commit of your project then points to the submodule's
  commit of the same step. `--replace` and the typed `yes` cover both branches. After `git merge`,
  run `git submodule update`: the new commits are already in the submodule's local repository. To
  publish them, merge the submodule's `localvm/<name>` into one of its branches
  ([Submodules](modes.md#submodules)).
- **clone**: on top of the commit where the VM branch left your history, and each new commit must
  have exactly the files of the VM commit it replays. The commits on `localvm/<name>` are new ones,
  not the VM's: `refs/sandboxes/<name>/*` keep the VM's. When several branches carry new commits,
  pick one with `--ref BRANCH`.

## Control files

A changed path is a control file when it can run code on your host once applied: CI and Git hooks,
agent instructions and settings, Dockerfiles and Compose files, build, package and test-runner
configuration, the paths the snapshot import leaves out, and any symlink, submodule or executable
file that is added, removed or changed. The full list is in [control-files.md](control-files.md);
`review.control_paths` extends it per project, and `localvm config` shows the project's extra paths.
The list is the same for `review` and `apply`.

## Destroy

`destroy [NAME]` checks the VM's current work under its lock, then asks you to type the short name.
Without a terminal, pass `--confirm NAME`; it supplies the name, it does not bypass the checks.
Each refusal says what would be lost and names `--force`.

What it requires:

- **No code changes**: it says `no code changes; review not required` and continues.
- **Changed files or new commits**: a matching review, applied with `localvm apply`. In snapshot
  mode, a patch identical to the last review. In clone mode, sbx drops the clone on `rm`, so localvm
  fetches again and requires any new commits to match the review, a VM `HEAD` that is a fetched
  branch tip, and no uncommitted changes (discard them with `localvm shell` if you do not want them).
- **Handed-over work**: an instance whose work was [handed over](handoff.md) needs no review of its
  own while its current work is exactly what was carried and the target VM was created (phase
  `ready` in `localvm list`). In clone mode, that means its `HEAD` is still the carried commit, no
  other branch has new commits, and its uncommitted changes are none or exactly the carried ones.

Failure to inspect the work still refuses deletion. A stopped VM may start briefly for this check;
`stop` alone does not make its work inspectable on the host.

`destroy` deletes everything else in the VM, including ignored data, containers and images: export
runtime results with [`copy`](copy.md) first. sbx's own warning about clone commits on `rm` is not
shown: localvm has checked them just before, and prints one line once the VM is removed.

An instance with no VM (prepared but never created, or removed from sbx by hand) is only marked
removed, after the same confirmation. One left in `creating` keeps its
[manual recovery](troubleshooting.md#recovering-an-interrupted-creation).

Of a destroyed instance, only `state.json` stays, reduced to its name, phase, agent and handoff
records: enough to never reuse the name and to keep the exemption of a source whose work it
received. `list` no longer shows it, and every command, `status` included, refuses it.

### Forcing

`destroy --force` deletes the VM without starting it and without checking its work: the work not
reviewed or not applied is lost (clone mode: the commits not fetched and the uncommitted files). It
still takes the lock, asks for the name, deletes only the VM this instance created, and refuses while
a session is open in it. Use it to give up on the work, or for a VM that no longer starts or passes
the checks.

### Tidying the repository

After the VM is removed, `destroy` tidies the repository and says what it did:

- It deletes `localvm/<name>` once another local branch contains it (merge first, then destroy),
  unless a worktree has it checked out. The same rule applies to `localvm/<name>` in each submodule,
  with the submodule's own branches.
- It deletes each `refs/sandboxes/<name>/*` ref whose commit a local branch contains, or whose
  commits were applied as new commits on a `localvm/<name>` that was then merged.
- Once `localvm/<name>` is merged, the `refs/sandboxes/<source>/*` of each instance that handed work
  over to it get the same test. A source destroyed after its target keeps its refs.
- A detached `HEAD` does not count: it keeps nothing alive.
- Every other ref is kept and named, with the commands to keep it as a branch or to delete it. A ref
  that moved meanwhile is never deleted.
