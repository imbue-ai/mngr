Antigravity's transcript decoder and ATIF converter surface `agy >= 1.1.20` `GENERIC` (`step_type = 132`) tool results, model identity, and per-inference token usage metrics in `common_transcript`:

- Tool calls on `PLANNER_RESPONSE` emit `ChatToolCall.id`, and `GENERIC` tool steps pair 1-to-1 with their originating calls (including parallel multi-tool turns), surfacing `GenericStepResult.result` text, `Step.error` (`CortexErrorDetails`) messages when a tool invocation fails, and `is_error` / `exit_code` from `RunCommand` payloads alongside non-`DONE` step statuses.

- `PLANNER_RESPONSE` steps resolve `model_name` and `reasoning_effort` from the conversation database's `gen_metadata` table (`CortexStepGeneratorMetadata.chat_model`, falling back to `CortexStepMetadata.model_info`; a step read before its `gen_metadata` row is committed waits up to about 2 s for it) and map `CortexStepMetadata.model_usage` (`ModelUsageStats`) onto cache-inclusive ATIF `metrics`.
