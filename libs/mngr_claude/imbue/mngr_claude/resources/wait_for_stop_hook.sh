#!/usr/bin/env bash
#
# wait_for_stop_hook.sh
#
# A Claude Code Stop and StopFailure hook that waits for all other stop hooks
# to finish, then runs post-completion actions before marking the agent
# inactive. Both events run it because they are the two mutually exclusive
# turn-end paths: Claude Code routes a turn that died on an API error (a usage
# limit, a rate limit) to StopFailure and returns before the Stop pass, so an
# agent whose turn ended that way would otherwise never be marked inactive.
#
# Phases:
#   1. Wait for the session transcript to hold the turn's final reply (Claude
#      Code starts its stop hooks before that record reaches the file), then
#      flush the transcript pipeline, which must not run ahead of it.
#   2. Wait for all other stop hooks of this turn end to exit (or for MAX_WAIT
#      seconds to elapse).
#   3. Run post-completion actions:
#        - If the code-guardian orchestrator wrote
#          .reviewer/outputs/orchestrator_success at the project root
#          ($CLAUDE_PROJECT_DIR), upload the autofix issue file of the commit
#          that marker names
#          (.reviewer/outputs/autofix/issues/${commit_hash}.jsonl) to the
#          code-review-json Modal volume and remove the marker.
#        - Invoke notify_user (best-effort; silently skipped if the command
#          is not defined).
#   4. Record how the turn ended, then mark the agent inactive, unless a queued
#      prompt is about to start the next turn or another stop hook blocked the
#      turn end, and exit.
#
# Identification strategy:
#   Claude Code starts every hook of one event together, each as its own direct
#   child with CLAUDE_PROJECT_DIR in its environment. The other stop hooks of
#   this turn end are therefore the Claude process's children that carry that
#   variable and started when this hook did. A Bash tool task carries no
#   CLAUDE_PROJECT_DIR; a plugin's long-running server and a hook left running
#   by an earlier event do, and their start time sets them apart.
#
#   Claude Code starts them within milliseconds on an idle host, but up to about
#   a second apart under heavy CPU load (3 s at worst in testing). This hook
#   lists the others once its own waits are done, and again each time every hook
#   it found has exited. A hook that starts after the last listing, or further
#   than SIBLING_START_WINDOW from this one, is not waited for: the agent is
#   marked idle while that hook still runs. If that hook then blocks the turn
#   end, stream_transcript.sh marks the agent active again (see
#   stop_hook_blocks_seen).
#
# This hook runs at the end of every turn and Claude Code holds the next turn
# until it exits, so it starts as few processes as it can: each one costs
# several milliseconds on a sandboxed host.

set -euo pipefail

# Configuration (override via environment)
# How long to pause between two checks of a wait, in milliseconds. Each step is
# <pause>:<how long the wait goes on pausing that long>; the last, a bare pause,
# holds for the rest of the wait. The quick checks let the turn end as soon as
# what it waits for is there, and a long wait then costs next to nothing.
POLL_SCHEDULE="${HOOK_POLL_SCHEDULE:-100:1000 1000:5000 5000}"
MAX_WAIT="${HOOK_MAX_WAIT:-120}"            # max seconds to wait for other hooks
# Longest wait for the turn's final reply to reach the transcript. It is there
# within a fraction of a second; the bound only keeps a reply this hook cannot
# match (see is_final_message_in_transcript) from holding the turn end, and is
# how long the hook waits when the payload names no reply at all.
FINAL_MESSAGE_MAX_WAIT="${HOOK_FINAL_MESSAGE_MAX_WAIT:-3}"
# How far apart, in seconds, two hooks of one event can start. A wider window
# catches more hooks Claude Code started late, but only while this hook is still
# waiting on another, and also takes in any hook an event of the last few
# seconds left running, which the turn end would then wait on.
SIBLING_START_WINDOW="${HOOK_SIBLING_START_WINDOW:-1}"
# Seconds between clearing the marker and re-checking for a queued prompt.
# Claude Code fires UserPromptSubmit before its enqueue record reaches the
# transcript, so the re-check waits out that lag.
REQUEUE_RECHECK_DELAY="${HOOK_REQUEUE_RECHECK_DELAY:-0.3}"

# Lock-acquire timeout (seconds) handed to the transcript flush.
# The flush's only potentially-slow step is waiting for the converter lock, so
# this bounds how long the flush can block. The signal handler uses a short
# bound so SIGTERM/SIGINT exit promptly; every other path can afford the normal
# bound (which matches the converter's own default).
FLUSH_LOCK_TIMEOUT_NORMAL="${HOOK_FLUSH_LOCK_TIMEOUT:-30}"
FLUSH_LOCK_TIMEOUT_SIGNAL="${HOOK_FLUSH_LOCK_TIMEOUT_SIGNAL:-2}"

# Session guard: exit early if not a managed session
[ -z "${MAIN_CLAUDE_SESSION_ID:-}" ] && exit 0

# The prefix of the record names this hook writes, which are the only ones it clears.
BACKGROUND_TASK_NAME_PREFIX="task-"

# How many trailing transcript lines are searched for the turn's final reply.
# It is the last assistant record, followed at most by what the faster stop
# hooks of this turn end left behind (or, at a StopFailure, by the start of the
# next turn).
FINAL_MESSAGE_WINDOW_LINES=200

# Drain stdin so we don't block Claude, and read the payload in one pass: the
# fields this hook uses, one per line, then one line per background task the
# payload lists without a terminal status. jq writes each byte of the payload's
# text that @uri escapes as \xHH, so no text can break a line.
HOOK_INPUT=""
if [ "${BASH_VERSINFO[0]}" -ge 5 ]; then
    # -N reads the pipe in blocks, where -d '' reads it a byte at a time; no payload holds this many characters
    IFS= read -r -N 1000000000 HOOK_INPUT 2>/dev/null || true
else
    IFS= read -r -d '' HOOK_INPUT 2>/dev/null || true
fi
PAYLOAD_FIELDS=$(printf '%s' "$HOOK_INPUT" \
    | jq -r --arg task_prefix "$BACKGROUND_TASK_NAME_PREFIX" '
        def record_kind:
            if . == "shell" then "SHELL"
            elif . == "subagent" or . == "teammate" or . == "cloud session" or . == "workflow" then "SUBAGENT"
            elif . == "monitor" then "MONITOR"
            else "OTHER" end;
        def shell_escaped: @uri | split("%") | join("\\x");
        (try (.transcript_path // "" | tostring | shell_escaped) catch ""),
        (try (.hook_event_name // "" | tostring | shell_escaped) catch ""),
        (try (.error // "" | tostring | shell_escaped) catch ""),
        (try (if (.last_assistant_message | type) == "string" and (.last_assistant_message | length) > 0 then "yes" else "" end) catch ""),
        (try (.background_tasks // [] | .[]
            | select((.status // "")
                | . != "completed" and . != "failed" and . != "killed" and . != "cancelled")
            | (.task_id // .id // empty) as $id
            | ((.type // "") | tostring) as $task_type
            | ([$task_prefix + ($id | tostring), ($task_type | record_kind)] | @tsv)
                + "\t" + ($task_type | shell_escaped)) catch empty)' 2>/dev/null) || true

# Move the first line of the payload fields into the named variable, which
# starts out empty; %b turns each \xHH back into its byte. An empty line is
# skipped: macOS's stock bash 3.2 assigns the last printf -v's output, not the
# empty string, when %b prints nothing.
take_payload_field() {
    local field="${PAYLOAD_FIELDS%%$'\n'*}"
    [ -z "$field" ] || printf -v "$1" '%b' "$field"
    case "$PAYLOAD_FIELDS" in
        *$'\n'*) PAYLOAD_FIELDS="${PAYLOAD_FIELDS#*$'\n'}" ;;
        *) PAYLOAD_FIELDS="" ;;
    esac
}
TRANSCRIPT_PATH=""
HOOK_EVENT_NAME=""
HOOK_ERROR_NAME=""
HAS_FINAL_MESSAGE=""
take_payload_field TRANSCRIPT_PATH
take_payload_field HOOK_EVENT_NAME
take_payload_field HOOK_ERROR_NAME
take_payload_field HAS_FINAL_MESSAGE
BACKGROUND_TASK_ENTRIES="$PAYLOAD_FIELDS"

# Read what this hook uses of /proc/<pid>/stat: the process's parent and its
# start time (in clock ticks since boot)
read_process_stat() {
    local line fields
    IFS= read -r line 2>/dev/null < "/proc/$1/stat" || return 1
    # The process name may hold spaces and parentheses, so the fields are counted from its end
    fields="${line##*) }"
    # shellcheck disable=SC2086
    set -- $fields
    STAT_PARENT_PID="${2:-}"
    STAT_START_TICKS="${20:-}"
    [ -n "$STAT_PARENT_PID" ] && [ -n "$STAT_START_TICKS" ]
}

# Find the Claude process this hook runs under, and the direct child of it in
# this hook's ancestry. Claude Code names its own pid for its hooks; a Claude
# that does not is found by its process name.
find_claude_process() {
    local pid=$$ parent_name
    while [ "$pid" -gt 1 ] 2>/dev/null; do
        read_process_stat "$pid" || return 1
        if [ "$STAT_PARENT_PID" = "$pid" ] || [ "$STAT_PARENT_PID" -le 0 ] 2>/dev/null; then
            return 1
        fi
        parent_name=""
        IFS= read -r parent_name 2>/dev/null < "/proc/$STAT_PARENT_PID/comm" || true
        if [ "$STAT_PARENT_PID" = "${CLAUDE_PID:-}" ] || [ "$parent_name" = "claude" ]; then
            CLAUDE_PROCESS_PID="$STAT_PARENT_PID"
            OUR_WRAPPER="$pid"
            OUR_WRAPPER_START_TICKS="$STAT_START_TICKS"
            return 0
        fi
        pid="$STAT_PARENT_PID"
    done
    return 1
}

# Check if a child of the Claude process is a stop hook of this turn end: it
# started when this hook did and has CLAUDE_PROJECT_DIR in its environment
is_stop_hook_of_this_turn_end() {
    local pid=$1 ticks_apart entry
    read_process_stat "$pid" || return 1
    if [ -z "${SIBLING_START_WINDOW_TICKS:-}" ]; then
        SIBLING_START_WINDOW_TICKS=$((SIBLING_START_WINDOW * $(getconf CLK_TCK 2>/dev/null || echo 100)))
    fi
    ticks_apart=$((STAT_START_TICKS - OUR_WRAPPER_START_TICKS))
    [ "${ticks_apart#-}" -le "$SIBLING_START_WINDOW_TICKS" ] || return 1
    while IFS= read -r -d '' entry; do
        case "$entry" in
            CLAUDE_PROJECT_DIR=*)
                STOP_HOOK_START_TICKS="$STAT_START_TICKS"
                return 0
                ;;
        esac
    done 2>/dev/null < "/proc/$pid/environ"
    return 1
}

# Set OTHER_STOP_HOOKS to the other stop hooks of this turn end that are still
# running, each as <pid>:<start ticks> so a reused pid is not taken for one
list_other_stop_hooks() {
    local status_file pid
    OTHER_STOP_HOOKS=""
    for status_file in $(grep -l "^PPid:[[:space:]]*${CLAUDE_PROCESS_PID}\$" /proc/[0-9]*/status 2>/dev/null || true); do
        pid="${status_file#/proc/}"
        pid="${pid%/status}"
        [ "$pid" = "$OUR_WRAPPER" ] && continue
        is_stop_hook_of_this_turn_end "$pid" || continue
        OTHER_STOP_HOOKS="$OTHER_STOP_HOOKS $pid:$STOP_HOOK_START_TICKS"
    done
    OTHER_STOP_HOOKS="${OTHER_STOP_HOOKS# }"
}

# Pause between two checks of a wait, for as long as POLL_SCHEDULE gives a wait
# that has paused for PAUSED_MILLISECONDS so far (a wait sets it to 0 as it
# begins), and never past $1, the second of SECONDS the wait gives up at. The
# shared library's wait starts no process under bash 5; without the library,
# sleep.
PAUSED_MILLISECONDS=0
pause_between_checks() {
    local step pause_milliseconds=0 step_end_milliseconds=0 milliseconds_left=$((($1 - SECONDS) * 1000)) pause_seconds
    for step in $POLL_SCHEDULE; do
        pause_milliseconds="${step%%:*}"
        case "$step" in
            *:*) step_end_milliseconds=$((step_end_milliseconds + ${step#*:})) ;;
            *) break ;;
        esac
        if [ "$PAUSED_MILLISECONDS" -lt "$step_end_milliseconds" ]; then
            break
        fi
    done
    if [ "$pause_milliseconds" -gt "$milliseconds_left" ]; then
        pause_milliseconds="$milliseconds_left"
    fi
    if [ "$pause_milliseconds" -le 0 ]; then
        return 0
    fi
    PAUSED_MILLISECONDS=$((PAUSED_MILLISECONDS + pause_milliseconds))
    if [ $((pause_milliseconds % 1000)) -eq 0 ]; then
        pause_seconds=$((pause_milliseconds / 1000))
    else
        printf -v pause_seconds '%d.%03d' $((pause_milliseconds / 1000)) $((pause_milliseconds % 1000))
    fi
    if command -v mngr_common_transcript_poll_wait >/dev/null 2>&1; then
        mngr_common_transcript_poll_wait "$pause_seconds"
    else
        sleep "$pause_seconds"
    fi
}

# Check whether the transcript already holds the turn's final reply
# The payload reports it as Claude Code computes it: the last assistant record's
# text blocks joined by newlines, trimmed. At a Stop the reply must also come
# after the turn's last prompt or tool result, or an earlier turn's reply with
# the same text would pass for it; the feedback of a stop hook that blocked
# (an isMeta record) may follow it. A StopFailure does not hold the queue back,
# so there the next turn's prompt may already follow the reply.
is_final_message_in_transcript() {
    tail -n "$FINAL_MESSAGE_WINDOW_LINES" "$TRANSCRIPT_PATH" 2>/dev/null \
        | grep -E '"type": *"(assistant|user)"' 2>/dev/null \
        | jq -R -s -e --arg event "$HOOK_EVENT_NAME" --rawfile payload /dev/fd/3 '
            ($payload | fromjson | .last_assistant_message) as $final
            | [split("\n")[] | fromjson? | select(type == "object" and .isSidechain != true)
                | select(.type == "assistant" or ($event != "StopFailure" and .type == "user" and .isMeta != true))]
            | last
            | .type == "assistant"
                and ([.message.content[]? | select(type == "object" and .type == "text") | .text | strings] | join("\n")
                    | sub("^\\s+"; "") | sub("\\s+$"; "")
                    | . == $final)' >/dev/null 2>&1 3<<< "$HOOK_INPUT"
}

# Wait for the turn's final reply to reach the transcript
# Claude Code starts its stop hooks before it has written that record, and the
# flush hands the transcript on as complete: run ahead of the record, it would
# leave the agent marked idle with the reply still missing from the common
# transcript. A payload that names no reply, or no transcript to look in, gives
# the hook nothing to check for, so it waits the whole bound.
wait_for_final_message() {
    local deadline
    if [ -z "$HAS_FINAL_MESSAGE" ] || [ -z "$TRANSCRIPT_PATH" ] || [ ! -r "$TRANSCRIPT_PATH" ]; then
        if [ "$FINAL_MESSAGE_MAX_WAIT" != 0 ]; then
            echo "wait_for_stop_hook: no final reply to look for in the transcript, waiting ${FINAL_MESSAGE_MAX_WAIT}s for the turn's last record"
            sleep "$FINAL_MESSAGE_MAX_WAIT"
        fi
        return 0
    fi
    deadline=$((SECONDS + FINAL_MESSAGE_MAX_WAIT))
    PAUSED_MILLISECONDS=0
    until is_final_message_in_transcript; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "wait_for_stop_hook: the final reply did not reach the transcript within ${FINAL_MESSAGE_MAX_WAIT}s, continuing" >&2
            return 0
        fi
        pause_between_checks "$deadline"
    done
}

# Wait for the other stop hooks of this turn end to exit
# The hooks are listed again once those seen have exited, so one Claude Code
# started late is waited for too.
wait_for_other_stop_hooks() {
    local deadline=$((SECONDS + MAX_WAIT)) is_any_found=false is_any_running stop_hook
    PAUSED_MILLISECONDS=0
    while true; do
        list_other_stop_hooks
        if [ -z "$OTHER_STOP_HOOKS" ]; then
            if [ "$is_any_found" = true ]; then
                echo "wait_for_stop_hook: all other stop hooks have finished"
            else
                echo "wait_for_stop_hook: no other stop hooks found"
            fi
            return 0
        fi
        if [ "$is_any_found" = false ]; then
            echo "wait_for_stop_hook: waiting for stop hooks: $OTHER_STOP_HOOKS (max ${MAX_WAIT}s)"
        fi
        is_any_found=true
        while true; do
            is_any_running=false
            for stop_hook in $OTHER_STOP_HOOKS; do
                if read_process_stat "${stop_hook%%:*}" && [ "$STAT_START_TICKS" = "${stop_hook##*:}" ]; then
                    is_any_running=true
                    break
                fi
            done
            [ "$is_any_running" = true ] || break
            if [ "$SECONDS" -ge "$deadline" ]; then
                echo "wait_for_stop_hook: timed out after ${MAX_WAIT}s waiting for hooks, marking inactive" >&2
                return 0
            fi
            pause_between_checks "$deadline"
        done
    done
}

# Report what keeps the agent working past this turn end ("queued", "blocked" or
# nothing) and, on a second line, how many stop hook blocks the transcript records
#
# A queued prompt is about to start the next turn
# Claude Code fires UserPromptSubmit -- which touches the `active` marker -- when
# a prompt is ENQUEUED (mid-turn, or while this hook runs), but dequeues it into
# a new turn only after the Stop hooks finish, and no hook fires then. Clearing
# the marker would leave that whole turn reporting WAITING. A prompt is still
# queued when the latest queue-operation or stop_hook_summary record in the
# session transcript is an enqueue: a prompt injected into the running turn is
# followed by a remove, and one stranded by an earlier turn by its summary.
# A background task's completion notification is enqueued the same way, so
# its turn keeps the marker too.
# A queued slash command is skipped: it fires no UserPromptSubmit when queued,
# and either runs locally (/clear, /compact) or fires one when it is dequeued.
# StopFailure hooks do not hold the queue back -- Claude Code dequeues the next
# prompt as soon as they start -- so there the queue is read as it stood when
# the turn failed: up to the timestamp of the API-error record that ended it.
# The cutoff is by timestamp, not file position, because that dequeue is
# written ahead of the older API-error record.
#
# Another stop hook blocked the turn end
# A stop hook that exits 2 sends Claude back to work on its feedback, and no hook
# fires when that continuation starts, so clearing the marker would leave the
# whole continuation reporting WAITING. Claude Code writes the block's feedback
# (an isMeta user record whose content starts "Stop hook feedback:") as soon as
# that hook exits, while the other stop hooks are still running, and the turn's
# stop_hook_summary only once they have all finished. So the turn end was
# blocked when the latest of those records is a feedback record. A StopFailure
# turn end is never blocked.
read_turn_continuation() {
    if [ -z "$TRANSCRIPT_PATH" ] || [ ! -r "$TRANSCRIPT_PATH" ]; then
        return 0
    fi
    grep -E '"(queue-operation|stop_hook_summary)"|"isApiErrorMessage": *true|Stop hook feedback:' "$TRANSCRIPT_PATH" 2>/dev/null \
        | jq -R -s -r --arg event "$HOOK_EVENT_NAME" '
            def is_block_feedback:
                .type == "user" and .isMeta == true and ((.message.content // "") | tostring | startswith("Stop hook feedback:"));
            [split("\n")[] | fromjson? | select(type == "object")] as $records
            | (if $event == "StopFailure" then [$records[] | select(.isApiErrorMessage == true) | .timestamp // empty] | last else null end) as $cutoff
            | ([$records[]
                | select($cutoff == null or (.timestamp // "") <= $cutoff)
                | if .type == "queue-operation" then
                    if .operation == "enqueue" and ((.content // "") | tostring | startswith("/")) then empty else .operation end
                  elif .subtype == "stop_hook_summary" then "turn-end"
                  else empty end]
                | last // "") as $latest_queue_record
            | ([$records[]
                | if .subtype == "stop_hook_summary" then "turn-end"
                  elif is_block_feedback then "blocked"
                  else empty end]
                | last // "") as $latest_block_record
            | (if $latest_queue_record == "enqueue" then "queued"
               elif $event != "StopFailure" and $latest_block_record == "blocked" then "blocked"
               else "" end),
              ([$records[] | select(is_block_feedback)] | length)' 2>/dev/null || true
}

# Rewrite this hook's records: one per background task the Stop payload lists without a terminal status.
write_background_task_records() {
    local record_name record_kind record_native_type_escaped record_native_type record_dir record_file
    command -v mngr_background_task_write >/dev/null 2>&1 || return 0
    # Cleared only when there is a record to clear, which most turn ends have none of
    record_dir=$(mngr_background_task_dir)
    [ -n "$record_dir" ] || return 0
    for record_file in "$record_dir/$BACKGROUND_TASK_NAME_PREFIX"*; do
        if [ -e "$record_file" ]; then
            mngr_background_task_clear "$BACKGROUND_TASK_NAME_PREFIX"
            break
        fi
    done
    [ -n "$BACKGROUND_TASK_ENTRIES" ] || return 0
    while IFS=$'\t' read -r record_name record_kind record_native_type_escaped; do
        [ -n "$record_name" ] || continue
        # jq wrote each byte @uri escapes as \xHH; %b turns the type back into the raw text the writer takes.
        record_native_type=""
        [ -z "$record_native_type_escaped" ] || printf -v record_native_type '%b' "$record_native_type_escaped"
        mngr_background_task_write "$record_name" "$record_kind" "$record_native_type"
    done <<< "$BACKGROUND_TASK_ENTRIES"
}

# Whether the agent keeps working past this turn end: a queued prompt starts the
# next turn, or (except on an interrupt, $1 non-empty) another stop hook blocked it
# Sets STOP_HOOK_BLOCKS_SEEN to the number of blocks the transcript recorded when it was read,
# or to nothing when it could not be read.
STOP_HOOK_BLOCKS_SEEN=""
is_turn_continuing() {
    local reading continuation
    reading=$(read_turn_continuation)
    continuation="${reading%%$'\n'*}"
    STOP_HOOK_BLOCKS_SEEN=""
    case "$reading" in
        *$'\n'*[!0-9]*) ;;
        *$'\n'?*) STOP_HOOK_BLOCKS_SEEN="${reading#*$'\n'}" ;;
    esac
    [ "$continuation" = "queued" ] && return 0
    [ -z "${1:-}" ] && [ "$continuation" = "blocked" ]
}

# Leave, for the transcript streamer, how many stop hook blocks this hook had
# seen in which session file when it marked the agent idle. A stop hook this
# one did not wait for can still block the turn end after that, and no hook
# fires when Claude goes back to work: the streamer restores the marker when
# the session file records a block this count does not cover (see the stop
# hook block heal in stream_transcript.sh). With no count, an earlier turn end's
# is removed: held against this turn end, it would restore the marker of an idle agent.
write_stop_hook_blocks_seen() {
    if [ -z "$TRANSCRIPT_PATH" ] || [ -z "$STOP_HOOK_BLOCKS_SEEN" ]; then
        if [ -e "$MNGR_AGENT_STATE_DIR/stop_hook_blocks_seen" ]; then
            rm -f "$MNGR_AGENT_STATE_DIR/stop_hook_blocks_seen"
        fi
        return 0
    fi
    printf '%s\n%s\n' "$STOP_HOOK_BLOCKS_SEEN" "${TRANSCRIPT_PATH##*/}" > "$MNGR_AGENT_STATE_DIR/stop_hook_blocks_seen"
}

# Record how this turn ended: FAILED with the payload's error name on a StopFailure, else COMPLETED.
write_turn_end() {
    command -v mngr_turn_end_write >/dev/null 2>&1 || return 0
    if [ "$HOOK_EVENT_NAME" = "StopFailure" ]; then
        mngr_turn_end_write FAILED "$HOOK_ERROR_NAME"
    else
        mngr_turn_end_write COMPLETED
    fi
}

# Print the current UTC time as the marker files and activity events record it
print_utc_timestamp() {
    if [ "${BASH_VERSINFO[0]}" -ge 5 ]; then
        TZ=UTC printf '%(%Y-%m-%dT%H:%M:%S)T.000000000Z\n' -1
    else
        date -u +"%Y-%m-%dT%H:%M:%S.000000000Z"
    fi
}

print_event_id() {
    if [ -n "${SRANDOM:-}" ]; then
        printf 'evt-%08x%08x%08x%08x\n' "$SRANDOM" "$SRANDOM" "$SRANDOM" "$SRANDOM"
    else
        echo "evt-$(head -c 16 /dev/urandom | xxd -p)"
    fi
}

# Mark agent as inactive and emit activity event, or leave it active when a
# queued prompt is about to start the next turn or another stop hook blocked it
# $1 (optional): reason for marking inactive (e.g. "signal:SIGTERM")
# $2 (optional): lock-acquire timeout (seconds) for the transcript flush
#                (default FLUSH_LOCK_TIMEOUT_NORMAL)
mark_inactive() {
    local reason="${1:-}"
    local flush_lock_timeout="${2:-$FLUSH_LOCK_TIMEOUT_NORMAL}"
    # Guarded, like the flush below: this runs ahead of the marker clear, so under
    # `set -e` any failure writing the records would strand the turn-end signal --
    # leaving the agent reading RUNNING forever rather than merely without records.
    write_background_task_records || true
    # Flush the transcript pipeline before clearing the marker (see the comment
    # above the lib source below). The main path has flushed already, while the
    # other stop hooks ran; this flush is for the SIGTERM/SIGINT handler, when a
    # signal arrives before that one has finished.
    # The lock-acquire timeout bounds how long the flush can block; the signal
    # handler passes a short value so interrupts exit promptly.
    flush_transcript_once "$flush_lock_timeout"
    if [ -e "$MNGR_AGENT_STATE_DIR/permissions_waiting" ]; then
        rm -f "$MNGR_AGENT_STATE_DIR/permissions_waiting"
    fi
    if is_turn_continuing "$reason"; then
        echo "wait_for_stop_hook: a queued prompt or a blocking stop hook continues the turn, leaving the agent active"
        return 0
    fi
    write_turn_end || true
    write_stop_hook_blocks_seen || true
    rm -f "$MNGR_AGENT_STATE_DIR/active"
    # A prompt submitted just before the clear had its marker removed by it, and
    # its enqueue record may not have reached the transcript yet (nor a block's
    # feedback, for a hook that exited just before the check), so re-check once
    # that lag has passed and restore the marker
    sleep "$REQUEUE_RECHECK_DELAY"
    if is_turn_continuing "$reason"; then
        touch "$MNGR_AGENT_STATE_DIR/active"
        rm -f "$MNGR_AGENT_STATE_DIR/turn_end" "$MNGR_AGENT_STATE_DIR/stop_hook_blocks_seen"
        return 0
    fi
    write_stop_hook_blocks_seen || true
    print_utc_timestamp > "$MNGR_AGENT_STATE_DIR/idle_since"
    if [ ! -d "$MNGR_HOST_DIR/events/mngr/activity" ]; then
        mkdir -p "$MNGR_HOST_DIR/events/mngr/activity"
    fi
    local extra=""
    if [ -n "$reason" ]; then
        extra=', "reason": "'"$reason"'"'
    fi
    echo '{"source": "mngr/activity", "type": "activity", "event_id": "'"$(print_event_id)"'", "timestamp": "'"$(print_utc_timestamp)"'"'"$extra"'}' \
        >> "$MNGR_HOST_DIR/events/mngr/activity/events.jsonl"
}

# Post-completion: upload autofix issues to Modal volume (best-effort)
# Uploads only the issue file of the commit the orchestrator passed, $1 (autofix
# writes one file per commit at .reviewer/outputs/autofix/issues/{hash}.jsonl).
# That is the commit its success marker names, which is no longer HEAD when the
# marker was written after an earlier turn end's check for it; a marker that
# names none stands for HEAD. Files from other commits are ignored so that each
# commit's upload contains exactly its own issues.
upload_autofix_issues() {
    local commit="${1:-}"
    case "$commit" in
        '' | *[!0-9a-f]*) commit=$(git rev-parse HEAD 2>/dev/null) || return 0 ;;
    esac
    [ -n "$commit" ] || return 0

    local issues_file=".reviewer/outputs/autofix/issues/${commit}.jsonl"
    if [ ! -s "$issues_file" ]; then
        return
    fi

    local nested_path="${commit:0:4}/${commit:4:4}/${commit:8:4}/${commit:12:4}/${commit:16}"
    local volume_name="code-review-json"
    local volume_mount="/code_reviews"

    # Method 1: Copy to mounted volume + sync (Modal sandbox)
    local mount_dir="${volume_mount}/${nested_path}"
    if mkdir -p "${mount_dir}" 2>/dev/null && cp "$issues_file" "${mount_dir}/autofix.json" 2>/dev/null; then
        sync "${volume_mount}" 2>/dev/null || true
    fi

    # Method 2: Upload via modal CLI (local machine with Modal credentials)
    uv run modal volume put "${volume_name}" "$issues_file" "/${nested_path}/autofix.json" --force 2>/dev/null || true
}

# Source the shared common-transcript helpers (provides the flush)
# The raw streamer (1s poll) and common-transcript converter (5s poll) lag
# behind Claude's session JSONL. mark_inactive clears the `active` marker, which
# is the turn-end signal `mngr wait --state WAITING` reads -- and consumers that
# harvest the final assistant message from the common transcript on that signal
# (e.g. Catalyst's mngr_runner) would otherwise race the converter.
# mngr_common_transcript_flush (defined in the shared lib) forces one synchronous
# pass of each converter, in pipeline order, so the common transcript reflects
# the final message before the marker is cleared (see the shared library header).
# Every turn-end path runs it once (see flush_transcript_once). Sourced
# defensively: the lib is provisioned by Host._ensure_shared_shell_libs, but a
# missing lib must never strand the turn-end signal.
if [ -n "${MNGR_AGENT_STATE_DIR:-}" ] && [ -r "$MNGR_AGENT_STATE_DIR/commands/mngr_common_transcript_lib.sh" ]; then
    # shellcheck source=../../../mngr/imbue/mngr/resources/mngr_common_transcript_lib.sh
    source "$MNGR_AGENT_STATE_DIR/commands/mngr_common_transcript_lib.sh"
fi

# The background task record writers. Sourced defensively, like the lib above: an
# agent provisioned before this one existed writes no records and still reaches the
# end of its turn.
if [ -n "${MNGR_AGENT_STATE_DIR:-}" ] && [ -r "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh" ]; then
    # shellcheck source=../../../mngr/imbue/mngr/resources/mngr_background_task_lib.sh
    source "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh"
fi

# Flush the transcript pipeline, unless this run already has. Best-effort and
# guarded so a missing lib or flush failure can never strand the turn-end signal.
IS_TRANSCRIPT_FLUSHED=false
flush_transcript_once() {
    if [ "$IS_TRANSCRIPT_FLUSHED" = true ]; then
        return 0
    fi
    if command -v mngr_common_transcript_flush >/dev/null 2>&1; then
        mngr_common_transcript_flush "$1"
    fi
    # Set once the flush has run to its end, so the handler of a signal that cut it short flushes again
    IS_TRANSCRIPT_FLUSHED=true
}

# Post-completion actions (run after all other stop hooks finish). Best-effort: a
# failure here must never keep the agent from being marked inactive.
run_post_completion() {
    # Only run post-completion if the orchestrator succeeded.
    # The code-guardian orchestrator writes .reviewer/outputs/orchestrator_success
    # on success with the commit hash, at the project root: Claude runs this hook
    # wherever the agent last cd'd to, so the check runs from the root too.
    if [ -f "${CLAUDE_PROJECT_DIR:-.}/.reviewer/outputs/orchestrator_success" ]; then
        (
            cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0
            passed_commit=""
            IFS= read -r passed_commit 2>/dev/null < ".reviewer/outputs/orchestrator_success" || true
            upload_autofix_issues "$passed_commit"
            rm -f ".reviewer/outputs/orchestrator_success"
        )
    fi

    # Always notify the user (regardless of success/failure)
    if command -v notify_user >/dev/null 2>&1; then
        notify_user 2>/dev/null || true
    fi
}

# Signal handler: mark inactive and exit on SIGTERM/SIGINT
on_signal() {
    local sig="$1"
    echo "wait_for_stop_hook: received SIG${sig}, marking inactive" >&2
    mark_inactive "signal:SIG${sig}" "$FLUSH_LOCK_TIMEOUT_SIGNAL"
    exit 0
}

trap 'on_signal TERM' TERM
trap 'on_signal INT' INT

# Main

# The reply is all the flush waits for, so it runs while the other stop hooks do
wait_for_final_message
flush_transcript_once "$FLUSH_LOCK_TIMEOUT_NORMAL"

if ! find_claude_process; then
    echo "wait_for_stop_hook: could not find Claude ancestor process (no /proc?), marking inactive without waiting for other stop hooks" >&2
    mark_inactive
    exit 0
fi

echo "wait_for_stop_hook: Claude PID=$CLAUDE_PROCESS_PID, our wrapper=$OUR_WRAPPER"

wait_for_other_stop_hooks
run_post_completion || true
mark_inactive
exit 0
