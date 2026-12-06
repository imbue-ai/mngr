The grok plugin runs Grok Build 2.x (xAI's `unified` channel) in place of 1.x, tested with 2.0.9.

- **Install.** A missing `grok` is installed with xAI's unified installer, and a pinned `version` is compared with grok's own version in `grok --version`. `mngr create` refuses a Grok Build 1.x in one line: ``mngr needs Grok Build 2.x, but `grok --version` reports 1.0.100; install 2.x with `curl -fsSL https://x.ai/cli/unified/install.sh | bash`.``

- **State.** A top-level turn lasts while grok keeps its session's run marker, so `/compact`, grok's follow-up turn after a background task and a `!` shell command of more than about a second read RUNNING. `turn_end` comes from grok's `Stop`, `StopFailure` and `StopCancelled` hooks and is null after a run that ends with none of them.

- **Sessions.** Sessions are read from 2.x's store, `agent-host/sessions`. A clone or an adopting agent resumes its copied session under the source's session id, in its own work dir. `mngr destroy` preserves `agent-host/sessions` and `agent-host/projects`. If grok exits before its session starts, the agent reads DONE and keeps its session; the launch no longer starts a fresh session in its place.

- **Transcript.** `mngr transcript` is built from 2.x's transcript files and mngr's hooks. Those files hold no tool results, no separate reasoning and no times, so there are no observation records, and a step's `timestamp` is when mngr read its line.

- **Model state, config and keys.** `model_state.json` names a model defined in `config.toml` by its alias. Every agent's `config.toml` turns off Remote Control, cloud agents and the daemon grok windows can share. mngr no longer refuses Ctrl+O, or `1` on a permission card.

- **An agent created on Grok Build 1.x.** Once grok is 2.x, `mngr upgrade <name>` restarts the agent onto its session, which grok imports under the same session id. With only one of the two done, mngr does not track its turns.

- **Removed.** The `events/grok/hook_failures` events, and `grok_config.compute_session_bucket_name`, `SessionBucketNameError` and `parse_launch_env_work_dir`. `grok_sessions.list_local_root_session_dirs` and `find_local_session_dir` return directories of the 2.x store, which hold no transcript.
