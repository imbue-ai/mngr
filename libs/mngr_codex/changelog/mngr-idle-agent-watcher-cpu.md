An idle codex agent no longer costs its host a steady slice of a core. Its transcript streamer, converter and background supervisor each started processes on every poll cycle whether or not anything had changed; under gVisor, where a process start costs tens of milliseconds of CPU, the transcript streamers of 22 live chats on one production workspace took about 2.5 of its 8 cores.

- The transcript streamer and the common-transcript converter skip a cycle when nothing they read has been written since their last pass, and wait between cycles without starting a process. Measured idle under gVisor on a 70 MB rollout, the streamer went from about 8% of a core to about 0.3%, and a turn still reads `RUNNING` within a second.

- The background supervisor asks codex's app-server for background work only while a turn is open, once after it closes or a turn's end is recorded, and while a background task record remains, instead of starting `python3` every 5 seconds for every agent.

- An agent created before `codex_turn_hook.sh` (which reads its turn from codex's app-server) now asks for the thread's status without its turns. With its turns, codex rebuilt them from the whole rollout on every `mngr list`, which cost 18-29% of a core per agent with a long conversation. `mngr message` also reads the status without the turns when it checks whether the turn it started is blocked on an approval or a question.

Existing agents pick up the streamer, converter and supervisor changes when `mngr upgrade` rewrites their scripts.
