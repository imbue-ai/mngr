Antigravity's transcript pipeline marks directly invoked subagent conversations as ATIF sidechains (`extra.is_sidechain: true`, with `extra.parent_conversation_id` when known) instead of flattening them into the root conversation's main lane:

- `decode_agy_transcript.py` reads `CortexTrajectoryMetadata` from each conversation database's `trajectory_metadata_blob` (`parent_conversation_id`, `root_conversation_id`, `subagent_spec`, `nesting_depth`) to classify subagents independently of `statusLine` timing or session restarts, falling back to `PreInvocation` lineage captured by `capture_conversation_id.sh` (`antigravity_conversation_parents`, preserved on destroy beside the conversation-ids file) when the blob is absent.

- `common_transcript_convert.py` propagates `is_sidechain` and `parent_conversation_id` onto both ATIF steps and observation results while keeping per-conversation tool-call pairing isolated.

- `decode_agy_transcript.py` prefers `CortexErrorDetails.short_error` over the often-generic `user_error_message` banner when decoding `ERROR_MESSAGE` and `Step.error` records so actionable provider errors (such as `429 RESOURCE_EXHAUSTED`) are preserved.
