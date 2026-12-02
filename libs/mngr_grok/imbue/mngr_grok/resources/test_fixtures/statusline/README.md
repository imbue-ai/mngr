# Status-line fixtures

`payloads.jsonl` holds `[ui.status_line]` command payloads the pinned grok 1.0.62 binary sent on stdin, captured from a bare `grok` launch against a local stub model server with a custom model offering the efforts `low` and `high` (default `high`) and a second custom model offering none.
A launch with `--session-id` (as mngr launches) runs the command as soon as the session starts, before any prompt.
`resources/grok_statusline_test.py` feeds them to `grok_statusline.py`.

One JSON object per line, `{"label": ..., "payload": {...}}`:

| Label | When grok sent it |
|---|---|
| `first_run_as_the_first_prompt_is_typed` | The first run of the session, while the first prompt was being typed; nothing ran on the idle pane before it. |
| `during_first_turn` | During the first turn: it adds `prompt_id` and `turn`. |
| `after_effort_low` | About 0.6 s after `/effort low`. |
| `after_model_without_efforts` | About 0.6 s after `/model` switched to the model without efforts: the payload has no `effort` key. |

Normalised: the capture's scratch directory is replaced by `/scratch`, also inside the URL-encoded session bucket of `transcript_path`.
