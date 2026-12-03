The approximate response stream (`streaming_snapshot_interval_seconds`) no longer reports an earlier turn's reply: until Claude wrote something in a turn, the stream buffer held the previous turn's reply, and a reader of its deltas got it again. The buffer now holds only the running turn's last reply.

For callers that capture the pane themselves, `stream_snapshot.extract_message_region` returns a reply only while Claude is still writing it; `extract_running_turn_message_region` also returns one the turn has finished above its tool calls. `StreamBufferState.ingest_block` returns False for rows that continue nothing read before, such as a tool's output that fills the screen.

The text read back is closer to what Claude wrote: a bare URL comes back as the URL, not `[url](url)`; a table cell that wraps comes back as one cell; a reply with a table no longer comes back with parts of the reply before it; a line that starts with `●` no longer cuts the reply short; the spinner is not read as a reply's first line; and a tool call waiting to start under another tool's output, such as `Skill(name)`, is not read as a reply.

A new release test, marked `harness_internals(harness="claude")`, pins how a real claude draws a reply it is writing (with a bare URL, and above a queued message) and the previous turn's reply above a running tool call.
