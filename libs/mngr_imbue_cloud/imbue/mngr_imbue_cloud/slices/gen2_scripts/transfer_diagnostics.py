from enum import auto
from typing import Final

from pydantic import Field

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure

# The diagnostics a detached transfer script carries beside its pipelines: a
# follower that ships the script's log to journald, and a sampler that records
# progress and TCP state and notices a stall. They only observe: nothing here
# may fail, slow or kill the transfer, so every helper runs outside the
# pipelines with the script's error handling switched off.

# The journald identifier every shipped transfer log line carries (the box's
# log collector exposes it as ``body_syslog_identifier`` in ``box_logs``).
TRANSFER_LOG_IDENTIFIER: Final[str] = "mngr-transfer"

# Status-file keys the diagnostics add; the supervisor reads them when present.
STATUS_KEY_TRANSFER_SECONDS: Final[str] = "TRANSFER_SECONDS"
STATUS_KEY_STALL_COUNT: Final[str] = "STALL_COUNT"
STATUS_KEY_STALL_MAX_SECONDS: Final[str] = "STALL_MAX_SECONDS"

# The two pipeline elements whose process the sampler reads io counters from;
# a transfer script starts each through ``exec_tracked <role> <command...>``.
TRACKED_ROLE_S5CMD: Final[str] = "s5cmd"
TRACKED_ROLE_ZSTD: Final[str] = "zstd"

# A sample line stays one journald line however many connections s5cmd opens.
_MAX_SAMPLED_CONNECTIONS: Final[int] = 8

# The bytes s5cmd must move (in plus out) to count as progress. Its io
# counters also see the lines it logs, and a retried error is a few hundred
# bytes: those must not end a stall.
_PROGRESS_FLOOR_BYTES: Final[int] = 64 * 1024


class TransferKind(LowerCaseStrEnum):
    """Which way a transfer script moves a workspace's disks."""

    UPLOAD = auto()
    DOWNLOAD = auto()


class TransferDiagnosticsSettings(FrozenModel):
    """The intervals the in-script sampler works to."""

    sample_interval_seconds: int = Field(gt=0, description="Seconds between two progress and TCP-state samples")
    stall_threshold_seconds: int = Field(
        gt=0, description="Seconds without progress through s5cmd before a stall is reported"
    )
    path_trace_timeout_seconds: int = Field(gt=0, description="Hard bound on the one path trace a stall triggers")


DEFAULT_TRANSFER_DIAGNOSTICS_SETTINGS: Final[TransferDiagnosticsSettings] = TransferDiagnosticsSettings(
    sample_interval_seconds=10,
    stall_threshold_seconds=60,
    path_trace_timeout_seconds=30,
)

# The settings-independent body. Bash and awk only, plus coreutils, iproute2
# and libc's getent, all of which a box already has; every other tool is
# probed for and skipped when absent.
_DIAGNOSTICS_BODY: Final[str] = r"""
exec >> "$TD/run.log" 2>&1
TRANSFER_TOKEN="$(cat "$TD/token" 2>/dev/null || true)"
LOG_TAG="kind=$TRANSFER_KIND instance=$WS_INSTANCE transition=${TRANSFER_TOKEN:-unknown}"
SAMPLER_PID=""
STALL_COUNT=0
STALL_MAX_SECONDS=0
# This run's readings only: a run that died without its EXIT trap leaves its
# stall report and its path trace behind.
rm -f "$TD/stall" "$TD/stall.tmp" "$TD/path_trace.done" "$TD/path_trace.out" || true

log_line() { printf '%s\n' "$*" || true; }

# Ship this run's part of the log file to journald, where the box's log
# collector picks it up. A follower reads the file, so the transfer itself only
# ever writes to a plain file: a slow or dead journal cannot hold it up. The
# follower ends by itself once this script is gone.
start_log_shipper() {
    local sink="" offset=0
    if command -v systemd-cat >/dev/null 2>&1; then
        sink="systemd-cat -t $TRANSFER_LOG_IDENTIFIER -p info"
    elif command -v logger >/dev/null 2>&1; then
        sink="logger -t $TRANSFER_LOG_IDENTIFIER -p user.info"
    else
        return 0
    fi
    offset="$(wc -c < "$TD/run.log" 2>/dev/null || echo 0)"
    offset="${offset//[[:space:]]/}"
    case "$offset" in ''|*[!0-9]*) offset=0 ;; esac
    (
        trap - ERR
        set +Eeuo pipefail
        exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
        tail -c "+$((offset + 1))" --pid="$$" -f "$TD/run.log" \
            | while IFS= read -r line; do [ -z "$line" ] || printf '%s %s\n' "$LOG_TAG" "$line"; done \
            | $sink
    ) > /dev/null 2>&1 < /dev/null &
}

# Replaces a pipeline element's subshell with the given command after recording
# its pid, so the sampler can read that process's io counters from /proc.
exec_tracked() {
    local role="$1"
    shift
    echo "$BASHPID" > "$TD/$role.pid" || true
    exec "$@"
}

ENDPOINT_HOSTPORT="${WS_S3_ENDPOINT#*://}"
ENDPOINT_HOSTPORT="${ENDPOINT_HOSTPORT%%/*}"
case "$WS_S3_ENDPOINT" in http://*) ENDPOINT_PORT=80 ;; *) ENDPOINT_PORT=443 ;; esac
case "$ENDPOINT_HOSTPORT" in
    \[*\]:*)
        ENDPOINT_HOST="${ENDPOINT_HOSTPORT%%\]*}"
        ENDPOINT_HOST="${ENDPOINT_HOST#\[}"
        ENDPOINT_PORT="${ENDPOINT_HOSTPORT##*\]:}"
        ;;
    \[*\])
        ENDPOINT_HOST="${ENDPOINT_HOSTPORT#\[}"
        ENDPOINT_HOST="${ENDPOINT_HOST%\]}"
        ;;
    *:*)
        ENDPOINT_HOST="${ENDPOINT_HOSTPORT%%:*}"
        ENDPOINT_PORT="${ENDPOINT_HOSTPORT##*:}"
        ;;
    *) ENDPOINT_HOST="$ENDPOINT_HOSTPORT" ;;
esac
case "$ENDPOINT_PORT" in ''|*[!0-9]*) ENDPOINT_PORT=443 ;; esac

# The addresses the endpoint resolves to right now, space separated. getent
# honours /etc/hosts, which is where a box pins the endpoint to IPv4.
endpoint_addresses() {
    { timeout 3 getent ahosts "$ENDPOINT_HOST" 2>/dev/null || true; } | awk '!seen[$1]++ { printf "%s%s", (count++ ? " " : ""), $1 }'
}

source_address() {
    { ip -o route get "$1" 2>/dev/null || true; } | awk '{ for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit } }'
}

# One compact fragment describing every TCP connection to the endpoint:
# "conns=<count> | peer=... local=... state=... sendq=... rto=... | ...".
sample_connections() {
    if ! command -v ss >/dev/null 2>&1; then
        printf 'conns=unavailable'
        return 0
    fi
    { timeout 5 ss -tinH "dport = :$ENDPOINT_PORT" 2>/dev/null || true; } \
        | awk -v addresses="$1" -v port="$ENDPOINT_PORT" -v max="$MAX_SAMPLED_CONNECTIONS" '
            BEGIN {
                wanted_count = split(addresses, wanted, " ")
                key_count = split("rto backoff rtt cwnd bytes_sent bytes_acked bytes_retrans bytes_received unacked retrans lost notsent lastsnd lastrcv lastack delivery_rate", keys, " ")
                count = 0
                connections = ""
            }
            /^[^ \t]/ {
                is_kept = (wanted_count == 0)
                peer = $5
                address = substr(peer, 1, length(peer) - length(port) - 1)
                gsub(/^\[|\]$/, "", address)
                sub(/^::ffff:/, "", address)
                for (i = 1; i <= wanted_count; i++) if (address == wanted[i]) is_kept = 1
                header = "peer=" peer " local=" $4 " state=" $1 " sendq=" $3
                next
            }
            is_kept {
                is_kept = 0
                count++
                if (count > max) next
                split("", value)
                for (i = 1; i <= NF; i++) {
                    if ($i == "delivery_rate") {
                        value[$i] = $(i + 1)
                        i++
                        continue
                    }
                    colon = index($i, ":")
                    if (colon > 0) value[substr($i, 1, colon - 1)] = substr($i, colon + 1)
                }
                line = header
                for (i = 1; i <= key_count; i++) if (keys[i] in value) line = line " " keys[i] "=" value[keys[i]]
                connections = connections " | " line
            }
            END { printf "conns=%d%s", count, connections }
        '
}

# Sets io_read / io_written to the cumulative bytes the process recorded for a
# role has read and written (every descriptor: pipes, sockets and files), or
# to nothing when they cannot be read.
read_io_counters() {
    local pid="" key="" value=""
    io_read=""
    io_written=""
    pid="$(cat "$TD/$1.pid" 2>/dev/null)"
    if [ -z "$pid" ] || [ ! -r "/proc/$pid/io" ]; then
        return 0
    fi
    while read -r key value; do
        case "$key" in
            rchar:) io_read="$value" ;;
            wchar:) io_written="$value" ;;
        esac
    done 2>/dev/null < "/proc/$pid/io"
}

write_stall_report() {
    printf '%s %s\n' "$stall_count" "$longest_idle" > "$TD/stall.tmp" && mv -f "$TD/stall.tmp" "$TD/stall"
}

flush_path_trace() {
    local line=""
    [ -r "$TD/path_trace.out" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do echo "path_trace $line"; done < "$TD/path_trace.out"
    rm -f "$TD/path_trace.out"
}

# One bounded path trace per run of the script, with whichever tool the box
# happens to have; none installed means no trace. A trace cut short by its
# pipeline ending does not count, so a later stall may still get one.
start_path_trace() {
    local target="$1" tool=""
    if [ -z "$target" ] || [ -n "$trace_pid" ] || [ -e "$TD/path_trace.done" ]; then
        return 0
    fi
    if command -v mtr >/dev/null 2>&1; then
        tool=mtr
        timeout -k 2 "$PATH_TRACE_TIMEOUT_SECONDS" mtr -n -rwc 5 "$target" > "$TD/path_trace.out" 2>&1 &
    elif command -v tracepath >/dev/null 2>&1; then
        tool=tracepath
        timeout -k 2 "$PATH_TRACE_TIMEOUT_SECONDS" tracepath -n "$target" > "$TD/path_trace.out" 2>&1 &
    elif command -v traceroute >/dev/null 2>&1; then
        tool=traceroute
        timeout -k 2 "$PATH_TRACE_TIMEOUT_SECONDS" traceroute -n -w 2 -q 1 "$target" > "$TD/path_trace.out" 2>&1 &
    else
        return 0
    fi
    trace_pid=$!
    echo "path_trace_started object=$object tool=$tool target=$target"
}

# Collects the path trace once it has ended by itself.
reap_path_trace() {
    if [ -z "$trace_pid" ] || kill -0 "$trace_pid" 2>/dev/null; then
        return 0
    fi
    wait "$trace_pid" 2>/dev/null
    trace_pid=""
    : > "$TD/path_trace.done"
    flush_path_trace
}

sampler_stop() {
    if [ -n "$sleep_pid" ]; then
        # A sleep that has only just been started still carries this
        # subshell's signal handlers and can lose a TERM; it cannot lose a KILL.
        kill -KILL "$sleep_pid" 2>/dev/null
    fi
    reap_path_trace
    if [ -n "$trace_pid" ]; then
        kill "$trace_pid" 2>/dev/null
        wait "$trace_pid" 2>/dev/null
        flush_path_trace
    fi
    exit 0
}

# The sampler's TERM handler. While the interval sleep is being started its
# pid is not recorded yet, so a stop that arrives then waits for the pid: the
# sleep must not outlive the sampler.
sampler_on_term() {
    if [ "$is_starting_sleep" -eq 1 ]; then
        is_stop_pending=1
    else
        sampler_stop
    fi
}

# The sampler of one pipeline. A stall is an interval in which s5cmd moved
# less than the progress floor, in and out together; it is reported once,
# when it reaches the threshold, and nothing is done about it.
sampler_main() {
    object="$1"
    started_at=$SECONDS
    last_progress_at=$SECONDS
    last_moved=0
    idle=0
    longest_idle=0
    stall_count=0
    is_stalled=0
    sleep_pid=""
    is_starting_sleep=0
    is_stop_pending=0
    trace_pid=""
    addresses=""
    trap sampler_on_term TERM
    : > "$TD/sampler.ready"
    while kill -0 "$$" 2>/dev/null; do
        is_starting_sleep=1
        sleep "$SAMPLE_INTERVAL_SECONDS" &
        sleep_pid=$!
        is_starting_sleep=0
        if [ "$is_stop_pending" -eq 1 ]; then
            sampler_stop
        fi
        wait "$sleep_pid" 2>/dev/null
        sleep_pid=""
        if [ -z "$addresses" ]; then
            addresses="$(endpoint_addresses)"
        fi
        read_io_counters "$TRACKED_ROLE_S5CMD"
        s5cmd_read="$io_read"
        s5cmd_written="$io_written"
        read_io_counters "$TRACKED_ROLE_ZSTD"
        zstd_read="$io_read"
        zstd_written="$io_written"
        # Unreadable counters (s5cmd not started yet, or already gone) say
        # nothing either way: they neither count towards a stall nor end one.
        moved=$((${s5cmd_read:-0} + ${s5cmd_written:-0}))
        if [ -z "$s5cmd_written" ]; then
            last_progress_at=$SECONDS
        elif [ "$((moved - last_moved))" -ge "$PROGRESS_FLOOR_BYTES" ]; then
            if [ "$is_stalled" -eq 1 ]; then
                echo "stall_end object=$object stalled_s=$idle"
                is_stalled=0
            fi
            last_moved=$moved
            last_progress_at=$SECONDS
        fi
        idle=$((SECONDS - last_progress_at))
        if [ "$idle" -gt "$longest_idle" ]; then
            longest_idle=$idle
            write_stall_report
        fi
        if [ "$idle" -ge "$STALL_THRESHOLD_SECONDS" ] && [ "$is_stalled" -eq 0 ]; then
            is_stalled=1
            stall_count=$((stall_count + 1))
            write_stall_report
            addresses="$(endpoint_addresses)"
            first_address="${addresses%% *}"
            resolved="${addresses// /,}"
            echo "stall object=$object idle_s=$idle endpoint=$ENDPOINT_HOST:$ENDPOINT_PORT endpoint_addresses=${resolved:-unresolved} source_address=$(source_address "$first_address")"
            start_path_trace "$first_address"
        fi
        echo "sample object=$object elapsed_s=$((SECONDS - started_at)) idle_s=$idle s5cmd_read_bytes=${s5cmd_read:-unknown} s5cmd_written_bytes=${s5cmd_written:-unknown} zstd_read_bytes=${zstd_read:-unknown} zstd_written_bytes=${zstd_written:-unknown} $(sample_connections "$addresses")"
        reap_path_trace
    done
    sampler_stop
}

# Starts the sampler for the pipeline that follows. It runs in a subshell
# with the script's error handling switched off (an inherited ERR trap would
# mark the whole transfer failed) and none of the script's own descriptors.
start_sampler() {
    rm -f "$TD/$TRACKED_ROLE_S5CMD.pid" "$TD/$TRACKED_ROLE_ZSTD.pid" "$TD/stall" "$TD/stall.tmp" "$TD/sampler.ready" || true
    (
        trap - ERR
        set +Eeuo pipefail
        exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
        sampler_main "$1"
    ) &
    SAMPLER_PID=$!
}

# Ends the sampler and adds what it saw to the run's totals.
end_sampler() {
    local count="" longest=""
    if [ -n "$SAMPLER_PID" ]; then
        # Until the subshell has dropped this script's traps, a signal makes
        # it run them, and the ERR trap would mark the transfer failed. So the
        # sampler is signalled only once it reports its own handler in place.
        # The wait is bounded: a transfer directory removed under the script
        # takes that report with it.
        for _ in {1..400}; do
            [ ! -e "$TD/sampler.ready" ] || break
            kill -0 "$SAMPLER_PID" 2>/dev/null || break
            sleep 0.005 || true
        done
        kill "$SAMPLER_PID" 2>/dev/null || true
        wait "$SAMPLER_PID" 2>/dev/null || true
        SAMPLER_PID=""
    fi
    if [ -r "$TD/stall" ]; then
        read -r count longest < "$TD/stall" || true
    fi
    rm -f "$TD/stall" "$TD/stall.tmp" "$TD/sampler.ready" "$TD/$TRACKED_ROLE_S5CMD.pid" "$TD/$TRACKED_ROLE_ZSTD.pid" || true
    case "$count" in ''|*[!0-9]*) count=0 ;; esac
    case "$longest" in ''|*[!0-9]*) longest=0 ;; esac
    STALL_COUNT=$((STALL_COUNT + 10#$count))
    if [ "$((10#$longest))" -gt "$STALL_MAX_SECONDS" ]; then
        STALL_MAX_SECONDS=$((10#$longest))
    fi
}

# Ends the sampler of the pipeline that just finished and puts the run's
# totals into the pending status.
stop_sampler() {
    end_sampler
    status_kv "$STATUS_KEY_STALL_COUNT" "$STALL_COUNT"
    status_kv "$STATUS_KEY_STALL_MAX_SECONDS" "$STALL_MAX_SECONDS"
}

# The script's EXIT handler: a failed pipeline leaves through the ERR trap
# without reaching stop_sampler, so the sampler is ended here too.
transfer_diagnostics_on_exit() {
    local exit_status="$1"
    trap - ERR
    set +e
    end_sampler
    log_line "transfer_exit status=$exit_status stage=${STATUS_KV[STAGE]:-} elapsed_s=$SECONDS stall_count=$STALL_COUNT stall_max_s=$STALL_MAX_SECONDS error=${STATUS_KV[ERROR]:-}"
}
trap 'transfer_diagnostics_on_exit "$?"' EXIT

start_log_shipper
log_line "transfer_start endpoint=$ENDPOINT_HOST:$ENDPOINT_PORT"
"""


@pure
def render_transfer_diagnostics_lines(kind: TransferKind, settings: TransferDiagnosticsSettings) -> str:
    """The bash block a transfer script places right after the shared prelude.

    The script then brackets each pipeline with ``start_sampler <object>`` and
    ``stop_sampler``, and starts the pipeline's s5cmd and zstd through
    ``exec_tracked``. The block installs ``transfer_diagnostics_on_exit`` as
    the EXIT trap; a script that sets its own EXIT trap must call it there.
    """
    return (
        "# Transfer diagnostics: everything in this block only observes the transfer.\n"
        f"TRANSFER_KIND={kind.value}\n"
        f"TRANSFER_LOG_IDENTIFIER={TRANSFER_LOG_IDENTIFIER}\n"
        f"SAMPLE_INTERVAL_SECONDS={settings.sample_interval_seconds}\n"
        f"STALL_THRESHOLD_SECONDS={settings.stall_threshold_seconds}\n"
        f"PATH_TRACE_TIMEOUT_SECONDS={settings.path_trace_timeout_seconds}\n"
        f"MAX_SAMPLED_CONNECTIONS={_MAX_SAMPLED_CONNECTIONS}\n"
        f"PROGRESS_FLOOR_BYTES={_PROGRESS_FLOOR_BYTES}\n"
        f"TRACKED_ROLE_S5CMD={TRACKED_ROLE_S5CMD}\n"
        f"TRACKED_ROLE_ZSTD={TRACKED_ROLE_ZSTD}\n"
        f"STATUS_KEY_STALL_COUNT={STATUS_KEY_STALL_COUNT}\n"
        f"STATUS_KEY_STALL_MAX_SECONDS={STATUS_KEY_STALL_MAX_SECONDS}\n" + _DIAGNOSTICS_BODY.lstrip("\n")
    )
