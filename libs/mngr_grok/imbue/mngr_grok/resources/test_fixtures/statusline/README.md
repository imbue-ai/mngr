# Status-line fixtures

`payloads.jsonl` holds `[ui.status_line]` command payloads the pinned grok 2.0.13 binary sent on stdin, captured from a `grok --session-id <id>` launch against a local stub model server with a custom model `[model.stub]` offering the efforts `low` and `high` (default `high`) and a second custom model `[model.stub2]` offering none.
Grok runs the command as soon as the session starts, before any prompt, and names a custom model by its config alias in `model.id`.
`resources/grok_statusline_test.py` feeds them to `grok_statusline.py`.

One JSON object per line, `{"label": ..., "payload": {...}}`:

| Label | When grok sent it |
|---|---|
| `at_session_start` | The first run of the session, 1.4 s after the launch, with nothing typed. |
| `during_first_turn` | During the first turn: it adds `prompt_id`, `turn` and `session_name`. |
| `after_effort_low` | Within 0.1 s of `/effort low`. |
| `after_model_without_efforts` | Within 0.1 s of the `/model stub2` that switched to the model without efforts: the payload has no `effort` key. |

Normalised: the capture's scratch directory is replaced by `/scratch`.
