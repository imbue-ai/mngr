With mngr installed from a source checkout, `mngr schedule add --provider modal` deploys any project, not only the mngr monorepo. Every other git project used to fail: packaging ran `<project>/scripts/make_tar_of_repo.sh`, which only the monorepo has, and the default incremental mode also needed a pushed branch and a committed `.mngr/image_commit_hash`. The image for an mngr installed from PyPI (`--mngr-install-mode package`) is unchanged and still copies a file that only the monorepo has.

- A git project is packaged at `HEAD` with its git history on every deploy, and a folder outside git is packaged whole (a scheduled `create` there still needs `--from`, since `mngr create` otherwise requires a git repository). A repository that git cannot read fails the deploy instead of being packaged whole. Incremental mode and `--full-copy` are gone, and a committed `.mngr/image_commit_hash` is ignored.

- The project needs no origin. A GitHub origin is packaged as its credential-free `https://github.com/<owner>/<repo>` URL; any other origin is left out, so a credential in it no longer reaches the Modal image.

- `--auto-merge` is off by default: a schedule that relied on the old default stops auto-merging when it is next deployed, unless you pass `--auto-merge`. With it, `schedule add` checks for a GitHub origin and a staged `GH_TOKEN` before packaging. `--auto-merge-branch` alone used to turn auto-merge on from that branch; it is now a usage error without `--auto-merge`. `--auto-merge` with the local provider, which ignored it, is a usage error too.

- Modal CLI calls run as `python -P -m modal` with mngr's own interpreter instead of `uv run modal`, so they work from a `uv tool` install and no longer create `.venv` and `uv.lock` in the project.

- `mngr schedule remove --provider modal` stops the deployed cron app. It used to stop the first app with the schedule's name, which can be the already-stopped app a verification run leaves behind, so the cron app kept running.

- A Modal schedule's creation record stores mngr's own commit as `mngr_git_hash` (`unknown` for a PyPI install), not the project's `HEAD`.
