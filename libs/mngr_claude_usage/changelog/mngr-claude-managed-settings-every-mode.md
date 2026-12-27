Fixed `mngr usage` recording nothing for an isolated-mode Claude agent (`isolate_local_config_dir = true`, the default) in a git worktree whose main checkout sets a `statusLine` in `.claude/settings.local.json`, which Claude Code reads over the worktree's.

The usage shim now goes into the `--settings` file mngr passes to Claude in both modes, above the user and project settings files. It wraps the `statusLine` Claude would otherwise show, which mngr asks the host's `claude` for at provision; provisioning fails if `claude` cannot answer.

An isolated-mode agent launched with your own `--settings` keeps its shim in the work dir's `.claude/settings.local.json`, and gets none when that file or the main checkout's already sets a `statusLine`; use `settings_overrides` instead. A host with no `claude` gets none either. mngr warns in both cases. Headless agents get no shim. Existing agents pick this up on `mngr create <name> --reuse --update`.
