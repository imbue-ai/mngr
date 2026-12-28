#!/usr/bin/env bash
# mngr_common_transcript_lib.sh -- Shared primitives for transcript poll loops.
#
# Sourced by per-agent common_transcript.sh converters (claude, antigravity,
# codex), by the claude, antigravity and codex stream_transcript.sh raw
# streamers, and by the turn-end hooks that flush them (claude's
# wait_for_stop_hook.sh, antigravity's statusline.sh, codex's
# clear_active_marker.sh and subagent_stopped.sh). Centralizes the parts of transcript handling that are
# structurally identical regardless of the agent's native session schema:
#
#   - mngr_common_transcript_acquire_lock
#       Block until the per-agent convert lock is held, then return 0. Returns 1
#       if it could not be taken within MNGR_CONVERT_LOCK_TIMEOUT seconds
#       (default 30). The lock is a coarse mkdir-based mutex serializing the
#       converter's read-modify-write so the background 5s daemon and an
#       on-demand `--single-pass` flush never both append the same events into
#       permanent duplicates (event-id dedup only skips IDs already present at
#       read time). Raw streamers with a read-offset/append/write-offset
#       section of their own (codex's stream_transcript.sh) take the same lock,
#       so their 1s daemon and the turn-end `--single-pass` flush cannot both
#       emit the same rollout lines. mkdir is atomic on POSIX filesystems, so
#       it doubles as the mutex; a lock left by a crashed pass is broken once
#       it is older than a minute. Same idiom as codex's codex_marker_lock.
#
#   - mngr_common_transcript_release_lock
#       Drop the lock (idempotent).
#
#   - mngr_common_transcript_flush [lock_timeout_seconds]
#       Run one synchronous `--single-pass` of the raw streamer then the
#       common-transcript converter, in pipeline order, so a turn-end / WAITING
#       signal can't outrun the converter. Best-effort: gated on each script
#       existing (the common transcript is opt-in) and `|| true` so a flush
#       failure can never strand the caller's turn-end signal. The converter's
#       lock keeps this pass from racing the background daemon.
#       The optional lock_timeout_seconds (default: MNGR_CONVERT_LOCK_TIMEOUT or
#       30) bounds how long each pass waits for the convert lock -- the only
#       potentially-slow step -- so a latency-sensitive caller (e.g. a
#       SIGTERM/SIGINT handler) can cap how long the flush blocks. Implemented
#       as a per-pass MNGR_CONVERT_LOCK_TIMEOUT rather than a `timeout(1)`
#       wrapper so it stays portable to macOS, which has no `timeout` binary.
#
#   - mngr_common_transcript_mark_pass STAMP_FILE
#   - mngr_common_transcript_changed_since STAMP_FILE FILE...
#       Let a poll loop skip a pass when nothing it reads has changed, without
#       starting a process. A pass marks STAMP_FILE before it reads anything;
#       the next cycle runs a pass only if some FILE is not strictly older than
#       that mark. Under gVisor every process start costs tens of milliseconds of
#       CPU, so a loop that forks on every idle cycle costs an agent a steady
#       slice of a core while it does nothing.
#
#   - mngr_common_transcript_open_poll_wait
#   - mngr_common_transcript_poll_wait SECONDS
#       Wait SECONDS between poll cycles without starting a
#       process: a timed `read` on a FIFO nobody writes to, falling back to
#       `sleep` where the FIFO cannot be used. A loop opens the FIFO before its
#       first cycle (the first wait opens it otherwise), which starts the only
#       processes the waits need. A SECONDS with a fraction (0.05) waits on the
#       FIFO under bash 5 only; an older bash sleeps.
#
# Requires MNGR_AGENT_STATE_DIR. The lock is per-agent (exactly one converter
# runs per agent), so a single lock dir under the state dir is sufficient.
# Sourcing only defines functions and the poll wait's state variable, and the
# env is only read inside the functions, so sourcing this lib can never fail --
# even from a context that has not yet validated MNGR_AGENT_STATE_DIR.

_mngr_common_transcript_lock_dir() {
    printf '%s/.common_transcript_convert.lock' "${MNGR_AGENT_STATE_DIR}"
}

mngr_common_transcript_acquire_lock() {
    local lock_dir timeout waited
    lock_dir="$(_mngr_common_transcript_lock_dir)"
    timeout="${MNGR_CONVERT_LOCK_TIMEOUT:-30}"
    waited=0
    while ! mkdir "$lock_dir" 2>/dev/null; do
        if [ -n "$(find "$lock_dir" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
            rmdir "$lock_dir" 2>/dev/null || true
            continue
        fi
        if [ "$waited" -ge "$timeout" ]; then
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done
    return 0
}

mngr_common_transcript_release_lock() {
    rmdir "$(_mngr_common_transcript_lock_dir)" 2>/dev/null || true
}

mngr_common_transcript_mark_pass() {
    # Written with data rather than only truncated: a truncate that leaves the
    # size unchanged need not move the mtime on every filesystem.
    printf '\n' > "$1"
}

mngr_common_transcript_changed_since() {
    local stamp_file="$1"
    shift
    if [ ! -e "$stamp_file" ]; then
        return 0
    fi
    # Only a strictly older file counts as unchanged. A write in the same
    # mtime tick as the mark (filesystems under gVisor keep coarse mtimes) reads
    # as changed, and the pass that follows re-marks in a later tick.
    local watched_file
    for watched_file in "$@"; do
        if [ -e "$watched_file" ] && ! [ "$stamp_file" -nt "$watched_file" ]; then
            return 0
        fi
    done
    return 1
}

# Whether mngr_common_transcript_poll_wait has its FIFO open on descriptor 7 (a
# literal: macOS's bash 3.2 cannot redirect a descriptor held in a variable):
# "" until the first wait, then "yes" or "no".
_MNGR_POLL_WAIT_FD_OPEN=""

mngr_common_transcript_open_poll_wait() {
    # Keep the FIFO off the state dir: when that directory is on a FUSE mount
    # (ascii-lazyfs in the workspace), bash's timed read on the FIFO once it
    # has been unlinked below blocks forever instead of timing out. The temp
    # dir is not the state mount, and this still leaves no FIFO in the state
    # dir for a copy or backup of it to trip over.
    local fifo="${TMPDIR:-/tmp}/.mngr_poll_wait.$$.fifo"
    _MNGR_POLL_WAIT_FD_OPEN=no
    # Keep the fallback to sleep when the state dir is not there to anchor the
    # wait, matching the old behaviour of a FIFO made in that missing dir.
    [ -n "${MNGR_AGENT_STATE_DIR:-}" ] && [ -d "$MNGR_AGENT_STATE_DIR" ] || return 0
    # Opened read-write, so this process holds a writer and a read can only end
    # by timing out, never at end-of-file. Reuse a FIFO left under this pid.
    if [ ! -p "$fifo" ]; then
        mkfifo "$fifo" 2>/dev/null || return 0
    fi
    if exec 7<>"$fifo"; then
        _MNGR_POLL_WAIT_FD_OPEN=yes
    fi 2>/dev/null
    rm -f "$fifo"
}

# Wait a SECONDS that has a fraction. A read that waited so short a time is
# told from one that returned at once only by bash 5's microsecond clock, so an
# older bash sleeps.
_mngr_common_transcript_poll_wait_fraction() {
    local seconds="$1" whole fraction started_at
    if [ -n "${EPOCHREALTIME:-}" ]; then
        if [ -z "$_MNGR_POLL_WAIT_FD_OPEN" ]; then
            mngr_common_transcript_open_poll_wait
        fi
        if [ "$_MNGR_POLL_WAIT_FD_OPEN" = yes ]; then
            whole="${seconds%%.*}"
            fraction="${seconds#*.}000"
            # The clock reads in microseconds once its decimal point (a comma in some locales) is dropped
            started_at="${EPOCHREALTIME/[.,]/}"
            read -r -t "$seconds" -u 7 _ || true
            # Half of SECONDS: 500 microseconds for each of its milliseconds
            if [ $((${EPOCHREALTIME/[.,]/} - started_at)) -ge $(((10#${whole:-0} * 1000 + 10#${fraction:0:3}) * 500)) ]; then
                return 0
            fi
            # The read did not wait: stop trusting the FIFO rather than spin.
            _MNGR_POLL_WAIT_FD_OPEN=no
        fi
    fi
    sleep "$seconds"
}

mngr_common_transcript_poll_wait() {
    local seconds="$1"
    case "$seconds" in
        *.*)
            _mngr_common_transcript_poll_wait_fraction "$seconds"
            return 0
            ;;
    esac
    if [ -z "$_MNGR_POLL_WAIT_FD_OPEN" ]; then
        mngr_common_transcript_open_poll_wait
    fi
    if [ "$_MNGR_POLL_WAIT_FD_OPEN" = yes ]; then
        local started_at="$SECONDS"
        read -r -t "$seconds" -u 7 _ || true
        if [ "$SECONDS" -ne "$started_at" ]; then
            return 0
        fi
        # The read returned before a second boundary passed, so it did not wait:
        # stop trusting the FIFO rather than spin.
        _MNGR_POLL_WAIT_FD_OPEN=no
    fi
    sleep "$seconds"
}

mngr_common_transcript_flush() {
    local lock_timeout="${1:-${MNGR_CONVERT_LOCK_TIMEOUT:-30}}"
    local cmds="${MNGR_AGENT_STATE_DIR}/commands"
    if [ -x "$cmds/stream_transcript.sh" ]; then
        MNGR_CONVERT_LOCK_TIMEOUT="$lock_timeout" \
            bash "$cmds/stream_transcript.sh" --single-pass >/dev/null 2>&1 || true
    fi
    if [ -x "$cmds/common_transcript.sh" ]; then
        MNGR_CONVERT_LOCK_TIMEOUT="$lock_timeout" \
            bash "$cmds/common_transcript.sh" --single-pass >/dev/null 2>&1 || true
    fi
}
