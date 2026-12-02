#!/usr/bin/env bash
# Common transcript converter daemon for codex agents.
#
# Polls the raw codex rollout stream at logs/codex_transcript/events.jsonl
# (written verbatim by stream_transcript.sh) and, whenever it has grown, shells
# out to common_transcript_convert.py to append new records to
# events/codex/common_transcript/events.jsonl. Each pass runs under the shared
# convert lock, which serializes the poll loop against the turn-end
# --single-pass flush, and the converter's stdout/stderr never reaches this
# watcher's own -- appended counts and converter errors are logged to
# events/logs/common_transcript instead of surfacing in the agent's pane.
#
# What is converted, how the emitted records are shaped, and which native
# rollout items are deliberately dropped is decided entirely by
# common_transcript_convert.py; its module docstring is the single source of
# truth for that contract.
#
# Usage: common_transcript.sh [--single-pass]
#
# Environment:
#   MNGR_AGENT_STATE_DIR  - agent state directory (contains events/, logs/)

set -euo pipefail

# Directory this script was installed into; the converter module is installed
# alongside it (in the agent's commands/ dir in production, in resources/ under
# test), so resolve it relative to ourselves.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

AGENT_DATA_DIR="${MNGR_AGENT_STATE_DIR:?MNGR_AGENT_STATE_DIR must be set}"
INPUT_FILE="$AGENT_DATA_DIR/logs/codex_transcript/events.jsonl"
OUTPUT_FILE="$AGENT_DATA_DIR/events/codex/common_transcript/events.jsonl"
POLL_INTERVAL=5

# A pass re-reads the whole input file and the whole output file, so running one
# when nothing was appended costs a python startup plus a full parse of both for
# no result. The poll loop runs one only when the input was written since the
# last pass began (see mngr_common_transcript_changed_since), or when the last
# pass did not complete. The first pass after a start always runs, so it
# reconciles against the output whatever the stamp says.
PASS_STAMP_FILE="$AGENT_DATA_DIR/.common_transcript_pass_stamp"
_IS_PASS_FORCED=true

# Whether the input has had a pass since it last grew but not yet one that told
# the converter it was complete. The converter holds a trailing agent step back
# until the token usage that measures it lands, and codex installs no turn-end
# hook that could release a step whose usage never arrives (an interrupted
# response) -- so the poll loop has to recognize completion itself. An input that
# has not grown for a whole poll cycle is not waiting on a line that is still
# coming, except while a tool call is still running -- the converter itself keeps
# such a step held. The completing pass runs once per quiescent period rather
# than once per cycle.
_IS_COMPLETING_PASS_PENDING=false

_MNGR_LOG_TYPE="common_transcript"
_MNGR_LOG_SOURCE="logs/common_transcript"
_MNGR_LOG_FILE="$AGENT_DATA_DIR/events/logs/common_transcript/events.jsonl"
# shellcheck source=mngr_log.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_log.sh"

# Shared common-transcript primitives: the convert lock that serializes this
# converter's read-modify-write against the turn-end --single-pass flush (see
# the library header for why duplicates would result without it).
# shellcheck source=mngr_common_transcript_lib.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_common_transcript_lib.sh"

# Convert new codex rollout lines to the common format.
#
# $1: "true" when this pass reads an input that has stopped growing, which lets
#     the converter emit an agent step whose token usage never arrived. See the
#     comment on _MNGR_EMIT_TRAILING_AGENT_STEP below.
convert_new_events() {
    local is_input_complete="$1"
    if [ ! -f "$INPUT_FILE" ]; then
        log_debug "Input file not found: $INPUT_FILE"
        return
    fi

    # Report the skip to the caller so the poll loop retries on the next cycle
    # instead of recording this input as already converted.
    if ! mngr_common_transcript_acquire_lock; then
        log_warn "could not acquire convert lock; skipping pass"
        return 1
    fi

    local convert_stderr
    convert_stderr=$(mktemp)
    # codex writes an inference's token usage (an event_msg/token_count line) after
    # the response items it measures and the outputs of the calls they made, and the
    # converter dedups by event_id -- so a step emitted before that line landed would
    # stay unmeasured forever. The converter therefore holds the trailing unmeasured
    # step back unless this variable says the input is complete. A pass over an input
    # that just grew must never say so -- the usage line is very likely still in flight.
    local emit_trailing_step=""
    if [ "$is_input_complete" = true ]; then
        emit_trailing_step=1
    fi
    # The converter prints the count of appended events to stdout; capture it
    # here so it never reaches this watcher's stdout (which would surface in the
    # agent's pane). Genuine errors go to stderr.
    local result
    result=$(_INPUT_FILE="$INPUT_FILE" _OUTPUT_FILE="$OUTPUT_FILE" \
        _MNGR_EMIT_TRAILING_AGENT_STEP="$emit_trailing_step" \
        python3 "$SCRIPT_DIR/common_transcript_convert.py" 2>"$convert_stderr" || true)

    # The read-modify-write is done; drop the lock before the (lock-free)
    # logging below so a concurrent pass can proceed immediately.
    mngr_common_transcript_release_lock

    if [ -s "$convert_stderr" ]; then
        # A genuine converter error is logged (to events/logs/common_transcript)
        # but never echoed to this watcher's stdout/stderr -- that would surface
        # in the agent's pane.
        log_warn "convert error: $(cat "$convert_stderr")"
    fi
    rm -f "$convert_stderr"

    local converted="${result:-0}"
    if [ "$converted" -gt 0 ] 2>/dev/null; then
        log_info "Converted $converted new event(s) -> events/codex/common_transcript/events.jsonl"
    fi
}

main() {
    local is_single_pass=false
    if [ "${1:-}" = "--single-pass" ]; then
        is_single_pass=true
    fi

    mkdir -p "$(dirname "$OUTPUT_FILE")"

    log_info "Common transcript converter started"
    log_info "  Agent data dir: $AGENT_DATA_DIR"
    log_info "  Input: $INPUT_FILE"
    log_info "  Output: $OUTPUT_FILE"
    log_info "  Poll interval: ${POLL_INTERVAL}s"

    if [ "$is_single_pass" = true ]; then
        # A pass skipped for a held lock is not a script failure -- the caller
        # only needs to know the flush was attempted.
        convert_new_events true || true
        return
    fi

    mngr_common_transcript_open_poll_wait
    while true; do
        if [ "$_IS_PASS_FORCED" = true ] || mngr_common_transcript_changed_since "$PASS_STAMP_FILE" "$INPUT_FILE"; then
            mngr_common_transcript_mark_pass "$PASS_STAMP_FILE"
            # A pass skipped for a held lock is retried on the next cycle.
            if convert_new_events false; then
                _IS_PASS_FORCED=false
                _IS_COMPLETING_PASS_PENDING=true
            else
                _IS_PASS_FORCED=true
            fi
        elif [ "$_IS_COMPLETING_PASS_PENDING" = true ]; then
            # The input has not grown since the previous pass, so whatever that
            # pass held back is not waiting on a line that is still coming.
            if convert_new_events true; then
                _IS_COMPLETING_PASS_PENDING=false
            fi
        fi
        mngr_common_transcript_poll_wait "$POLL_INTERVAL"
    done
}

main "${1:-}"
