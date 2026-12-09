# Config and launch fixtures

Files a grok 2.0.13 agent of mngr ran with, used by `grok_config_test.py` and `resources/grok_launch_test.py`.
Every one was checked against the pinned binary with a local stub model server; none comes from a real account.

| File | What it shows |
|---|---|
| `config_full_isolation.toml` | A per-agent `config.toml` with codebase upload and workspace teleport off, Remote Control, cloud agents, the shared daemon and the model's feedback tool off, `permission_mode = "ask"`, the input, screen, follow-up, `/new`, permission-row and sandbox pins, `[memory]` and `[memory_v2]` off, a custom stub model, the Claude isolation marker, every `[compat.claude]` and `[compat.cursor]` cell off and `[compat.codex] sessions = false`. `grok inspect --json` reported exactly two config warnings for this file, both `unknown-field`: `claude_compat` and `privacy`, keys grok itself reads. The `[ui.status_line]` command path is `/fixture/statusline_silent.sh`. |
| `hooks_mngr.json` | The hooks file of an agent whose hooks grok ran: each event runs `./grok_hook.py`, which grok resolves against the file's directory. |
| `role_prompt_with_frontmatter.md` | A role file starting with `---` frontmatter and holding double quotes, `$` forms, backticks and consecutive blank lines. Passed as `"--rules=$(cat role_prompt_with_frontmatter.md)"`, it reached the model verbatim, without its trailing newline, inside the system prompt's `<human_rules>` block. |
