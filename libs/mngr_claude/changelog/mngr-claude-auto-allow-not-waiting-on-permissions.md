A claude agent with `auto_allow_permissions` reads RUNNING while a tool call that mngr's hook approved runs. It used to read WAITING with `waiting_reason` `PERMISSIONS` from the moment Claude asked until the tool finished, with no prompt on screen, in `mngr list` and everything else that reads the state, and `mngr message` refused to send to it for that long.

A prompt Claude leaves on screen whatever a hook answers still reads `PERMISSIONS` on such an agent: a question (`AskUserQuestion`) or a plan approval (`ExitPlanMode`) at once, and any other, such as one for an MCP tool that requires your input, once Claude sends its `permission_prompt` notification a few seconds after the prompt appears. Agents without `auto_allow_permissions` get the same hooks as before, and an existing agent gets the new hooks from `mngr upgrade`.

New `harness_internals(harness="claude")` release tests pin the Claude Code behaviour these hooks rely on. The README documents `waiting_reason`.
