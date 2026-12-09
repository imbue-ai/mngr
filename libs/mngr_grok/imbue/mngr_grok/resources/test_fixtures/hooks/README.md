# Hook payload sequences

Hook payloads captured from the real `grok 2.0.13` binary (pinned build, stub model server), merged with the changes of each session's run marker, `$GROK_HOME/agent-host/sessions/<session id>/grok-started-run`, which holds the promptId of the run in progress, and, in `await_cancel`, with the changes of each background shell's terminal file, `$GROK_HOME/agent-host/projects/<work dir>/terminals/<task id>.txt`.
`grok_hook_test.py` replays them through `grok_hook.py`: it writes each marker change to the session's marker file, with or without the transcript streamer's `--sync-run <sessionId>` call after it, and each terminal file change to that file.

## Format

One JSON object per line:

- line 1, `{"kind": "labels", ...}`: the binary version, the capture's name, and short labels for the session ids (`R`, `R2` for roots, `C1` for subagents), prompt ids (`p1`, `C1.p1`, `wake-T1` for a background-shell wake, `wake-C1` for a subagent wake, `compact1` for a `/compact`) and, under `tasks`, background task ids (`T1`) that the tests use in their step descriptions;
- `{"kind": "hook", "t": <seconds since the first step>, "payload": {...}}`: a hook payload exactly as grok sent it on stdin, recorded when the hook command started;
- `{"kind": "run_marker", "t": ..., "sessionId": ..., "promptId": ...}`: the session's run marker changed to that promptId, or was removed (`null`), seen by a 3 ms poll;
- `{"kind": "terminal_file", "t": ..., "path": ..., "taskId": ..., "text": ...}`: the terminal file at `path`, relative to `$GROK_HOME`, changed to `text`, seen by a 5 ms poll.

Steps are in the order observed.
Normalised: absolute scratch paths are replaced by `/scratch/<capture>` (also inside the project directory name of `transcriptPath`), and every payload `timestamp` by a fixed placeholder; the `t` field keeps the timing.
Session ids, prompt ids, prompts and all other fields are verbatim.

Each capture registered one recording command for all fifteen hook events; `stop_block` and `stop_gate_cancel` also registered the `Stop` hook they describe.
A session quit with Ctrl+Q ends with `SessionEnd` and `Stop{shutdown}`, in either order.

## Files

| File | Shows |
|---|---|
| `plain.jsonl` | One plain turn: the marker appears 16 ms before `UserPromptSubmit` and goes 8 ms after `Stop`; `idle_prompt` 60 s after it; quit. |
| `tool.jsonl` | One turn with a foreground tool call (`PreToolUse`, `PostToolUse`, neither with a promptId). |
| `fg_subagent.jsonl` | Plain, two tool turns, a foreground subagent turn (the child's `SubagentStop` and `SessionEnd` arrive while the parent's turn runs, before the spawn's `PostToolUse`), quit, `--resume` (`SessionStart{load}`) and one more turn. |
| `bgsubagent.jsonl` | A background subagent outlives its spawning turn (the `Stop` snapshot lists it); it ends while the parent is idle, and the wake run's marker appears 3 ms after its `SessionEnd`. The wake run has no `UserPromptSubmit`. |
| `bgsubagent_busy_root.jsonl` | The same child ends while the parent runs a second user turn; the wake run's marker appears 30 ms after that turn's marker goes. |
| `bgshell.jsonl` | A background shell outlives its turn; the wake run's marker, `Notification{task_complete}` 8 ms later, `Stop`, and no `UserPromptSubmit`. |
| `await_cancel.jsonl` | Ctrl+C while a turn waits on its background shell's output: `StopCancelled` lists no task; the shell's terminal file reads `status: running` until it ends, then `succeeded`, 26 ms before `Notification{task_complete}`; no wake run follows; then a normal turn. |
| `interrupt.jsonl` | Two turns cancelled with Ctrl+C (mid-stream, mid-tool): the marker goes 29-57 ms before `StopCancelled`; then a normal turn. |
| `send_now.jsonl` | A queued message sent with "send now": the cut turn's marker goes (no `Stop`, no `StopCancelled`) and the queued message's appears 25 ms later, before its `UserPromptSubmit`. |
| `queued.jsonl` | A message queued behind a slow turn: that turn's `Stop`, its marker gone, and the queued message's marker 14 ms later. |
| `stop_block.jsonl` | A `Stop` hook that blocks once per run: two `Stop{end_turn}` per prompt id (`stopHookActive` false, then true) under one marker; also on a background-shell turn and its wake. |
| `idle_prompt.jsonl` | `GROK_IDLE_NOTIFICATION_DELAY_MS=3000`: `idle_prompt` after turns, suppressed by a turn sent 2 s after the previous one, and after a cancelled turn. |
| `cancel_before_reply.jsonl` | Ctrl+C before the model's first reply: the marker goes, then `StopCancelled`; grok puts the prompt back in its composer, which a second Ctrl+C clears with no hook; then a normal turn. |
| `failed_turn.jsonl` | A turn whose model request fails with HTTP 400: the marker goes 130 ms after `UserPromptSubmit`, then `Notification{agent_error}` and `StopFailure{invalid_request}`, both with the promptId; then a normal turn. |
| `failed_wake.jsonl` | A background-shell wake whose model request fails the same way: `StopFailure` for a promptId no `UserPromptSubmit` named. |
| `compact.jsonl` | A turn, `/compact` (the marker, `PreCompact{manual}`, `PostCompact{manual}`, the marker gone; no `UserPromptSubmit`, no `Stop`) and a turn. |
| `stop_gate_cancel.jsonl` | Ctrl+C 1 s into a user `Stop` hook that sleeps: the marker goes, then grok reports `StopCancelled` for the prompt id its `Stop` already reported; then a normal turn. |
| `new_session.jsonl` | A turn, `/new` (`SessionStart{new}` for a second root) and a turn there, quit (both roots end), `--resume` of the first root and a turn. |
