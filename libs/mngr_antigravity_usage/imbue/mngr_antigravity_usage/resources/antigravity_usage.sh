#!/usr/bin/env bash
# Usage writer for antigravity agents: while the agent's state directory exists, checks every POLL_INTERVAL seconds
# and runs antigravity_usage_emit.py, installed beside this script, when the raw transcript or agy's recorded quota
# windows changed since the last pass, logging what a pass writes to stderr.
#
# Usage: antigravity_usage.sh [--single-pass | --record-baseline]
#   --single-pass      run one pass, with its stderr and exit status
#   --record-baseline  record the time the agent counts usage from, unless one is recorded
#
# Environment:
#   MNGR_AGENT_STATE_DIR  - agent state directory (contains commands/, logs/, events/, plugin/antigravity/)

set -euo pipefail

AGENT_DATA_DIR="${MNGR_AGENT_STATE_DIR:?MNGR_AGENT_STATE_DIR must be set}"
EMITTER="$(dirname "${BASH_SOURCE[0]}")/antigravity_usage_emit.py"
TRANSCRIPT_FILE="$AGENT_DATA_DIR/logs/antigravity_transcript/events.jsonl"
QUOTA_FILE="$AGENT_DATA_DIR/antigravity_quota.json"
PLUGIN_DIR="$AGENT_DATA_DIR/plugin/antigravity"
PASS_STAMP_FILE="$PLUGIN_DIR/usage_pass_stamp"
POLL_INTERVAL=5

case "${1:-}" in
    --record-baseline) exec python3 "$EMITTER" --record-baseline ;;
    --single-pass) exec python3 "$EMITTER" ;;
    "") ;;
    *)
        echo "Usage: antigravity_usage.sh [--single-pass | --record-baseline]" >&2
        exit 2
        ;;
esac

_MNGR_LOG_TYPE="antigravity_usage"
_MNGR_LOG_SOURCE="logs/antigravity_usage"
_MNGR_LOG_FILE="$AGENT_DATA_DIR/events/logs/antigravity_usage/events.jsonl"
# shellcheck source=mngr_log.sh
source "$AGENT_DATA_DIR/commands/mngr_log.sh"
# shellcheck source=mngr_common_transcript_lib.sh
source "$AGENT_DATA_DIR/commands/mngr_common_transcript_lib.sh"

# Whether the next cycle runs a pass whatever the stamp says: at startup, and after a failed pass.
_IS_PASS_FORCED=true

_run_logged_pass() {
    local pass_stderr
    _IS_PASS_FORCED=false
    mngr_common_transcript_mark_pass "$PASS_STAMP_FILE"
    if ! pass_stderr=$(python3 "$EMITTER" 2>&1 >/dev/null); then
        _IS_PASS_FORCED=true
        log_warn "usage pass failed: $pass_stderr"
    elif [ -n "$pass_stderr" ]; then
        log_warn "usage pass warning: $pass_stderr"
    fi
}

mkdir -p "$PLUGIN_DIR"
log_info "Usage writer started"
mngr_common_transcript_open_poll_wait
while [ -d "$AGENT_DATA_DIR" ]; do
    if [ "$_IS_PASS_FORCED" = true ] || mngr_common_transcript_changed_since "$PASS_STAMP_FILE" "$TRANSCRIPT_FILE" "$QUOTA_FILE"; then
        _run_logged_pass
    fi
    mngr_common_transcript_poll_wait "$POLL_INTERVAL"
done
