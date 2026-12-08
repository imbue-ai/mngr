# grok session fixtures

What the real `grok 2.0.13` binary (pinned build, stub model server) wrote and ran over a session: every version of each transcript file under `$GROK_HOME/agent-host/projects/<work dir name>/agent-transcripts/`, every version of each session's `usage.json`, the changes of each session's run marker, and every hook payload, in the order observed.
The tests replay a file through mngr's hook handler, transcript streamer and common-transcript converter (`resources/testing.py`: `replay_session_fixture`).

## Format

One JSON object per line:

- line 1, `{"kind": "labels", ...}`: the binary version, the capture's name, and short labels for the session ids (`R`, `R2` for top-level sessions, `C1` for subagents) and prompt ids (`p1`, `C1.p1`, `wake1` for the run after a background task ends, `compact1` for a `/compact`) that the tests use in their step descriptions;
- `{"kind": "transcript", "t": <seconds since the first step>, "path": ..., "content": ...}`: grok replaced the transcript file at `path`, relative to `agent-transcripts`, with `content`. A top-level session's file is `<session id>/<session id>.jsonl`; a subagent's are `<session id>/subagents/<child id>.jsonl`, which mngr reads, and `<session id>/subagents/<child id>/<child id>.jsonl`;
- `{"kind": "usage", "t": ..., "sessionId": ..., "content": {...}}`: grok replaced that session's `usage.json` with `content`;
- `{"kind": "run_marker", "t": ..., "sessionId": ..., "promptId": ...}`: the session's run marker changed to that promptId, or was removed (`null`);
- `{"kind": "hook", "t": ..., "payload": {...}}`: a hook payload exactly as grok sent it on stdin, recorded when the hook command started.

File changes were seen by a 3 ms poll; each capture registered one recording command for all fifteen hook events.
Normalised: absolute scratch paths are replaced by `/scratch/<capture>` (also inside the project directory name of `transcriptPath`), and every payload `timestamp` by a fixed placeholder; the `t` field keeps the timing.
Ids, prompts, transcript lines, usage entries and all other fields are verbatim.

What the files show about grok's transcript:

- a line is one message, `{"role": "user" | "assistant", "message": {"content": [...]}}`, with `text` and `tool_use` parts; there is no tool result, no time and no id but a tool call's;
- a message that calls a tool gets its line about 25 ms before the call's `PreToolUse` hook, holding only its `tool_use` parts; a grok with no `PreToolUse` hook registered writes no line until the tool ends. As the tool ends, before the call's `PostToolUse` hook, that line is written again with the message's `text` parts ahead of them, or taken out;
- grok writes a whole new file on every change. A turn's lines are all there when its `Stop`, `StopCancelled` or `StopFailure` hook starts, and the next prompt's `UserPromptSubmit` sees the file as that turn left it, plus, after a `/compact`, the prompt before the compaction written again;
- a `Task` call's line is taken out as its subagent starts, about 30 ms after the call's `PreToolUse` hook starts, and written again as a foreground subagent ends;
- during a turn the file can lose its last line and get it back: a `tool_use` line taken out as its tool ends returns, with the message's `text` parts, when the next message's line is written;
- a subagent's file gets its prompt when the subagent starts, its messages as they finish, and `{"type": "turn_ended", "status": ...}` as its last line.

## Files

| File | Shows |
|---|---|
| `plain.jsonl` | Two plain turns: both lines of a turn land about 20 ms before its `Stop`. |
| `tool.jsonl` | A quick foreground tool: the file holds the prompt and the `tool_use` line (322 bytes), then the prompt alone (120), then all three lines (422). |
| `slow_tool.jsonl` | A slow streamed reply, then an 8 s foreground tool: the `tool_use` line stays through the tool. |
| `narrated_tools.jsonl` | Three turns whose messages say something and call a tool: an 8 s command and the 8 s `Await` on a background command, whose `tool_use` lines get their text as the tool ends; the background command and a quick command, whose lines go as the tool ends and return with their text. |
| `refused_tools.jsonl` | A command a `PreToolUse` hook refuses (exit 2 with a JSON `permissionDecisionReason`): no hook follows until `Stop`. A `Read` a `[permission] deny` rule denies: `PermissionDenied`, with no reason. Then a command that runs. The capture also registered the refusing hook. |
| `fg_subagent.jsonl` | Plain, two tool turns, a foreground subagent turn (the `Task` line goes and returns; the child's files), quit, `--resume` (`SessionStart{load}` sees the file whole) and one more turn. |
| `bgsubagent.jsonl` | A background subagent outlives its turn; its end starts a run whose user line grok wrote itself (`<user_query>Perform any necessary follow-up actions…`). `usage.json` gets a `usage:<child id>:…` entry. |
| `bgsubagent_busy_root.jsonl` | The same child ends while the parent runs a second user turn. |
| `bgshell.jsonl` | A background shell outlives its turn; the run after it ends adds only an assistant line. |
| `interrupt.jsonl` | Two turns cancelled with Ctrl+C (mid-stream: the partial reply is kept; mid-tool: the `tool_use` line is kept), then a normal turn. Each cancelled turn's `usage.json` entry counts no tokens. |
| `send_now.jsonl` | A queued message sent with "send now": the cut turn's lines land 2 ms before the queued message's run marker and 23 ms before its `UserPromptSubmit`; the cut turn gets no end hook. |
| `queued.jsonl` | A message queued behind a slow turn. |
| `stop_block.jsonl` | A `Stop` hook that blocks once per run: each continuation starts with a user line grok wrote itself (`Stop hook feedback: …`) and gets its own `usage:<prompt id>:…` entry. |
| `failed_turn.jsonl` | A turn whose model request fails with HTTP 400: only its user line, and a `failed:<prompt id>` usage entry; then a normal turn. |
| `failed_wake.jsonl` | The run after a background shell ends fails the same way: no line at all. |
| `stop_gate_cancel.jsonl` | Ctrl+C 1 s into a `Stop` hook that sleeps: `Stop`, then `StopCancelled` for the same prompt id; its usage moves to a `usage:<prompt id>` entry. |
| `new_session.jsonl` | A turn, `/new` (a second top-level session with its own file) and a turn there, quit, `--resume` of the first session and a turn. |
| `cancel_before_reply.jsonl` | Ctrl+C before the model's first reply writes the prompt's user line (137 bytes); the second Ctrl+C, which clears the prompt grok put back in its composer, empties the file; the next prompt's lines start at byte 0. |
| `subagent_cancel.jsonl` | Ctrl+C while a foreground subagent runs: the subagent goes on and ends `aborted` when grok quits. |
| `compact_resume.jsonl` | Turns, `/compact` (`PreCompact`, `PostCompact`; the file is unchanged), a turn, quit, `--resume` and a turn. As the next prompt is submitted, grok writes the prompt before the compaction again, as a user line ahead of the new prompt's. |
| `kill_resume.jsonl` | grok killed mid-reply (SIGKILL): the partial reply is written and `SessionEnd` runs; `--resume` and a turn. |
| `clone.jsonl` | A session copied into another grok home as `mngr create --from` copies it, then `--resume`: grok writes the whole source history (1119 bytes) into the new home's file before `SessionStart{load}`; a turn, quit, `--resume` and a turn. |
