#!/usr/bin/env bash
set -euo pipefail
# mngr_log.sh -- Shared JSONL logging library and timestamp utilities for mngr
# bash scripts.
#
# Source this file after setting the required variables:
#   _MNGR_LOG_TYPE    - the event type (e.g. "event_watcher", "chat")
#   _MNGR_LOG_SOURCE  - the event source (e.g. "event_watcher", "chat")
#   _MNGR_LOG_FILE    - absolute path to the JSONL log file
#
# Provides:
#   mngr_timestamp                    - print ISO 8601 UTC timestamp with best
#                                      available sub-second precision
#   _json_escape <string>            - escape a string for JSON embedding
#   _json_escape_into <var> <string> - the same, into a variable
#   _log_jsonl <level> <message>     - write a JSONL log line to $_MNGR_LOG_FILE
#   log_info <message>               - log at INFO level
#   log_debug <message>              - log at DEBUG level
#   log_warn <message>               - log at WARNING level
#   log_error <message>              - log at ERROR level
#
# Level names match Python's loguru: DEBUG, INFO, WARNING, ERROR.
# Note: this file sets strict mode (set -euo pipefail) -- all sourcing
# scripts are expected to use strict mode as well.

# Detect the best available method for generating high-precision timestamps.
# This runs once when the file is sourced so that every subsequent call to
# mngr_timestamp is fast.
#
# Methods (in preference order):
#   bash  - bash 5's own clock and strftime, which start no process
#   gnu   - GNU coreutils date with nanosecond %N support (Linux)
#   perl  - perl with Time::HiRes for microsecond precision (macOS with perl)
#   basic - BSD/macOS date without sub-second precision (zero-padded to 9 digits)
_MNGR_TIMESTAMP_METHOD=""

_mngr_detect_timestamp_method() {
    # Taken only when this bash formats a time in the zone a command names for
    # it, which the two readings of the epoch below show
    local utc_hour="" offset_hour=""
    if [ -n "${EPOCHREALTIME:-}" ]; then
        TZ=UTC printf -v utc_hour '%(%H)T' 0 2>/dev/null || true
        TZ=XXX-9 printf -v offset_hour '%(%H)T' 0 2>/dev/null || true
        if [ "$utc_hour" = "00" ] && [ "$offset_hour" = "09" ]; then
            _MNGR_TIMESTAMP_METHOD="bash"
            return
        fi
    fi
    local test_ts
    test_ts=$(date -u +"%Y-%m-%dT%H:%M:%S.%NZ" 2>/dev/null) || true
    if [[ "$test_ts" != *"%N"* ]]; then
        _MNGR_TIMESTAMP_METHOD="gnu"
        return
    fi
    if perl -MTime::HiRes=gettimeofday -e '1' 2>/dev/null; then
        _MNGR_TIMESTAMP_METHOD="perl"
        return
    fi
    _MNGR_TIMESTAMP_METHOD="basic"
}

_mngr_detect_timestamp_method

# Set _MNGR_TIMESTAMP to the current timestamp
_mngr_read_timestamp() {
    local now
    case "$_MNGR_TIMESTAMP_METHOD" in
        bash)
            # One reading gives the seconds and their six-digit fraction; some locales write its decimal point as a comma
            now="$EPOCHREALTIME"
            TZ=UTC printf -v _MNGR_TIMESTAMP '%(%Y-%m-%dT%H:%M:%S)T.%s000Z' "${now%[.,]*}" "${now#*[.,]}"
            ;;
        gnu)
            _MNGR_TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%S.%NZ")
            ;;
        perl)
            _MNGR_TIMESTAMP=$(perl -MTime::HiRes=gettimeofday -MPOSIX=strftime \
                -e '($s,$us)=gettimeofday();printf "%s.%09dZ\n",strftime("%Y-%m-%dT%H:%M:%S",gmtime($s)),$us*1000')
            ;;
        basic)
            _MNGR_TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")
            ;;
    esac
}

mngr_timestamp() {
    _mngr_read_timestamp
    printf '%s\n' "$_MNGR_TIMESTAMP"
}

# Set the variable named $1 to $2 escaped for JSON embedding
_json_escape_into() {
    # A name no caller uses: printf cannot reach a caller's variable that shares this local's name
    local _mngr_json_escaped="$2"
    _mngr_json_escaped="${_mngr_json_escaped//\\/\\\\}"
    _mngr_json_escaped="${_mngr_json_escaped//\"/\\\"}"
    _mngr_json_escaped="${_mngr_json_escaped//$'\n'/\\n}"
    _mngr_json_escaped="${_mngr_json_escaped//$'\r'/\\r}"
    _mngr_json_escaped="${_mngr_json_escaped//$'\t'/\\t}"
    printf -v "$1" '%s' "$_mngr_json_escaped"
}

_json_escape() {
    local escaped
    _json_escape_into escaped "$1"
    printf '%s' "$escaped"
}

# A script logs a handful of lines each time it starts, and some start at the
# end of every agent turn, so a log line starts no process where bash can do
# the work itself: each one costs several milliseconds on a sandboxed host.
_log_jsonl() {
    local level="$1"
    local msg="$2"
    _mngr_read_timestamp
    local eid
    if [ -n "${SRANDOM:-}" ]; then
        printf -v eid 'evt-%08x%08x%08x%08x' "$SRANDOM" "$SRANDOM" "$SRANDOM" "$SRANDOM"
    else
        eid="evt-$(head -c 16 /dev/urandom | xxd -p)"
    fi
    local escaped_msg
    _json_escape_into escaped_msg "$msg"
    if [ ! -d "${_MNGR_LOG_FILE%/*}" ]; then
        mkdir -p "${_MNGR_LOG_FILE%/*}"
    fi
    printf '{"timestamp":"%s","type":"%s","event_id":"%s","source":"%s","level":"%s","message":"%s","pid":%s}\n' \
        "$_MNGR_TIMESTAMP" "$_MNGR_LOG_TYPE" "$eid" "$_MNGR_LOG_SOURCE" "$level" "$escaped_msg" "$$" >> "$_MNGR_LOG_FILE"
}

log_info() {
    _log_jsonl "INFO" "$*"
}

log_debug() {
    _log_jsonl "DEBUG" "$*"
}

log_warn() {
    _log_jsonl "WARNING" "$*"
}

log_error() {
    _log_jsonl "ERROR" "$*"
}
