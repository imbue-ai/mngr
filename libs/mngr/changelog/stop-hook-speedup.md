The shell libraries that agents' hooks and transcript scripts source start fewer processes, which matters at the end of every agent turn on a sandboxed (gVisor) host, where each process start costs several milliseconds.

- Under bash 5.1 or later, a `mngr_log.sh` log line reads the clock, makes its event id and escapes its message without starting a process (it used to start `date`, `head`, `xxd`, `dirname` and `mkdir`, plus two subshells). Older shells log as before. `_json_escape_into <variable> <string>` is new, for callers that want the escaped text without a subshell.

- Under bash 5, `mngr_background_task_lib.sh` reads the clock without starting `date`.

- `mngr_common_transcript_poll_wait` takes a fraction of a second (`0.05`). Under bash 5 that wait starts no process either; an older bash sleeps through it.
