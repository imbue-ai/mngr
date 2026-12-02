Added: the board's `PRS` column also lists the pull requests opened from other repositories an agent checked out inside its work dir. They follow the agent's own, written as `<repo name>#<number>` (e.g. `+PR, default-workspace-template#1264`), each with its own link and state color.

- New `nested_repo_globs` names where those repositories live, as globs relative to an agent's work dir. Its default, `[".external_worktrees/*"]`, ships in the default settings file; your list replaces it and `[]` turns this off. A glob that is not a relative path inside the work dir, or that uses `**`, stops kanpan at startup with a one-line error.

- Each matching directory that holds a `.git` entry (a clone or a linked worktree) is read like the agent's own worktree: its checked-out branch plus its reflog's branches, under the GitHub repository its `origin` names. Local agents only. The lookups ride the board's one search.

- The cell's first entry, the row's section and the `CI`, `CONFLICTS` and `UNRESOLVED` columns still follow the agent's recorded branch.

- `--format json`: each `additional_prs` entry gains `repo`, the nested repository as `owner/name` (`null` for a PR in the agent's own repository).

- Repository names are matched case-insensitively, so a remote that spells its repository in another case than GitHub does still finds its PRs.
