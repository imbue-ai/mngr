Two grok release tests no longer fail on timing, and the docs say what grok does with a `Task` call's line.

- Grok's transcript does not always hold a `Task` call's line while its subagent runs: grok 2.0.13 writes it before the subagent starts in some runs and only as the subagent ends in others. The subagent release test required the line to be absent, and failed whenever grok had written it. It now requires what mngr promises either way: the call is in the common transcript, once, while the subagent runs.

- The tool-result contract test required each top-level call's result directly after the step that made the call. A subagent's own steps can land between its `Task` call and that call's result, so the test now reads the order within the root session's lane.

- The background-subagent wake-turn release test is marked flaky: grok can end the subagent's session before the wake turn's marker is written.
