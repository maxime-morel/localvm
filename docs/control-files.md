# Control files

`localvm review` lists the changed paths that can make a tool, a hook, a build or the agent itself
run code on your host once the change is applied. `localvm apply` refuses them until you pass
`--allow-control-files` or type `yes` on a terminal. The list is a warning, never a safety
guarantee: read every line of the diff. Back to [Review, apply and destroy](review-and-apply.md#control-files).

A changed path is a control file when any of these rules matches. Every comparison ignores case.
**Names** match any component of the path, at any depth (`sub/dir/Makefile`, `makefile/x`).
**Folders** match only the first component, at the repository root (`.github/…`, not `src/.github/…`)
or at a [submodule](modes.md#submodules)'s root (`vendor/lib/.github/…` when `vendor/lib` is one).

| Family | Folders at the root | Names at any depth |
|---|---|---|
| CI | `.github/` `.gitlab/` `.circleci/` | `.gitlab-ci.yml` |
| Git and hooks | `.githooks/` `.husky/` | `.gitattributes` `.gitignore` `.gitmodules` `.gitconfig` `.pre-commit-config.yaml` |
| Agent instructions and settings | `.agents/` | `agents.md` `claude.md` `claude.local.md` `gemini.md` |
| Containers and dev environments | `.devcontainer/` | any name starting with `dockerfile`, `compose.` or `docker-compose.` |
| JavaScript tools | | any file name ending in `.config.js`, `.config.mjs`, `.config.cjs`, `.config.ts`, `.config.mts` or `.config.cts`; `.eslintrc.js` `.eslintrc.cjs` |
| Environment and toolchains | | `.envrc` `mise.toml` `.mise.toml` `.tool-versions` |
| Package managers | | `package.json` `.npmrc` `.yarnrc` `.yarnrc.yml` `.pnpmfile.cjs` `pyproject.toml` `setup.py` `setup.cfg` `.pypirc` `cargo.toml` `gemfile` `composer.json` |
| Build and task runners | `.cargo/` `.mvn/` `.gradle/` | `makefile` `gnumakefile` `justfile` `taskfile.yml` `taskfile.yaml` `rakefile` `build.rs` `build.gradle` `build.gradle.kts` `settings.gradle` `settings.gradle.kts` `gradlew` `mvnw` `pom.xml` `build.sbt` `cmakelists.txt` `meson.build` |
| Test runners | | `tox.ini` `noxfile.py` `conftest.py` `pytest.ini` |

Paths that the snapshot import leaves out are flagged too, at any depth:

- the folders `.git` `.claude` `.codex` `.cursor` `.gemini` `.ssh` `.aws` `.docker` `.sbx` `.vscode`
  `.idea` `__pycache__` `.venv` `node_modules`;
- the files `.mcp.json` `sandbox.yaml` `sandbox.yml` `sbx.yaml` `sbx.yml`, and any name starting with
  `.env`;
- names ending in `.log`, `.jsonl` or `.pyc`.

Some changes are flagged whatever the path:

- a symbolic link, a submodule or an executable file that is added, removed or changed, including a
  symlink's new target, an executable script's new content and an executable bit (`apply` refuses a
  submodule entry anyway: its commits exist only in the VM);
- a `diff --git` header localvm cannot parse without ambiguity (Git quotes unusual names). The whole
  escaped header is then listed.

`review.control_paths` adds file names to the names column and folders to the folders column. A
folder entry such as `tools/ci/` also matches nested folders from the root (`tools/ci/deploy.yml`).
