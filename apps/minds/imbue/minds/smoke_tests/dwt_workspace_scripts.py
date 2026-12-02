"""The text the smoke suite runs inside a workspace to check it there: its CPU at rest, then
default-workspace-template's CI suites.

Nothing here runs in the suite's own process: all of it is executed in the workspace.
:mod:`imbue.minds.smoke_tests.idle_cpu` and :mod:`imbue.minds.smoke_tests.dwt_suites` fill in the per-run parts.
"""

from typing import Final

OFFLOAD_CONFIG_GLOB: Final[str] = "offload-modal*.toml"
# Prints every offload config at the repo root as one JSON object, file name to text.
READ_OFFLOAD_CONFIGS_COMMAND: Final[str] = (
    "python3 -c 'import glob, json; print(json.dumps("
    '{path: open(path, encoding="utf-8").read() for path in sorted(glob.glob("' + OFFLOAD_CONFIG_GLOB + '"))}))'
    "'"
)

# The runner's fixed part. The variables above it are set per run; one ``run_group`` line per group follows it.
RUNNER_FUNCTIONS: Final[str] = r"""
# A fresh workspace installs its browser stack in env-converge, a one-shot
# supervisord program that does not hold up boot; the suites expect what it installs.
wait_for_env_converge() {
    local deadline status_line
    deadline=$(( $(date +%s) + env_converge_wait_seconds ))
    while :; do
        status_line=$(supervisorctl status env-converge 2>&1 || true)
        case "$status_line" in
            *RUNNING*|*STARTING*) ;;
            *) break ;;
        esac
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "env-converge was still running after ${env_converge_wait_seconds}s; running the suites anyway"
            break
        fi
        sleep 10
    done
    printf '%s\n' "$status_line" > "$results_dir/env-converge-status.txt"
}

# One run of the group, then reruns of only its failed tests (pytest's --lf)
# while tests fail and retries remain: offload's retry of a group's failures.
run_group() {
    local suite="$1" group="$2" retry_count="$3" command_line="$4"
    local group_dir="$results_dir/$suite/$group" attempt=1 exit_code
    mkdir -p "$group_dir"
    while :; do
        if [ "$attempt" -eq 1 ]; then set --; else set -- --lf --lfnf=none; fi
        echo "Running the $suite suite's $group group, attempt $attempt"
        bash -c "$command_line \"\$@\"" "$suite-$group" -o junit_family=xunit1 \
            --junitxml="$group_dir/attempt-$attempt.xml" "$@" > "$group_dir/attempt-$attempt.log" 2>&1 < /dev/null
        exit_code=$?
        echo "$exit_code" > "$group_dir/attempt-$attempt.exit"
        # pytest exits 1 exactly when tests failed, the one outcome a retry can change.
        if [ "$exit_code" -ne 1 ] || [ "$attempt" -gt "$retry_count" ]; then
            return 0
        fi
        attempt=$((attempt + 1))
    done
}

wait_for_env_converge
cd "$repo_root" || exit 1
"""

# Runs under the workspace's plain python3 with the proc root, the cgroup dir, the settle and the window as
# arguments, and prints the two walks as one JSON object shaped like ``IdleCpuWalks``.
IDLE_CPU_PROGRAM: Final[str] = r"""
import json
import os
import sys
import time

proc_root, cgroup_dir = sys.argv[1], sys.argv[2]
settle_seconds, window_seconds = float(sys.argv[3]), float(sys.argv[4])


def walk():
    processes = []
    for name in os.listdir(proc_root):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat")) as stat_file:
                stat = stat_file.read()
            with open(os.path.join(proc_root, name, "cmdline"), "rb") as cmdline_file:
                cmdline = cmdline_file.read()
        except OSError:
            continue
        head, _, rest = stat.rpartition(")")
        fields = rest.split()
        if len(fields) < 15:
            continue
        command = cmdline.replace(b"\0", b" ").decode(errors="replace").strip() or head.partition("(")[2]
        processes.append(
            {
                "pid": int(name),
                "ppid": int(fields[1]),
                "ticks": sum(int(fields[index]) for index in (11, 12, 13, 14)),
                "command": command[:200],
            }
        )
    return processes


try:
    with open(os.path.join(cgroup_dir, "cpu.max")) as cpu_max_file:
        cpu_max = cpu_max_file.read().strip()
except OSError:
    cpu_max = None

time.sleep(settle_seconds)
before = walk()
started = time.monotonic()
time.sleep(window_seconds)
after = walk()
print(
    json.dumps(
        {
            "clk_tck": os.sysconf("SC_CLK_TCK"),
            "cpu_count": os.cpu_count() or 1,
            "cpu_max": cpu_max,
            "self_pid": os.getpid(),
            "elapsed_seconds": time.monotonic() - started,
            "before": before,
            "after": after,
        }
    )
)
"""
