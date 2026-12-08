A grok agent's transcript shows a tool call within about a second of its tool starting, instead of once the next message arrives or the turn ends. mngr registers grok's `PreToolUse` hook for this: grok writes a call into its transcript before that hook runs, and only as the tool ends without one. The text of a message that calls a tool follows when the tool ends, as an agent step whose `extra.tool_call_ids` names the call, and the call is in one step, not two.

A `Task` call appears as its subagent starts, taken from grok's `PreToolUse` hook, since grok takes the call's line out of its transcript while the subagent runs. The subagent's session and type are on the call's result (`extra.subagent_session_id`, `extra.subagent_type`), not on the call.

A submitted prompt is a user step within about a second of grok's `UserPromptSubmit` hook, holding the prompt as that hook gives it, instead of once grok writes the prompt into its own transcript, which for a turn with no tool call is as the turn ends. The model's last message before it appears once the prompt is submitted, and a cancelled turn whose end grok reports after that submission, as with a message queued behind it, ends on an empty agent step after the prompt's step.

A call grok did not run has a result with no `content`: `is_error` and `is_permission_denied` for one a permission rule denied, `is_error` and `is_result_missing` for one still without a result when its turn's next message arrives, as after a `PreToolUse` hook refuses it. Grok gives the reason to the model and to no hook, so the transcript has none.

A turn cancelled while a tool ran carries its `finish_reason` on an empty agent step.
