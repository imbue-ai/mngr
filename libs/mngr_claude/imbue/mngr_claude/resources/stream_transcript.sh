#!/usr/bin/env bash
# Robust transcript streaming for Claude agents.
#
# Watches ALL Claude session JSONL files and appends new lines to
# logs/claude_transcript/events.jsonl. Designed to handle:
#   - Any session file being written to at any time (not just the "current" one)
#   - Restarts (reconciles per-session offsets against the output file)
#   - Late-appearing session files (re-checked with no timeout; see
#     _find_session_jsonl)
#   - Sessions added out of order or with gaps
#   - Two instances at once: the poll daemon and a `--single-pass` flush
#
# Per-session line offsets are stored in
# <agent-state-dir>/plugin/claude/.transcript_offsets/<session_id> so the
# script can resume efficiently. On startup, stored offsets are verified
# against the output file using UUID-based lookups -- if the stored offset
# is wrong (e.g. crash between emit and offset save), the script works
# backwards through the session file to find the last line that actually
# made it into the output.
#
# The output file and an offset are only consistent with each other while the
# shared convert lock is held, so both the emit (read offset, append, write
# offset) and the reconciliation that reads the pair run under it.
#
# Reconciling reads the whole output file and every session file, so it is
# skipped while the stored offsets are known to agree with the output: each
# emit, once its offset is saved, records the output file's size, and an output
# file still that size has had nothing appended that an offset does not cover.
# A crash between an append and that record leaves the sizes apart, and the
# next instance to start reconciles.
#
# An emit of the current session's lines also updates SESSION_TITLE_FILE when
# its title changes (see "Session title" below).
#
# Each pass also clears the 'active' marker a terminal interrupt strands
# (see "Interrupt-stranded marker heal" below), and restores one the Stop hook
# cleared ahead of a stop hook that then blocked the turn end (see "Stop hook
# block heal").
#
# Usage: stream_transcript.sh
#
# Requires environment variables:
#   MNGR_AGENT_STATE_DIR  - the agent's state directory (contains commands/)
#
# Optional environment variables:
#   MNGR_HOST_DIR         - the host directory the heal emits its activity
#                           event under; the heal is skipped when unset
#   MNGR_AGENT_WORK_DIR   - claude's cwd, which names the project its sessions
#                           are filed under; without it every lookup is a search

set -euo pipefail

SESSION_HISTORY="${MNGR_AGENT_STATE_DIR:?MNGR_AGENT_STATE_DIR must be set}/claude_session_id_history"
OUTPUT_FILE="$MNGR_AGENT_STATE_DIR/logs/claude_transcript/events.jsonl"
OFFSET_DIR="$MNGR_AGENT_STATE_DIR/plugin/claude/.transcript_offsets"
POLL_INTERVAL=1
# Marked at the start of each daemon pass; see mngr_common_transcript_changed_since.
PASS_STAMP_FILE="$OFFSET_DIR/.daemon_pass_stamp"
# Holds the size of the output file as of the last emit whose offset was saved.
COMMITTED_OUTPUT_SIZE_FILE="$OFFSET_DIR/.committed_output_size"
# One empty file per session whose offset has not been reconciled since the
# output file was last found uncommitted, because it had no file then.
UNRECONCILED_SESSION_DIR="$OFFSET_DIR/.unreconciled_sessions"
CLAUDE_PROJECTS_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects"
# One file per session whose file a search of the whole projects tree missed,
# holding "<epoch the next search is due> <seconds the last miss deferred it>".
# On disk so a --single-pass flush honours the daemon's misses and vice versa.
SESSION_SEARCH_BACKOFF_DIR="$OFFSET_DIR/.session_search_backoff"
SESSION_SEARCH_FIRST_DELAY_SECONDS=5
SESSION_SEARCH_MAX_DELAY_SECONDS=60
# Each session's latest title of each kind, e.g. "<session id>.custom-title".
SESSION_TITLE_DIR="$OFFSET_DIR/.session_titles"
# The current session's title, which `mngr list` reports as the agent's session_title.
SESSION_TITLE_FILE="$MNGR_AGENT_STATE_DIR/status/session_title"

# A --single-pass flush runs at the end of every turn, when all of this exists.
if [ ! -d "${OUTPUT_FILE%/*}" ] || [ ! -d "$SESSION_SEARCH_BACKOFF_DIR" ]; then
    mkdir -p "${OUTPUT_FILE%/*}" "$OFFSET_DIR" "$SESSION_SEARCH_BACKOFF_DIR"
fi
if [ ! -e "$OUTPUT_FILE" ]; then
    touch "$OUTPUT_FILE"
fi

# Configure and source the shared logging library
_MNGR_LOG_TYPE="stream_transcript"
_MNGR_LOG_SOURCE="logs/stream_transcript"
_MNGR_LOG_FILE="$MNGR_AGENT_STATE_DIR/events/logs/stream_transcript/events.jsonl"
# shellcheck source=mngr_log.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_log.sh"
# shellcheck source=mngr_transcript_lib.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_transcript_lib.sh"
# shellcheck source=mngr_common_transcript_lib.sh
source "$MNGR_AGENT_STATE_DIR/commands/mngr_common_transcript_lib.sh"
# shellcheck source=mngr_background_task_lib.sh
if [ -r "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh" ]; then
    source "$MNGR_AGENT_STATE_DIR/commands/mngr_background_task_lib.sh"
fi

# Per-session state (bash 4+ associative arrays)
# Note: explicit =() is required for set -u compatibility (empty associative
# arrays are "unbound" under set -u without it).
declare -A _FILE_BY_SID=()    # session_id -> resolved file path ("" if not yet found)
declare -A _OFFSET_BY_SID=()  # session_id -> lines already emitted from this session
_KNOWN_HISTORY_LINES=0        # lines of the history file already processed
_WORK_DIR_PROJECT_DIR=""

# Line counts captured once at the top of each poll cycle by
# _refresh_line_counts. Counting every tracked file in a single wc invocation
# holds a poll cycle to one fork regardless of how many sessions the agent has
# resumed through; counting them one file at a time made an idle agent's cost
# grow with the length of its session history and never shrink.
declare -A _LINES_BY_SID=()   # session_id -> line count observed this cycle
_HISTORY_LINES_NOW=0          # line count of the history file observed this cycle

# Whether the daemon's next cycle must run a pass whatever the stamp says: at
# startup, and after a pass that deferred an emit for a held lock.
_IS_PASS_FORCED=true

# UUID lookup set, populated by mngr_transcript_build_id_set during
# reconciliation and cleared once reconciliation finishes.
declare -A _MNGR_TRANSCRIPT_ID_SET=()

# Helpers

# The projects/ subdir Claude files this agent's sessions under: its physical
# cwd, the work dir, with every character but an ASCII letter, digit or '-'
# replaced by '-' (as encode_claude_project_dir_name in claude_config.py does).
# Empty when the work dir is unknown.
_resolve_work_dir_project_dir() {
    _WORK_DIR_PROJECT_DIR=""
    [ -n "${MNGR_AGENT_WORK_DIR:-}" ] || return 0
    local physical_work_dir
    physical_work_dir=$(cd "$MNGR_AGENT_WORK_DIR" 2>/dev/null && pwd -P) || return 0
    _WORK_DIR_PROJECT_DIR="$CLAUDE_PROJECTS_DIR/${physical_work_dir//[^ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-]/-}"
}

# Whether the projects-tree search for session $1 is due: it has not missed yet,
# or its last miss's deferral has run out. A due time further out than the
# longest deferral was set before the clock stepped back, so it is due too.
_is_session_search_due() {
    local backoff_file="$SESSION_SEARCH_BACKOFF_DIR/$1" due_at _delay now
    [ -f "$backoff_file" ] || return 0
    read -r due_at _delay < "$backoff_file" || return 0
    case "$due_at" in
        '' | *[!0-9]*) return 0 ;;
    esac
    printf -v now '%(%s)T' -1
    [ "$now" -ge "$due_at" ] || [ "$((due_at - now))" -gt "$SESSION_SEARCH_MAX_DELAY_SECONDS" ]
}

# Defer the next projects-tree search for session $1, twice as long as the last
# deferral, within SESSION_SEARCH_FIRST_DELAY_SECONDS..SESSION_SEARCH_MAX_DELAY_SECONDS.
_defer_session_search() {
    local backoff_file="$SESSION_SEARCH_BACKOFF_DIR/$1" _due_at delay="" now
    if [ -f "$backoff_file" ]; then
        read -r _due_at delay < "$backoff_file" || true
    fi
    case "$delay" in
        '' | *[!0-9]*) delay=$SESSION_SEARCH_FIRST_DELAY_SECONDS ;;
        *) delay=$((delay * 2)) ;;
    esac
    if [ "$delay" -lt "$SESSION_SEARCH_FIRST_DELAY_SECONDS" ]; then
        delay=$SESSION_SEARCH_FIRST_DELAY_SECONDS
    elif [ "$delay" -gt "$SESSION_SEARCH_MAX_DELAY_SECONDS" ]; then
        delay=$SESSION_SEARCH_MAX_DELAY_SECONDS
    fi
    printf -v now '%(%s)T' -1
    printf '%s %s\n' "$((now + delay))" "$delay" > "$backoff_file"
}

# Find the JSONL file for a session ID, setting _FOUND_SESSION_JSONL to its path
# (or "" when it is not found).
# A session that has no file yet (a chat never messaged) or no longer has one
# (Claude deletes old sessions) is looked for on every poll cycle, so the work
# dir's project is checked first, with no process and no directory listing. The
# search of every project, costly on a large projects/ tree, is the backstop for
# a session filed elsewhere, and a miss defers the next one.
_find_session_jsonl() {
    local sid="$1" match
    _FOUND_SESSION_JSONL=""
    if [ -n "$_WORK_DIR_PROJECT_DIR" ] && [ -f "$_WORK_DIR_PROJECT_DIR/$sid.jsonl" ]; then
        _FOUND_SESSION_JSONL="$_WORK_DIR_PROJECT_DIR/$sid.jsonl"
        return 0
    fi
    _is_session_search_due "$sid" || return 0
    for match in "$CLAUDE_PROJECTS_DIR/"*/"$sid.jsonl"; do
        if [ -f "$match" ]; then
            _FOUND_SESSION_JSONL="$match"
            return 0
        fi
    done
    _defer_session_search "$sid"
}

_line_count() {
    if [ -f "$1" ]; then
        wc -l < "$1"
    else
        echo 0
    fi
}

# Count the history file and every resolved session file in one wc invocation,
# caching the results for the rest of the cycle. Any file wc could not report on
# is simply left out of the cache, so its caller falls back to _line_count.
_refresh_line_counts() {
    _LINES_BY_SID=()
    _HISTORY_LINES_NOW=0

    local sid path count
    local -a paths=()
    local -A sid_by_path=()

    if [ -f "$SESSION_HISTORY" ]; then
        paths+=("$SESSION_HISTORY")
    fi
    for sid in "${!_FILE_BY_SID[@]}"; do
        path="${_FILE_BY_SID[$sid]}"
        if [ -n "$path" ] && [ -f "$path" ]; then
            paths+=("$path")
            sid_by_path["$path"]="$sid"
        fi
    done

    [ "${#paths[@]}" -gt 0 ] || return 0

    # `wc -l` prints "<count> <path>" per file, plus a trailing "<count> total"
    # line when given more than one. The path is the last field, so a path
    # containing spaces survives the read intact, and the "total" line matches
    # no tracked path and is therefore ignored.
    local counts_output
    counts_output=$(wc -l "${paths[@]}" 2>/dev/null || true)
    while read -r count path; do
        if [ "$path" = "$SESSION_HISTORY" ]; then
            _HISTORY_LINES_NOW=$count
        else
            sid="${sid_by_path[$path]:-}"
            if [ -n "$sid" ]; then
                _LINES_BY_SID[$sid]=$count
            fi
        fi
    done <<< "$counts_output"
}

# Set _SESSION_LINES to a session file's line count: the one the last
# _refresh_line_counts captured, or a direct count for a session resolved after
# it ran.
_load_session_line_count() {
    if [ -n "${_LINES_BY_SID[$1]+exists}" ]; then
        _SESSION_LINES="${_LINES_BY_SID[$1]}"
    else
        _SESSION_LINES=$(_line_count "${_FILE_BY_SID[$1]}")
    fi
}

# Set _STORED_OFFSET to the offset saved for a session, 0 when there is none.
_load_stored_offset() {
    _STORED_OFFSET=""
    if [ -f "$OFFSET_DIR/$1" ]; then
        read -r _STORED_OFFSET < "$OFFSET_DIR/$1" || true
    fi
    _STORED_OFFSET="${_STORED_OFFSET:-0}"
}

_output_size() {
    local size
    size=$(wc -c < "$OUTPUT_FILE")
    printf '%s' "${size//[[:space:]]/}"
}

# Whether the output file, $1 bytes long when given, is the size the last emit
# to save its offset left it, so every stored offset covers what the file holds.
# Call with the lock held.
_is_output_committed() {
    local committed_size=""
    [ -f "$COMMITTED_OUTPUT_SIZE_FILE" ] || return 1
    read -r committed_size < "$COMMITTED_OUTPUT_SIZE_FILE" || true
    [ -n "$committed_size" ] && [ "$committed_size" = "${1:-$(_output_size)}" ]
}

_mark_output_committed() {
    _output_size > "$COMMITTED_OUTPUT_SIZE_FILE"
}

_save_offset() {
    echo "$2" > "$OFFSET_DIR/$1"
}

# Try to resolve the file path for a session (caches result once found).
_try_resolve_file() {
    local sid="$1"
    if [ -n "${_FILE_BY_SID[$sid]:-}" ]; then
        return 0
    fi
    _find_session_jsonl "$sid"
    if [ -n "$_FOUND_SESSION_JSONL" ]; then
        _FILE_BY_SID[$sid]="$_FOUND_SESSION_JSONL"
        if [ -e "$SESSION_SEARCH_BACKOFF_DIR/$sid" ]; then
            rm -f "$SESSION_SEARCH_BACKOFF_DIR/$sid"
        fi
        log_debug "Resolved session $sid -> $_FOUND_SESSION_JSONL"
        return 0
    fi
    return 1
}

# Reconciliation (restart recovery)
#
# Field extraction, id-set construction, and reverse-scan reconciliation
# come from mngr_transcript_lib.sh. The shared helpers operate on the
# global _MNGR_TRANSCRIPT_ID_SET, populated by mngr_transcript_build_id_set.

# Whether a committed output file leaves a session's offset in doubt: no offset
# was ever saved for it (its file may open with lines another session already
# streamed), a startup that could not find its file left it unreconciled, or
# its file is now shorter than the offset.
_is_offset_unverified() {
    local sid="$1"
    [ -f "$OFFSET_DIR/$sid" ] || return 0
    [ ! -e "$UNRECONCILED_SESSION_DIR/$sid" ] || return 0
    _load_session_line_count "$sid"
    [ "${_OFFSET_BY_SID[$sid]}" -gt "$_SESSION_LINES" ]
}

# Reconcile the stored offsets of the given sessions against the output file.
#
# Runs under the convert lock: reading the output file and the offsets unlocked
# can pair a pre-append output with a post-append offset, and reconciling that
# pair rewinds the offset onto lines the other instance already streamed.
# Unresolved sessions are skipped, so their stored offset stands until the cycle
# that resolves them.
#
# While the output file is committed (see _is_output_committed) only the
# sessions whose offset it does not vouch for are reconciled (see
# _is_offset_unverified). Otherwise the given sessions all are, and a call given
# every tracked session (startup) commits the output again, leaving a mark for
# each session it could not resolve so that session is still reconciled whenever
# its file appears.
_reconcile_offsets_locked() {
    if ! mngr_common_transcript_acquire_lock; then
        log_warn "Could not acquire transcript lock to reconcile offsets; keeping stored offsets"
        return
    fi

    local sid stored reconciled is_committed=false
    local -a sessions_to_reconcile=()
    if _is_output_committed; then
        is_committed=true
    fi
    for sid in "$@"; do
        if [ -z "${_FILE_BY_SID[$sid]:-}" ]; then
            continue
        fi
        if [ "$is_committed" = false ] || _is_offset_unverified "$sid"; then
            sessions_to_reconcile+=("$sid")
        fi
    done

    if [ "${#sessions_to_reconcile[@]}" -gt 0 ]; then
        mngr_transcript_build_id_set "$OUTPUT_FILE" "uuid"

        for sid in "${sessions_to_reconcile[@]}"; do
            stored="${_OFFSET_BY_SID[$sid]}"
            reconciled=$(mngr_transcript_reconcile_offset "${_FILE_BY_SID[$sid]}" "uuid")
            _OFFSET_BY_SID[$sid]=$reconciled
            if [ "$reconciled" != "$stored" ]; then
                log_info "Reconciled offset for $sid: $stored -> $reconciled"
            fi
            # Saved even when unchanged, so a session with no lines yet is not taken for one never streamed
            _save_offset "$sid" "$reconciled"
            if [ -e "$UNRECONCILED_SESSION_DIR/$sid" ]; then
                rm -f "$UNRECONCILED_SESSION_DIR/$sid"
            fi
        done

        # Free the UUID set -- not needed until next reconciliation
        _MNGR_TRANSCRIPT_ID_SET=()
    fi

    if [ "$is_committed" = false ] && [ "$#" -eq "${#_FILE_BY_SID[@]}" ]; then
        for sid in "${!_FILE_BY_SID[@]}"; do
            if [ -z "${_FILE_BY_SID[$sid]}" ]; then
                mkdir -p "$UNRECONCILED_SESSION_DIR"
                : > "$UNRECONCILED_SESSION_DIR/$sid"
            fi
        done
        _mark_output_committed
    fi

    mngr_common_transcript_release_lock
}

# Session title
#
# The title Claude shows for a session is its custom title (e.g. from /rename)
# when it has one, else the title Claude generated after its first prompt.
# Claude appends each to the session file, again and again, as a `custom-title`
# or `ai-title` record; an empty one clears that title.

# Print "<record type>\0<title>\0" for the last custom-title and the last
# ai-title record of session $1 among the JSONL lines $2.
_print_last_session_titles() {
    jq -R -s -j --arg sid "$1" '
        reduce (split("\n")[] | fromjson? | objects | select(.sessionId == $sid)
            | if .type == "custom-title" then [.type, .customTitle]
              elif .type == "ai-title" then [.type, .aiTitle]
              else empty end
            | select(.[1] | strings)) as $title ({}; .[$title[0]] = $title[1])
        | to_entries[] | .key + "\u0000" + .value + "\u0000"' <<< "$2"
}

# Save the last title of each kind among the JSONL lines $2 as session $1's.
_save_session_titles() {
    local record_type="" title=""
    while IFS= read -r -d '' record_type && IFS= read -r -d '' title; do
        _load_file_text "$SESSION_TITLE_DIR/$1.$record_type"
        [ "$_FILE_TEXT" != "$title" ] || continue
        if ! { [ -d "$SESSION_TITLE_DIR" ] || mkdir -p "$SESSION_TITLE_DIR"; } ||
            ! _replace_file_text "$SESSION_TITLE_DIR/$1.$record_type" "$title"; then
            log_warn "Could not record the $record_type of session $1"
            return 1
        fi
    done < <(_print_last_session_titles "$1" "$2")
}

# Set _FILE_TEXT to the content of file $1, "" when there is none.
_load_file_text() {
    _FILE_TEXT=""
    if [ -f "$1" ]; then
        IFS= read -r -d '' _FILE_TEXT < "$1" || true
    fi
}

# Replace file $1 with the text $2 through a temporary file beside it.
_replace_file_text() {
    local temporary_file="${1%/*}/.${1##*/}.$$.tmp"
    if ! { printf '%s' "$2" > "$temporary_file" && mv -f "$temporary_file" "$1"; }; then
        rm -f "$temporary_file"
        return 1
    fi
}

# When session $1 is the current session, save the titles in the lines appended
# to the output file past byte $2 as its own, then write its title to SESSION_TITLE_FILE
# if that changes it. Call with the lock held.
_record_session_titles() {
    local sid="$1" appended_after="$2" current_sid="" title_lines="" session_title=""
    case "$appended_after" in
        '' | *[!0-9]*) return 0 ;;
    esac
    read -r current_sid 2>/dev/null < "$MNGR_AGENT_STATE_DIR/claude_session_id" || true
    if [ -z "$current_sid" ] || [ "$current_sid" != "$sid" ]; then
        return 0
    fi

    # Substring pre-filter, so jq parses only lines naming a title record type
    if title_lines=$(tail -c "+$((appended_after + 1))" "$OUTPUT_FILE" | grep -a -F -e '"custom-title"' -e '"ai-title"'); then
        _save_session_titles "$sid" "$title_lines" || return 0
    fi

    _load_file_text "$SESSION_TITLE_DIR/$sid.custom-title"
    session_title="$_FILE_TEXT"
    if [ -z "$session_title" ]; then
        _load_file_text "$SESSION_TITLE_DIR/$sid.ai-title"
        session_title="$_FILE_TEXT"
    fi
    [ -n "$session_title" ] || return 0
    _load_file_text "$SESSION_TITLE_FILE"
    [ "$_FILE_TEXT" != "$session_title" ] || return 0
    if ! { [ -d "${SESSION_TITLE_FILE%/*}" ] || mkdir -p "${SESSION_TITLE_FILE%/*}"; } || ! _replace_file_text "$SESSION_TITLE_FILE" "$session_title"; then
        log_warn "Could not write the session_title of session $sid to $SESSION_TITLE_FILE"
        return 0
    fi
    log_debug "Wrote the session_title of session $sid"
}

# Session processing

# Check a session file for new lines and append them to the output.
# The shared mngr_transcript_emit_lines_range uses sed with a bounded range
# to avoid a TOCTOU race: the line count is captured at time T1 (by the last
# _refresh_line_counts, or directly for a session resolved after it ran), and
# sed reads exactly lines offset+1..file_lines. If Claude appends more
# lines between T1 and the sed read, those extra lines are NOT emitted
# (they'll be picked up on the next poll cycle), and the saved offset
# accurately reflects what was actually emitted.
_emit_new_lines() {
    local sid="$1"
    local session_file="${_FILE_BY_SID[$sid]}"

    local file_lines
    _load_session_line_count "$sid"
    file_lines=$_SESSION_LINES

    if [ "$file_lines" -le "${_OFFSET_BY_SID[$sid]}" ]; then
        return
    fi

    if ! mngr_common_transcript_acquire_lock; then
        log_warn "Could not acquire transcript lock for session $sid; deferring emit"
        _IS_PASS_FORCED=true
        return
    fi

    # Re-read under the lock: this script's other instance may have advanced the
    # offset since this process last looked, and the in-memory value would
    # re-emit every line that instance streamed.
    local offset
    _load_stored_offset "$sid"
    offset=$_STORED_OFFSET
    _OFFSET_BY_SID[$sid]=$offset

    if [ "$file_lines" -le "$offset" ]; then
        mngr_common_transcript_release_lock
        return
    fi

    # An output file that was not committed before this append is not made so by it
    local output_size_before_emit was_output_committed=false
    output_size_before_emit=$(_output_size)
    if _is_output_committed "$output_size_before_emit"; then
        was_output_committed=true
    fi

    local start=$((offset + 1))
    mngr_transcript_emit_lines_range "$session_file" "$start" "$file_lines" "$OUTPUT_FILE"

    local new_count=$((file_lines - offset))
    _OFFSET_BY_SID[$sid]=$file_lines
    _save_offset "$sid" "$file_lines"
    if [ "$was_output_committed" = true ]; then
        _mark_output_committed
    fi

    _record_session_titles "$sid" "$output_size_before_emit" 2>/dev/null || true

    mngr_common_transcript_release_lock

    log_debug "Emitted $new_count line(s) from session $sid (offset $offset -> $file_lines)"
}

# Check the history file for new session IDs.
_check_for_new_sessions() {
    [ -f "$SESSION_HISTORY" ] || return 0

    # Counted by _refresh_line_counts at the top of this cycle.
    local current_lines="$_HISTORY_LINES_NOW"
    [ "$current_lines" -le "$_KNOWN_HISTORY_LINES" ] && return 0

    local start=$((_KNOWN_HISTORY_LINES + 1))
    while read -r sid _rest; do
        if [ -n "$sid" ] && [ -z "${_FILE_BY_SID[$sid]+exists}" ]; then
            _FILE_BY_SID[$sid]=""
            _OFFSET_BY_SID[$sid]=0
            log_info "Discovered new session: $sid"
        fi
    done < <(tail -n "+${start}" "$SESSION_HISTORY")

    _KNOWN_HISTORY_LINES=$current_lines
}

# Initialization

_initialize() {
    # Load all known sessions from history. The lines are counted as they are
    # read: like wc, the loop passes over an unterminated last line.
    if [ -f "$SESSION_HISTORY" ]; then
        while read -r sid _rest; do
            _KNOWN_HISTORY_LINES=$((_KNOWN_HISTORY_LINES + 1))
            if [ -n "$sid" ]; then
                _FILE_BY_SID[$sid]=""
                _load_stored_offset "$sid"
                _OFFSET_BY_SID[$sid]=$_STORED_OFFSET
            fi
        done < "$SESSION_HISTORY"
    fi

    log_info "Loaded ${#_FILE_BY_SID[@]} session(s) from history"

    # Resolve files for all known sessions, then reconcile their offsets together
    local sid
    for sid in "${!_FILE_BY_SID[@]}"; do
        _try_resolve_file "$sid" || true
    done

    if [ "${#_FILE_BY_SID[@]}" -gt 0 ]; then
        # One wc counts every session file, for the offset checks and the backlog emit that follow
        _refresh_line_counts
        _reconcile_offsets_locked "${!_FILE_BY_SID[@]}"
    fi
}

# Interrupt-stranded marker heal
#
# Claude fires NO hook when the user interrupts a turn in the terminal (Esc):
# not at interrupt time, and not the idle_prompt Notification afterwards. The
# 'active' marker the UserPromptSubmit hook created is therefore stranded: the
# lifecycle reports RUNNING and the activity updater keeps refreshing
# activity/agent while the terminal sits idle at its prompt. The interrupt
# sentinel record claude appends to its session JSONL is the only on-disk
# evidence that the turn died, and this streamer already tails those files, so
# it clears the markers the same way the idle hooks do (rm both markers + one
# activity event). Guarded by the marker's mtime so a turn submitted after the
# interrupt is never un-marked, and by the prompt queue so a turn the interrupt
# itself started is not either (see _is_interrupt_flushing_queued_prompt). It
# runs on every pass: the daemon's, which runs once something the heal reads is
# written, and the Stop hook's single-pass flush; a turn that reached Stop did
# not end on an interrupt, so that pass never heals.

# Append an activity event, which makes `mngr observe` re-probe promptly, with
# the reason $1.
_emit_activity_event() {
    mkdir -p "$MNGR_HOST_DIR/events/mngr/activity" &&
        echo '{"source": "mngr/activity", "type": "activity", "event_id": "evt-'"$(head -c 16 /dev/urandom | xxd -p)"'", "timestamp": "'"$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")"'", "reason": "'"$1"'"}' \
            >> "$MNGR_HOST_DIR/events/mngr/activity/events.jsonl"
}

# Shared opening of both sentinel shapes ("[Request interrupted by user]" and
# the mid-tool "[Request interrupted by user for tool use]" variant).
_INTERRUPT_SENTINEL_PREFIX='[Request interrupted by user'

# How much older than the sentinel the marker's mtime must be before the heal
# clears it. Errs toward NOT clearing: a wrongly skipped heal leaves the stuck
# RUNNING state until the next turn or restart, while a wrong clear would hide
# a live turn.
_INTERRUPT_HEAL_GUARD_SECONDS=1

# Print the mtime of $1 as epoch seconds (GNU stat, then BSD stat).
_epoch_mtime() {
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null
}

# Print the epoch timestamp of a raw session line iff it is an interrupt
# sentinel record: a `user` record whose TEXT blocks -- never a tool_result
# quoting the sentinel, whose text is not extracted -- start with the sentinel
# prefix. Prints nothing for anything else. jq's fromdateiso8601 rejects
# fractional seconds, so they are stripped before parsing.
_interrupt_sentinel_epoch() {
    printf '%s' "$1" | jq -r --arg prefix "$_INTERRUPT_SENTINEL_PREFIX" '
        select(type == "object" and .type == "user")
        | ((.message? | objects | .content?) // "") as $content
        | (if ($content | type) == "string" then $content
           elif ($content | type) == "array" then
               ([$content[] | objects | select(.type == "text") | .text? | strings | select(. != "")] | join("\n"))
           else "" end) as $text
        | select($text | sub("^\\s+"; "") | startswith($prefix))
        | .timestamp | strings | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601
    ' 2>/dev/null
}

# How many trailing session lines the queued-prompt check reads. The dequeue it
# looks for is written within a few records of the sentinel.
_INTERRUPT_QUEUE_WINDOW_LINES=500

# Succeed iff the interrupt is flushing a queued prompt into a new turn. An
# interrupt with a prompt queued dequeues it around the sentinel and starts its
# turn, and no hook fires for that turn: the marker it runs under dates from the
# enqueue (UserPromptSubmit fires then), so it is older than the sentinel, and
# the sentinel stays the session's tail until the new turn's first reply. The
# dequeue is the tell: one after the interrupted turn's last assistant record is
# the next turn's. A dequeue before every user and assistant record since the
# last turn end (a stop_hook_summary right after a reply) started the interrupted
# turn. A session that cannot be read also succeeds, so the heal it guards is
# skipped rather than let through.
_is_interrupt_flushing_queued_prompt() {
    local verdict
    verdict=$(tail -n "$_INTERRUPT_QUEUE_WINDOW_LINES" "$1" 2>/dev/null | jq -R -s -r '
        [split("\n")[] | fromjson? | objects] as $records
        | ([$records[] | select(.type == "queue-operation" and .operation == "dequeue") | .timestamp // empty] | max) as $dequeued_at
        | ([$records[] | select(.type == "assistant") | .timestamp // empty] | max) as $replied_at
        | [$records[] | select(.type == "assistant" or .type == "user" or .subtype == "stop_hook_summary")] as $turn_records
        | ([range(1; $turn_records | length) as $i
            | select($turn_records[$i].subtype == "stop_hook_summary" and $turn_records[$i - 1].type == "assistant")
            | $turn_records[$i].timestamp // empty] | max) as $ended_at
        | ([$turn_records[] | select(.type != "system") | .timestamp // empty | select($ended_at == null or . > $ended_at)] | min) as $started_at
        | if $dequeued_at != null and ($replied_at == null or $dequeued_at > $replied_at)
            and ($started_at == null or $started_at <= $dequeued_at) then "flushing" else "" end
    ' 2>/dev/null) || return 0
    [ "$verdict" = "flushing" ]
}

# Clear the 'active' (and 'permissions_waiting') marker stranded by a terminal
# interrupt: only when the CURRENT session's last record is an interrupt
# sentinel that postdates the marker's mtime by more than the guard band.
# Best-effort and positive-evidence-only -- anything unreadable or unparseable
# (including a partially-written last line, complete on the next cycle) skips
# the heal rather than failing the streamer.
_heal_interrupt_stranded_marker() {
    local marker="$MNGR_AGENT_STATE_DIR/active"
    if [ -z "${MNGR_HOST_DIR:-}" ] || [ ! -f "$marker" ]; then
        return 0
    fi

    # Only the current session's tail can prove the marker's turn is dead. The
    # sid must already be tracked (the same hook maintains the sid marker and
    # the history this script tracks), so an unknown sid is skipped rather than
    # force-resolved -- _try_resolve_file would register it without an offset.
    local sid=""
    read -r sid 2>/dev/null < "$MNGR_AGENT_STATE_DIR/claude_session_id" || true
    # An empty key is a fatal "bad array subscript" under set -u.
    if [ -z "$sid" ]; then
        return 0
    fi
    local session_file="${_FILE_BY_SID[$sid]:-}"
    if [ -z "$session_file" ] || [ ! -f "$session_file" ]; then
        return 0
    fi

    # Substring pre-filter before the jq parse: almost no tail line contains
    # the sentinel opening, and the jq fork is not free at a 1s poll interval.
    local last_line
    last_line=$(tail -n 1 "$session_file" 2>/dev/null) || return 0
    case "$last_line" in
        *"$_INTERRUPT_SENTINEL_PREFIX"*) ;;
        *) return 0 ;;
    esac

    local sentinel_epoch
    sentinel_epoch=$(_interrupt_sentinel_epoch "$last_line") || return 0
    case "$sentinel_epoch" in
        '' | *[!0-9]*) return 0 ;;
    esac

    if _is_interrupt_flushing_queued_prompt "$session_file"; then
        return 0
    fi

    # Read last, right before the rm, so a turn submitted while the checks
    # above ran is caught by the guard.
    local marker_mtime
    marker_mtime=$(_epoch_mtime "$marker") || return 0
    case "$marker_mtime" in
        '' | *[!0-9]*) return 0 ;;
    esac

    # A marker touched at/after the interrupt belongs to a turn started after
    # it; the band also absorbs marker-mtime vs transcript-timestamp skew.
    if [ "$marker_mtime" -ge $((sentinel_epoch - _INTERRUPT_HEAL_GUARD_SECONDS)) ]; then
        return 0
    fi

    if command -v mngr_turn_end_write >/dev/null 2>&1; then
        mngr_turn_end_write INTERRUPTED || true
    fi
    # The same clear, idle stamp and activity event the idle hooks run (see
    # _CLEAR_ACTIVE_MARKERS_AND_EMIT_ACTIVITY_EVENT in claude_config.py and
    # mark_inactive in wait_for_stop_hook.sh). The event write is best-effort:
    # the markers are already cleared, so a failure only delays observers until
    # their next poll.
    rm -f "$marker" "$MNGR_AGENT_STATE_DIR/permissions_waiting"
    date -u +"%Y-%m-%dT%H:%M:%S.000000000Z" > "$MNGR_AGENT_STATE_DIR/idle_since"
    _emit_activity_event interrupt_heal ||
        log_warn "Failed to emit activity event after healing interrupt-stranded marker"
    log_info "Cleared active marker stranded by a terminal interrupt (session $sid)"
}

# Stop hook block heal
#
# The Stop hook marks the agent idle once the turn end's other stop hooks have
# exited, but it can miss one: Claude Code started it late, or the hook's wait
# for it ran out. If that hook then blocks the turn end, Claude goes back to
# work and no hook fires, so the agent would read WAITING until the
# continuation ends. The feedback record Claude appends for the block is the
# evidence, and the Stop hook leaves the number of them it had seen when it
# cleared the marker (stop_hook_blocks_seen). More than that, while the
# turn end that hook recorded still stands (turn_end COMPLETED: no prompt, no
# interrupt and no failed turn since), means the turn went on, and the heal
# does what UserPromptSubmit does at a turn's start.

_STOP_HOOK_BLOCK_FEEDBACK_PREFIX='Stop hook feedback:'

# Print how many stop hook blocks a session file records: `user` records
# Claude wrote itself (isMeta) whose content opens with the feedback prefix,
# never a prompt or a tool result that quotes it.
_count_stop_hook_blocks() {
    grep -F "$_STOP_HOOK_BLOCK_FEEDBACK_PREFIX" "$1" 2>/dev/null | jq -R -s -r --arg prefix "$_STOP_HOOK_BLOCK_FEEDBACK_PREFIX" '
        [split("\n")[] | fromjson? | objects
            | select(.type == "user" and .isMeta == true and ((.message.content // "") | tostring | startswith($prefix)))]
        | length' 2>/dev/null
}

_heal_marker_cleared_ahead_of_a_stop_hook_block() {
    local marker="$MNGR_AGENT_STATE_DIR/active"
    local blocks_seen_file="$MNGR_AGENT_STATE_DIR/stop_hook_blocks_seen"
    if [ -z "${MNGR_HOST_DIR:-}" ] || [ -e "$marker" ] || [ ! -f "$blocks_seen_file" ]; then
        return 0
    fi

    local turn_end=""
    IFS= read -r turn_end 2>/dev/null < "$MNGR_AGENT_STATE_DIR/turn_end" || true
    case "$turn_end" in
        *" kind:COMPLETED" | *" kind:COMPLETED "*) ;;
        *) return 0 ;;
    esac

    local blocks_seen="" session_file_name=""
    { IFS= read -r blocks_seen && IFS= read -r session_file_name; } 2>/dev/null < "$blocks_seen_file" || return 0
    case "$blocks_seen" in
        '' | *[!0-9]*) return 0 ;;
    esac

    # The count is of the session the Stop hook ran in, so only that session's
    # file can be held against it.
    local sid=""
    read -r sid 2>/dev/null < "$MNGR_AGENT_STATE_DIR/claude_session_id" || true
    if [ -z "$sid" ] || [ "$session_file_name" != "$sid.jsonl" ]; then
        return 0
    fi
    local session_file="${_FILE_BY_SID[$sid]:-}"
    if [ -z "$session_file" ] || [ ! -f "$session_file" ]; then
        return 0
    fi
    # A session file not written since the Stop hook counted holds nothing new.
    if [ "$blocks_seen_file" -nt "$session_file" ]; then
        return 0
    fi

    local blocks
    blocks=$(_count_stop_hook_blocks "$session_file") || return 0
    case "$blocks" in
        '' | *[!0-9]*) return 0 ;;
    esac
    if [ "$blocks" -le "$blocks_seen" ]; then
        return 0
    fi

    # What MARK_ACTIVE_AND_EMIT_ACTIVITY_EVENT in claude_config.py does, except
    # that a permissions_waiting stays: the Stop hook removed it, so one there
    # now is the continuation's. The event write is best-effort: the marker is
    # already back, so a failure only delays observers until their next poll.
    touch "$marker"
    rm -f "$MNGR_AGENT_STATE_DIR/idle_since" "$MNGR_AGENT_STATE_DIR/turn_end" "$blocks_seen_file"
    _emit_activity_event stop_hook_block_heal ||
        log_warn "Failed to emit activity event after restoring the marker a stop hook block outlived"
    log_info "Restored the active marker: a stop hook blocked the turn end after the agent was marked idle (session $sid)"
}

# Poll cycle (shared by main loop and single-pass mode)

_run_one_cycle() {
    # One wc pass covers the history file and every resolved session file, so
    # the rest of this cycle needs no further counting forks.
    _refresh_line_counts
    _check_for_new_sessions

    for sid in "${!_FILE_BY_SID[@]}"; do
        # Try to resolve file if not yet found (re-checked every cycle)
        if [ -z "${_FILE_BY_SID[$sid]}" ]; then
            if ! _try_resolve_file "$sid"; then
                continue
            fi
            # File just appeared -- reconcile against the output file to
            # find the true offset (handles both fresh starts and restarts)
            _reconcile_offsets_locked "$sid"
        fi

        _emit_new_lines "$sid"
    done

    _heal_interrupt_stranded_marker
    _heal_marker_cleared_ahead_of_a_stop_hook_block
}

# Whether the daemon's cycle has anything to do: a forced pass, a session file
# that has appeared, or a write since the last pass began to anything a pass
# reads (the history, a session file, or the markers the heal reads).
_is_daemon_pass_needed() {
    [ "$_IS_PASS_FORCED" = true ] && return 0

    local sid
    local -a watched_files=("$SESSION_HISTORY" "$MNGR_AGENT_STATE_DIR/claude_session_id" "$MNGR_AGENT_STATE_DIR/active")
    for sid in "${!_FILE_BY_SID[@]}"; do
        if [ -n "${_FILE_BY_SID[$sid]}" ]; then
            watched_files+=("${_FILE_BY_SID[$sid]}")
        else
            _find_session_jsonl "$sid"
            [ -n "$_FOUND_SESSION_JSONL" ] && return 0
        fi
    done
    mngr_common_transcript_changed_since "$PASS_STAMP_FILE" "${watched_files[@]}"
}

_run_daemon_pass() {
    _IS_PASS_FORCED=false
    mngr_common_transcript_mark_pass "$PASS_STAMP_FILE"
    _run_one_cycle
}

# Main

main() {
    local is_single_pass=false
    if [ "${1:-}" = "--single-pass" ]; then
        is_single_pass=true
    fi

    log_info "Stream transcript started"
    log_info "  Session history: $SESSION_HISTORY"
    log_info "  Output: $OUTPUT_FILE"
    log_info "  Poll interval: ${POLL_INTERVAL}s"

    _resolve_work_dir_project_dir
    _initialize

    # Emit any backlog in history-file order (for rough ordering on startup)
    if [ -f "$SESSION_HISTORY" ]; then
        while read -r sid _rest; do
            if [ -n "$sid" ] && [ -n "${_FILE_BY_SID[$sid]:-}" ]; then
                _emit_new_lines "$sid"
            fi
        done < "$SESSION_HISTORY"
    fi

    if [ "$is_single_pass" = true ]; then
        _run_one_cycle
        return
    fi

    log_info "Entering main loop"

    mngr_common_transcript_open_poll_wait
    while true; do
        if _is_daemon_pass_needed; then
            _run_daemon_pass
        fi
        mngr_common_transcript_poll_wait "$POLL_INTERVAL"
    done
}

main "${1:-}"
