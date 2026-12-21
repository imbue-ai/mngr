# Changelog - mngr_opencode

A concise, human-friendly summary of changes to the `mngr_opencode` project. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: opencode agents report `session_title` (opencode's generated title or `/rename` name, skipping the `New session - <time>` placeholder), written by the lifecycle plugin; existing agents need `mngr upgrade` and report it from their next title event.

## [v0.4.0] - 2026-12-14

### Added

- Added: opencode agents record `turn_end`: `COMPLETED` on a final reply, `FAILED` on an opencode error, `INTERRUPTED` on an abort or a declined permission/question; existing agents need `mngr c <name> --reuse --update`.
- Added: `mngr upgrade` support: rewrites `commands/opencode_launch.sh` and `mngr_opencode_plugin.ts`, then restarts an idle agent and resumes its session; agents not launched via `commands/opencode_launch.sh` are skipped until `mngr create NAME --reuse --update`.

### Fixed

- Fixed: An opencode agent stopped or crashed mid-turn reads `WAITING` instead of `RUNNING` after its next start; already-stuck agents clear once restarted on the new launch script (e.g. `mngr upgrade --force NAME`).

## [v0.3.1] - 2026-10-28

### Added

- Added: `version_mismatch` setting on the opencode agent type: `ERROR` (default) fails `mngr create` on a version mismatch; `WARN` logs a warning and creates on the installed binary.

### Changed

- Changed: The pinned-version check now runs whenever `version` is set, even with `check_installation = false` (which now only controls install-if-missing), and probes the binary itself so a wrapper command no longer skips it.

### Fixed

- Fixed: A laptop-side `mngr list` of a remote host (modal, vps, imbue_cloud) no longer misreads a live opencode agent as DONE; the agent class now declares its process name (`opencode`), which that listing reads.

## [v0.3.0] - 2026-10-22

### Added

- Added: `version` field on the opencode agent type pins the installed opencode CLI; provisioning verifies the installed opencode matches and errors on mismatch.
- Added: `update_policy` field on the opencode agent type (`AUTO` / `ASK` / `NEVER`, default `NEVER`) governs opencode's startup auto-update via the `autoupdate` key in the per-agent `opencode.json`.
- Added: `output_style` and `append_system_prompt` config fields, written to the per-agent `AGENTS.md`, so `mngr create --type opencode --template chat` works.
- Added: `MNGR_OPENCODE_BIN` may be a multi-word launch command (e.g. a wrapper), used for both the server and the TUI.

### Changed

- Changed: Opencode agent lifecycle detection now targets the agent's primary tmux window by name (`tmux.primary_window_name`, default `agent`) instead of the literal `:0` index, so it works regardless of the user's tmux `base-index`.
- Changed: The common transcript is now the ATIF-shaped stream (`header` / `step` / `observation`, pinned to `ATIF-v1.7`) instead of the `user_message` / `assistant_message` / `tool_result` envelope: tool arguments and output are no longer truncated, reasoning is captured as `reasoning_content`, per-record annotations move under `extra`, `source` is renamed `emitter`, and the header `event_id` is unique per agent.

### Fixed

- Fixed: `mngr list` reports an opencode agent blocked on a tool-approval prompt as `WAITING` instead of `RUNNING`.
- Fixed: `mngr list` no longer shows `plugin.opencode.waiting_reason` on agents of other types (nor spends a remote call per agent on it).
- Fixed: The message-delivery `curl` POST times out after `send_command_timeout_seconds` (default 15s), so a hung server fails the send instead of holding the agent's message lock forever.
- Fixed: The TUI starts on hosts whose `/tmp` is `noexec` (such as the workspace image): `TMPDIR` points at a per-agent directory under the agent state dir.

## [v0.2.17] - 2026-06-18

### Added

- Added: Session adoption — `mngr create opencode --adopt <id-or-db-path>` makes a fresh opencode agent resume an existing conversation. The plugin resolves the id across the user-native opencode db and every live/preserved mngr agent's db, copies the source db (and `-wal`/`-shm` sidecars) into the new agent, rebinds the session's stored worktree path to the new agent's work dir, and writes a resume pointer. The flag is repeatable (subsequent sessions are merged into the single `opencode.db` so all appear in the switcher; the last one is resumed) and may be combined with `--from`. `--adopt-session` is accepted as an alias.
- Added: `--from <agent>` cloning of an opencode agent now resumes the source's conversation — the source's opencode store is transferred, the root session id is rebound to the clone's work dir, and a resume pointer is written. A source with no opencode store warns and starts fresh.
- Added: `OpenCodeAgent` declares the new capability mixins (`HasSessionPreservationMixin`, `HasUnattendedModeMixin`, `HasPermissionPolicyMixin`, `HasAutoInstallMixin`, `CliBackedAgentMixin`, `InteractiveAgentMixin`), so these capabilities are code-detectable in the agent capability matrix.
- Added: Auto-install of the `opencode` CLI — provisioning installs it (`curl -fsSL https://opencode.ai/install | bash`) when missing, gated by consent on local hosts and the remote-install config flag on remote hosts. New `check_installation` config field (default `True`) disables the check.

### Changed

- Changed: The opencode common-transcript emitter now emits `finish_reason` instead of `stop_reason` (aligning with the OpenTelemetry GenAI vocabulary) and an ordered `parts[]` array on assistant records preserving the text/tool-call interleaving.

## [v0.2.16] - 2026-06-16

### Added

- Added: opencode agents now preserve transcripts (raw + common) and the root session-id history on destroy, matching the claude plugin. New `preserve_on_destroy` config option (default `true`) — copied to `<local_host_dir>/preserved/<agent-name>--<agent-id>/`. Works for both online destroys and offline host destruction. opencode's native resumable session store (the SQLite `opencode.db` plus its `-wal`/`-shm` write-ahead-log sidecars and `storage/`) is preserved too, so the session can be resumed/adopted; the sibling `auth.json` (a symlink to shared credentials) and `log/` are excluded. WAL sidecars are copied alongside the db so recent (not-yet-checkpointed) turns are not lost.

## [v0.2.15] - 2026-06-16

### Added

- Added: `waiting_reason` field in `mngr list` for opencode agents (matching claude and codex): `PERMISSIONS` while blocked on an `ask` permission prompt, `END_OF_TURN` when idle. The in-process plugin tracks opencode's `permission.asked` / `permission.replied` events (concurrent prompts handled, accepting both the binary's and the SDK's event names). The reason is gated on the agent's `active` marker via a shared `classify_waiting_reason` in mngr core so claude / codex / opencode cannot drift.

## [v0.2.14] - 2026-06-15

## [v0.2.13] - 2026-06-13

### Added

- Added: Real OpenCode agent-type support at roughly `mngr_antigravity` parity (previously a bare config shell that ran the binary but reported WAITING forever, with no transcript, resume, or isolation). Each agent runs a headless `opencode serve` plus an `opencode attach` TUI client, driven by an in-process TypeScript plugin over the server's HTTP API: subagent-aware RUNNING/WAITING lifecycle, conversation resume across `mngr stop`/`start`, in-process raw and common transcripts (`emit_common_transcript`, default on), per-agent isolation (`OPENCODE_CONFIG_DIR`/`XDG_DATA_HOME`), and shared auth (the per-agent `auth.json` symlinks to the user's global login; `symlink_auth = false` for full isolation).
- Added: `opencode` agent-type config options (`config_overrides`, `sync_global_config`, `symlink_auth`, `auto_allow_permissions`, `emit_common_transcript`), plus a conformance test asserting opencode's emitted common-transcript records validate against the canonical envelope schema (`imbue.mngr.agents.common_transcript_records`), run on the shared agent release-lifecycle harness.

## [v0.2.12] - 2026-06-08

## [v0.2.11] - 2026-06-05

## [v0.2.10] - 2026-06-01

## [v0.2.9] - 2026-05-28
