#!/usr/bin/env bash
# Background tasks supervisor for codex agents.
#
# Runs continuously while the agent's tmux session is alive, supervising:
#   1. Raw transcript streaming: stream_transcript.sh tails the active codex
#      rollout JSONL (path recorded by record_session_pointers.sh in
#      codex_transcript_path) into
#      $MNGR_AGENT_STATE_DIR/logs/codex_transcript/events.jsonl.
#   2. Common transcript conversion (optional): common_transcript.sh converts
#      the raw stream into the agent-agnostic common format at
#      $MNGR_AGENT_STATE_DIR/events/codex/common_transcript/events.jsonl.
#      Only launched if the script is present in commands/ (provision() writes
#      it when emit_common_transcript=True).
#   3. Background task records and session_title: each pass while a turn is open, on the pass
#      after one closes or a turn's end is recorded, and while any record remains,
#      record_background_tasks.py rewrites
#      $MNGR_AGENT_STATE_DIR/background_tasks/task-* and the session title file from what
#      codex's app-server lists, and each new outcome is logged.
#   4. Activity tracking: every pass, while a turn is open (the `active` marker)
#      or a background task record is recent, it writes
#      $MNGR_AGENT_STATE_DIR/activity/agent, whose mtime the host's idle watcher
#      and `mngr list` read.
#
# At start it removes the `active` and `permissions_waiting` markers and the
# task-* records a previous codex process left behind, and exports the launch time
# to stream_transcript.sh as MNGR_CODEX_LAUNCHED_AT.
#
# Restart dead children, clean them up on exit, and dedup via pidfile so
# concurrent re-runs (e.g. agent restart) don't pile up watchers racing on the
# same offset files and output file.
#
# Usage: codex_background_tasks.sh <tmux_session_name>
#
# Environment:
#   MNGR_AGENT_STATE_DIR  - the agent's state directory (contains commands/)
#   MNGR_AGENT_ID         - the agent's id; keys the pidfile, since the session
#                           name argument can name another agent's session after
#                           a rename (falls back to the session name when unset)
#   TMUX_PANE             - set by tmux in the agent's pane; identifies the session

set -euo pipefail

SESSION_NAME="${1:-}"

if [ -z "$SESSION_NAME" ]; then
    echo "Usage: codex_background_tasks.sh <tmux_session_name>" >&2
    exit 1
fi

# shellcheck source=/dev/null
[ -f "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh" ] \
    && source "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh"

rm -f "$MNGR_AGENT_STATE_DIR/active" "$MNGR_AGENT_STATE_DIR/permissions_waiting"
if command -v mngr_background_task_clear >/dev/null 2>&1; then
    mngr_background_task_clear task-
fi
MNGR_CODEX_LAUNCHED_AT=$(date +%s)
export MNGR_CODEX_LAUNCHED_AT

_MNGR_CODEX_LOCK="/tmp/mngr_codex_${MNGR_AGENT_ID:-$SESSION_NAME}.pid"

if [ -f "$_MNGR_CODEX_LOCK" ] && kill -0 "$(cat "$_MNGR_CODEX_LOCK" 2>/dev/null)" 2>/dev/null; then
    exit 0
fi

echo $$ > "$_MNGR_CODEX_LOCK"

mkdir -p "$MNGR_AGENT_STATE_DIR/activity" "$MNGR_AGENT_STATE_DIR/events"

_MNGR_LOG_TYPE="codex_background_tasks"
_MNGR_LOG_SOURCE="logs/codex_background_tasks"
_MNGR_LOG_FILE="$MNGR_AGENT_STATE_DIR/events/logs/codex_background_tasks/events.jsonl"
# shellcheck source=mngr_log.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_log.sh"

# Liveness is keyed on the tmux session id rather than its name: renaming an agent
# renames its session but leaves the id unchanged. The pane this supervisor runs in
# ($TMUX_PANE) is the agent's own pane, so it identifies the session without trusting
# the name argument; the exact-match (`=`) name lookup covers a launch from outside that
# pane. An empty id means the session is already gone.
SESSION_ID=""
if [ -n "${TMUX_PANE:-}" ]; then
    SESSION_ID=$(tmux display-message -p -t "$TMUX_PANE" '#{session_id}' 2>/dev/null || true)
fi
if [ -z "$SESSION_ID" ]; then
    SESSION_ID=$(tmux display-message -p -t "=$SESSION_NAME:" '#{session_id}' 2>/dev/null || true)
fi

STREAM_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/stream_transcript.sh"
COMMON_TRANSCRIPT_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/common_transcript.sh"
# Usage writer (optional): emits cost_snapshot events from token_count rollout
# items. Only launched if present in commands/ -- mngr_codex_usage installs it,
# so usage events are written only when their reader is installed.
USAGE_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/codex_usage.sh"
RECORD_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/record_background_tasks.py"
_LAST_RECORD_OUTCOME=""
# Whether the previous cycle saw a turn open; true at launch, so the first cycle records.
_IS_TURN_OPEN_LAST_CYCLE=true
# The turn_end record the previous cycle read; the streamer rewrites it at every turn's end.
_LAST_TURN_END=""
_STREAM_PID=""
_COMMON_TRANSCRIPT_PID=""
_USAGE_PID=""

# Start a child if its (readable) script exists and it is not already running.
# Gate on -f, NOT -x: this supervisor is launched first by assemble_command, so it can
# race the PARALLEL provisioning write that sets the scripts' executable bit -- and since
# every child is launched via `bash "$SCRIPT"` (which needs only a readable file), gating
# on -x would skip the child at startup, leave its PID empty, and mean the restart check
# never relaunches it (the transcript would then stay empty forever). Called both at
# startup and every supervise cycle, so a child that could not start yet (or died) is
# (re)launched as soon as its script is present. Three near-identical functions rather
# than one nameref helper, to stay portable to the macOS system bash (3.2, no `local -n`).
_start_stream_if_needed() {
    if [ -n "$_STREAM_PID" ] && kill -0 "$_STREAM_PID" 2>/dev/null; then return; fi
    if [ -f "$STREAM_SCRIPT" ]; then
        bash "$STREAM_SCRIPT" &
        _STREAM_PID=$!
        log_info "Started raw transcript streaming (PID: $_STREAM_PID)"
    fi
}
_start_common_if_needed() {
    if [ -n "$_COMMON_TRANSCRIPT_PID" ] && kill -0 "$_COMMON_TRANSCRIPT_PID" 2>/dev/null; then return; fi
    if [ -f "$COMMON_TRANSCRIPT_SCRIPT" ]; then
        bash "$COMMON_TRANSCRIPT_SCRIPT" &
        _COMMON_TRANSCRIPT_PID=$!
        log_info "Started common transcript converter (PID: $_COMMON_TRANSCRIPT_PID)"
    fi
}
_start_usage_if_needed() {
    if [ -n "$_USAGE_PID" ] && kill -0 "$_USAGE_PID" 2>/dev/null; then return; fi
    if [ -f "$USAGE_SCRIPT" ]; then
        bash "$USAGE_SCRIPT" &
        _USAGE_PID=$!
        log_info "Started usage writer (PID: $_USAGE_PID)"
    fi
}

# Rewrite the background task records and the session_title from codex's app-server, logging the outcome when it changes.
_record_background_tasks() {
    local outcome
    if [ ! -f "$RECORD_SCRIPT" ] || ! command -v python3 >/dev/null 2>&1; then return 0; fi
    outcome=$(python3 "$RECORD_SCRIPT" 2>&1) || :
    if [ "$outcome" != "$_LAST_RECORD_OUTCOME" ]; then
        log_info "Background task records: $outcome"
        _LAST_RECORD_OUTCOME="$outcome"
    fi
}

# Whether this cycle should ask the app-server for background work: while a turn
# is open, on the cycle after one closes or a turn's end is recorded (a failed
# turn runs no Stop hook to record what it left running, and a short one can open
# and close between two cycles), and while a record remains to refresh or drop.
# Otherwise codex has no work left running that a pass could find, and an idle
# agent skips the python start and the app-server round trip.
_is_record_pass_needed() {
    local is_turn_open=false is_turn_open_last_cycle="$_IS_TURN_OPEN_LAST_CYCLE" last_turn_end="$_LAST_TURN_END" record
    if [ -e "$MNGR_AGENT_STATE_DIR/active" ]; then
        is_turn_open=true
    fi
    _IS_TURN_OPEN_LAST_CYCLE="$is_turn_open"
    _LAST_TURN_END=""
    if [ -f "$MNGR_AGENT_STATE_DIR/turn_end" ]; then
        IFS= read -r _LAST_TURN_END < "$MNGR_AGENT_STATE_DIR/turn_end" || :
    fi
    if [ "$is_turn_open" = true ] || [ "$is_turn_open_last_cycle" = true ] || [ "$_LAST_TURN_END" != "$last_turn_end" ]; then
        return 0
    fi
    for record in "$MNGR_AGENT_STATE_DIR/background_tasks/task-"*; do
        if [ -e "$record" ]; then
            return 0
        fi
    done
    return 1
}

_start_stream_if_needed
_start_common_if_needed
_start_usage_if_needed

_cleanup() {
    if [ -n "$_STREAM_PID" ] && kill -0 "$_STREAM_PID" 2>/dev/null; then
        kill "$_STREAM_PID" 2>/dev/null
        wait "$_STREAM_PID" 2>/dev/null || true
    fi
    if [ -n "$_COMMON_TRANSCRIPT_PID" ] && kill -0 "$_COMMON_TRANSCRIPT_PID" 2>/dev/null; then
        kill "$_COMMON_TRANSCRIPT_PID" 2>/dev/null
        wait "$_COMMON_TRANSCRIPT_PID" 2>/dev/null || true
    fi
    if [ -n "$_USAGE_PID" ] && kill -0 "$_USAGE_PID" 2>/dev/null; then
        kill "$_USAGE_PID" 2>/dev/null
        wait "$_USAGE_PID" 2>/dev/null || true
    fi
    rm -f "$_MNGR_CODEX_LOCK"
}
trap _cleanup EXIT

log_info "Background tasks started for session $SESSION_NAME"

while [ -n "$SESSION_ID" ] && tmux has-session -t "$SESSION_ID" 2>/dev/null; do
    # (Re)start any child that isn't running -- whether it died or could not start at boot
    # (its script's executable bit had not landed yet). Idempotent: a live child is left alone.
    _start_stream_if_needed
    _start_common_if_needed
    _start_usage_if_needed
    if _is_record_pass_needed; then
        _record_background_tasks
    fi
    # Work left running past a turn counts as working too, so the idle watcher does not stop the host under it.
    if [ -f "$MNGR_AGENT_STATE_DIR/active" ] \
        || { command -v mngr_background_task_any_recent >/dev/null 2>&1 && mngr_background_task_any_recent; }; then
        printf '{"time": %d, "source": "activity_updater"}' \
            "$(($(date +%s) * 1000))" > "$MNGR_AGENT_STATE_DIR/activity/agent"
    fi
    sleep 5
done

log_info "Background tasks finished for session $SESSION_NAME (session ended)"
