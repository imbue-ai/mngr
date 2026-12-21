#!/usr/bin/env bash
# Background tasks supervisor for antigravity agents.
#
# Runs continuously while the agent's tmux session is alive, supervising:
#   1. Raw transcript streaming: stream_transcript.sh tails agy's per-
#      conversation JSONL transcripts (filtered to conversation IDs that
#      this agent worked on, discovered from the per-agent conversation-ids
#      file the PreInvocation capture hook maintains -- see
#      capture_conversation_id.sh) into
#      $MNGR_AGENT_STATE_DIR/logs/antigravity_transcript/events.jsonl.
#   2. Common transcript conversion (optional): common_transcript.sh
#      converts the raw stream into the agent-agnostic common format at
#      $MNGR_AGENT_STATE_DIR/events/antigravity/common_transcript/events.jsonl.
#      Only launched if the script is present in commands/ (provision()
#      writes it when emit_common_transcript=True).
#   3. Usage writing (optional): antigravity_usage.sh, which
#      imbue-mngr-antigravity-usage installs, started every pass in which
#      its script is present and it is not running.
#   4. Activity tracking: every pass, while a turn is open (the `active`
#      marker statusline.sh keeps) or a background task record is recent, it
#      writes $MNGR_AGENT_STATE_DIR/activity/agent, whose mtime the host's
#      idle watcher and `mngr list` read.
#
# Restart dead children, clean them up on exit, and dedup via pidfile so
# concurrent re-runs (e.g. agent restart) don't pile up watchers racing
# on the same offset files and output file. Mirrors the structure of
# mngr_claude's claude_background_tasks.sh.
#
# Usage: antigravity_background_tasks.sh <tmux_session_name>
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
    echo "Usage: antigravity_background_tasks.sh <tmux_session_name>" >&2
    exit 1
fi

_MNGR_ANTIGRAVITY_LOCK="/tmp/mngr_antigravity_${MNGR_AGENT_ID:-$SESSION_NAME}.pid"

if [ -f "$_MNGR_ANTIGRAVITY_LOCK" ] && kill -0 "$(cat "$_MNGR_ANTIGRAVITY_LOCK" 2>/dev/null)" 2>/dev/null; then
    exit 0
fi

echo $$ > "$_MNGR_ANTIGRAVITY_LOCK"

mkdir -p "$MNGR_AGENT_STATE_DIR/activity" "$MNGR_AGENT_STATE_DIR/events"

_MNGR_LOG_TYPE="antigravity_background_tasks"
_MNGR_LOG_SOURCE="logs/antigravity_background_tasks"
_MNGR_LOG_FILE="$MNGR_AGENT_STATE_DIR/events/logs/antigravity_background_tasks/events.jsonl"
# shellcheck source=mngr_log.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_log.sh"
# shellcheck source=/dev/null
[ -f "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh" ] \
    && source "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh"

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
_STREAM_PID=""
if [ -x "$STREAM_SCRIPT" ]; then
    bash "$STREAM_SCRIPT" &
    _STREAM_PID=$!
    log_info "Started raw transcript streaming (PID: $_STREAM_PID)"
fi

COMMON_TRANSCRIPT_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/common_transcript.sh"
_COMMON_TRANSCRIPT_PID=""
if [ -x "$COMMON_TRANSCRIPT_SCRIPT" ]; then
    bash "$COMMON_TRANSCRIPT_SCRIPT" &
    _COMMON_TRANSCRIPT_PID=$!
    log_info "Started common transcript converter (PID: $_COMMON_TRANSCRIPT_PID)"
fi

USAGE_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/antigravity_usage.sh"
_USAGE_PID=""

_start_usage_if_needed() {
    if [ -n "$_USAGE_PID" ] && kill -0 "$_USAGE_PID" 2>/dev/null; then return; fi
    if [ -f "$USAGE_SCRIPT" ]; then
        bash "$USAGE_SCRIPT" &
        _USAGE_PID=$!
        log_info "Started usage writer (PID: $_USAGE_PID)"
    fi
}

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
    rm -f "$_MNGR_ANTIGRAVITY_LOCK"
}
trap _cleanup EXIT

log_info "Background tasks started for session $SESSION_NAME"

while [ -n "$SESSION_ID" ] && tmux has-session -t "$SESSION_ID" 2>/dev/null; do
    # Work left running past a turn counts as working too, so the idle watcher does not stop the host under it.
    if [ -f "$MNGR_AGENT_STATE_DIR/active" ] \
        || { command -v mngr_background_task_any_recent >/dev/null 2>&1 && mngr_background_task_any_recent; }; then
        printf '{"time": %d, "source": "activity_updater"}' \
            "$(($(date +%s) * 1000))" > "$MNGR_AGENT_STATE_DIR/activity/agent"
    fi

    if [ -n "$_STREAM_PID" ] && ! kill -0 "$_STREAM_PID" 2>/dev/null; then
        log_warn "Raw transcript streamer died, restarting"
        if [ -x "$STREAM_SCRIPT" ]; then
            bash "$STREAM_SCRIPT" &
            _STREAM_PID=$!
            log_info "Restarted raw transcript streamer (PID: $_STREAM_PID)"
        fi
    fi

    if [ -n "$_COMMON_TRANSCRIPT_PID" ] && ! kill -0 "$_COMMON_TRANSCRIPT_PID" 2>/dev/null; then
        log_warn "Common transcript converter died, restarting"
        if [ -x "$COMMON_TRANSCRIPT_SCRIPT" ]; then
            bash "$COMMON_TRANSCRIPT_SCRIPT" &
            _COMMON_TRANSCRIPT_PID=$!
            log_info "Restarted common transcript converter (PID: $_COMMON_TRANSCRIPT_PID)"
        fi
    fi

    _start_usage_if_needed

    sleep 15
done

log_info "Background tasks finished for session $SESSION_NAME (session ended)"
