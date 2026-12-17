# agy conversation format: recovering the protobuf schema

How to recover agy's protobuf conversation schema, map it onto the records the transcript
decoder emits, and re-verify it after an agy release. This is a maintenance procedure, not
shipped code -- the production reader is
`imbue/mngr_antigravity/resources/decode_agy_transcript.py` and the extractor is
`scripts/extract_antigravity_proto_schema.py`.

## Background: why this exists

agy stores each conversation as a SQLite database at
`$HOME/.gemini/antigravity-cli/conversations/<conversation_id>.db`.

This was **not always the case**. The transition, from agy's own changelog and confirmed
against real `~/.gemini` history:

| agy versions | released | conversation store |
|---|---|---|
| 1.0.0 – 1.0.3 | through 2026-05-31 | per-conversation JSONL at `brain/<id>/.system_generated/logs/transcript.jsonl` |
| 1.0.4 | 2026-06-01 | **SQLite `.db` becomes "the CLI's conversation format"**; JSONL still written for a few days |
| 1.0.5+ | 2026-06-03+ | SQLite `.db` only (interactive mode stops writing the JSONL) |

The original transcript streamer (`resources/stream_transcript.sh`) tails the **JSONL**,
which it was validated against on a live agy 1.0.0. Interactive agy >= ~1.0.5 no longer
writes it, so the streamer captures nothing. Note that `agy -p` (print mode) *still* writes
the JSONL as a side artifact -- which is why a print-mode "isolated repro" looked fine and
masked the break. The durable fix is to read the SQLite `.db`.

## The `.db` is protobuf, and agy publishes no schema

```
$ sqlite3 <conversation>.db .schema
CREATE TABLE `steps` (`idx` integer, `step_type` integer, `status` integer,
                      `step_payload` blob, ...);
CREATE TABLE `gen_metadata` (`idx` integer, `data` blob, `size` integer);
CREATE TABLE `trajectory_meta` (`trajectory_id` text, `cascade_id` text, ...);
```

`steps.step_payload` is a **protobuf** blob (`json_valid` is false; first byte `0x08`), not
JSON. agy's GitHub repo is distribution-only (no `.proto` files), there is no `agy export`
command, and no schema is published anywhere -- the community "wire-walks" it blind.

We do better: the `agy` binary is built with `google.golang.org/protobuf`, which **embeds
each `.proto` file's `FileDescriptorProto`** as a raw byte slice. We extract those to get
the real field names and enum values.

## Recovering the schema (`scripts/extract_antigravity_proto_schema.py`)

Run the committed extractor:

```
uv run python scripts/extract_antigravity_proto_schema.py "$(which agy)" --out /tmp/agy_descriptors --grep CortexStepType
```

This scans the binary for embedded `FileDescriptorProto`s (anchored on the
`0x0A <len> "<name>.proto"` name field), validates them, and writes/greps them. On agy
1.4.5 it recovers ~370 descriptors, including `codeium_common.proto` (which defines
`ChatToolCall`). `--grep` prints matching message/enum layouts.

Descriptors can sit back to back in the binary, so the extractor ends each one's extent at
the next one's `name` field.

## The recovered schema (agy 1.5.24 -- re-verify on each release)

SQLite tables map to `exa.analytics_pb` / `exa.cortex_pb` "Cortex trajectory" messages:
`trajectory_meta` <- `RecordCortexTrajectoryRequest`; `gen_metadata.data` <- serialized
**`exa.cortex_pb.CortexStepGeneratorMetadata`** (one row per LLM invocation); and each `steps`
row's `step_payload` is a serialized **`gemini_coder.Step`** (defined in
`third_party/gemini_coder/proto/trajectory.proto`):

```
gemini_coder.Step:
  f1   type             enum exa.cortex_pb.CortexStepType
  f4   status           enum exa.cortex_pb.CortexStepStatus
  f5   metadata         exa.cortex_pb.CortexStepMetadata {
                          f1  created_at { f1 sec; f2 nanos }   (step opened; a planner's model request went out)
                          f3  source
                          f4  tool_call -> exa.codeium_common_pb.ChatToolCall { f1 id; f2 name; f3 arguments_json }
                          f8  completed_at { f1 sec; f2 nanos } (step settled; a planner's reply finished)
                          f9  model_usage -> exa.codeium_common_pb.ModelUsageStats {
                                f2 input_tokens (cache-exclusive); f3 output_tokens (thinking-inclusive);
                                f4 cache_write_tokens; f5 cache_read_tokens; f7 message_id;
                                f9 thinking_output_tokens; f10 response_output_tokens
                              }
                          f20 source_trajectory_step_info -> SourceTrajectoryStepInfo { f3 metadata_index }
                          f24 model_info -> exa.codeium_common_pb.ModelInfo { f8 model_name }
                        }
  f6   subtrajectory    gemini_coder.Trajectory          (subagent steps)
  f10  code_action      exa.cortex_pb.CortexStepCodeAction
  f19  user_input       exa.cortex_pb.CortexStepUserInput        { f1 query; f2 user_response }
  f20  planner_response exa.cortex_pb.CortexStepPlannerResponse  {
                          f1 response; f3 thinking;
                          f7 tool_calls[] -> exa.codeium_common_pb.ChatToolCall { f1 id; f2 name; f3 arguments_json }
                        }
  f24  error_message    exa.cortex_pb.CortexStepErrorMessage { f3 error -> CortexErrorDetails { f1 user_error_message, f2 short_error, f3 full_error } }
  f31  error            exa.cortex_pb.CortexErrorDetails     (populated on failed tool steps whose GenericStepResult.result is empty)
  f140 generic          exa.cortex_pb.CortexStepGeneric {
                          f2 result -> exa.cortex_pb.GenericStepResult {
                            f1 result (tool output text);
                            f6 payload -> google.protobuf.Any (for run_command: exa.cortex.core.tools.RunCommand { f1 exit_code; f2 timed_out; f8 exit_code_unknown })
                          }
                        }
  ... ~60 more legacy tool/browser step types

exa.cortex_pb.CortexStepGeneratorMetadata (gen_metadata.data):
  f1   chat_model       exa.cortex_pb.ChatModelMetadata {
                          f4  usage -> exa.codeium_common_pb.ModelUsageStats
                          f15 completion_config -> exa.codeium_common_pb.CompletionConfiguration { f19 thinking_level }
                          f19 response_model (API model slug, e.g. "gemini-4-carbon")
                          f21 model_display_name (e.g. "Gemini 4 Carbon (High)")
                        }
  f2   step_indices     repeated uint32 (steps.idx values produced by this LLM invocation)

exa.cortex_pb.CortexTrajectoryMetadata (trajectory_metadata_blob.data WHERE id = 'main'):
  f5   parent_conversation_id   string (spawning parent UUID on subagent conversations; absent on root)
  f6   root_conversation_id     string (root conversation UUID; equals conv_id on root conversations)
  f8   subagent_spec            exa.cortex_pb.SubagentSpec (present on subagent conversations)
  f17  nesting_depth            uint32 (> 0 on subagent conversations; absent/0 on root)
```

Enums (subset relevant to a transcript):

```
CortexStepType:   14 USER_INPUT   15 PLANNER_RESPONSE   5 CODE_ACTION   17 ERROR_MESSAGE
                  98 CONVERSATION_HISTORY (bookkeeping; dropped)   101 SYSTEM_MESSAGE
                  132 GENERIC (all tool results since agy 1.1.20)
CortexStepSource: 2 MODEL   3 USER_IMPLICIT   4 USER_EXPLICIT   5 SYSTEM   6 SYSTEM_SDK
CortexStepStatus: 1 PENDING 2 RUNNING 3 DONE 4 INVALID 5 CLEARED 6 CANCELED 7 ERROR 8 GENERATING 9 WAITING 11 QUEUED 12 INTERRUPTED
```

Common-transcript mapping (the record kinds `common_transcript_convert.py` emits):

| Step.type | common-transcript record | fields surfaced |
|---|---|---|
| `USER_INPUT` (14) | user step | `user_input.query` or `user_input.user_response` |
| `PLANNER_RESPONSE` (15) | agent step | `planner_response.response`, `thinking` (`reasoning_content`), `tool_calls` (with native `ChatToolCall.id`), `model_name` + `reasoning_effort` (from `gen_metadata`), `metrics` (from `metadata.model_usage`, with cache-inclusive `prompt_tokens`) |
| `GENERIC` (132) | observation | `generic.result.result` (falling back to `Step.error` when the tool failed), paired 1-to-1 by `metadata.tool_call.id`, with `is_error` set on non-`DONE` status, non-zero `RunCommand.exit_code`, or `RunCommand.timed_out` |
| `CODE_ACTION` (5) | observation | fallback for call-id-less action records with string `content`, paired with the most recent pending call in the conversation |
| `CONVERSATION_HISTORY` (98) | dropped | -- |

## Decoding a conversation

The production reader is `imbue/mngr_antigravity/resources/decode_agy_transcript.py` -- a
self-contained protobuf wire-walk keyed to the field map above (**no `protobuf` library and no
shipped descriptors required**; only Python's stdlib `sqlite3`). It is what
`stream_transcript.sh` runs: it reads new `steps` rows from each of an agent's conversation
`.db` files and emits one JSON record per step for `common_transcript.sh`.

It opens the live `.db` `mode=ro` **without** `immutable=1`, because agy may be writing it
concurrently; see its `stream_conversation` docstring for why `immutable=1` is unsafe against a
live writer (static-snapshot tooling that reads a completed db could use `immutable=1`).

To eyeball a single `.db` by hand, call the same code directly (offset `-1` = from the start;
it gates on terminal status, so still-generating tail steps are omitted until they settle):

```
uv run python -c "from pathlib import Path; from imbue.mngr_antigravity.resources.decode_agy_transcript import stream_conversation; lines,_ = stream_conversation(Path('<conversation>.db'), 'conv', -1); print('\n'.join(lines))"
```

## Redoing this after an agy release

agy ships ~weekly. Releases are normally additive (new fields and enum values), which the
number-keyed decoder tolerates automatically: unknown fields are skipped and unknown enum
values fall back to `STEP_TYPE_<n>`. The case it cannot catch on its own is agy *reusing* an
existing field number for a new meaning -- protobuf forbids that, but agy controls both ends --
so re-verify or update the field map after each release:

1. Run the release-marked verification test. It extracts the live binary's descriptors via
   `scripts/extract_antigravity_proto_schema.py` and asserts every field number / enum value the
   production decoder relies on still matches -- turning the eyeball diff into an exact check. It
   requires `agy` on PATH (a missing binary is a hard failure, not a skip):

   ```
   just test libs/mngr_antigravity/imbue/mngr_antigravity/resources/test_antigravity_proto_schema.py::test_decoder_field_map_matches_installed_antigravity_binary
   ```

   To inspect the raw layout by hand instead, run the extractor and diff the `gemini_coder.Step`
   / `CortexStepType` / `CortexStepSource` output against the tables above:
   `uv run python scripts/extract_antigravity_proto_schema.py "$(which agy)" --grep CortexStep`.

   A `KeyError` naming a whole message (e.g. `gemini_coder.Step`) means either agy renamed or
   moved that message, or the extractor missed the `.proto` file that defines it. It is the
   extractor if the file's name is still in the binary
   (`LC_ALL=C grep -ac third_party/gemini_coder/proto/trajectory.proto "$(which agy)"`) but the
   extractor's `--out` directory has no `.fdp` for it
   (`third_party__gemini_coder__proto__trajectory.proto.fdp`); then fix the extractor.
2. If anything moved, update the constants in `decode_agy_transcript.py`, then re-run the test.
3. Decode a fresh `.db` and confirm user/assistant text round-trips.
