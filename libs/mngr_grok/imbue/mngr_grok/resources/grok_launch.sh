#!/usr/bin/env bash
# The launch_* variables are assigned by the sourced launch.env.
# shellcheck disable=SC2154
#
# grok_launch.sh -- start grok for an mngr agent.
#
# Usage: grok_launch.sh <grok command words...>
#
# The words are the agent's configured command, cli_args and agent_args. The script resumes the
# agent's session or starts it under the agent's session id, appending mngr's flags and the session
# arguments after the words. If that first attempt exits non-zero before grok's SessionStart hook
# ran, it starts once more in a fresh session.
#
# Settings come from $MNGR_AGENT_STATE_DIR/plugin/grok/launch.env, rendered at provision.

set -euo pipefail

state_dir="${MNGR_AGENT_STATE_DIR:?MNGR_AGENT_STATE_DIR is not set}"
plugin_dir="$state_dir/plugin/grok"

# shellcheck source=/dev/null
. "$plugin_dir/launch.env"

_MNGR_LOG_TYPE="grok_launch"
_MNGR_LOG_SOURCE="logs/grok_launch"
_MNGR_LOG_FILE="$state_dir/events/logs/grok_launch/events.jsonl"
# shellcheck source=/dev/null
source "$state_dir/commands/mngr_log.sh"

if [ "$#" -eq 0 ]; then
    echo "grok_launch.sh: no grok command given" >&2
    exit 2
fi

cd "$launch_work_dir"

# One `<session id> <prompt id>` line per run marker a killed grok left. Listed while its turn is still recorded:
# a streamer left running starts a turn for an unlisted marker that has none.
: > "$plugin_dir/stale_runs.tmp"
for run_marker in "$launch_grok_home"/agent-host/sessions/*/grok-started-run; do
    if [ -f "$run_marker" ]; then
        printf '%s %s\n' "$(basename "$(dirname "$run_marker")")" "$(cat "$run_marker")" >> "$plugin_dir/stale_runs.tmp"
    fi
done
mv "$plugin_dir/stale_runs.tmp" "$plugin_dir/stale_runs"
# Nothing is in flight before grok starts, so every marker and lock a previous process left is stale.
rm -f "$state_dir/active" "$state_dir/permissions_waiting" "$state_dir/grok_session_started"
rm -rf "$plugin_dir/turns" "$plugin_dir/subagents" "$state_dir/.common_transcript_convert.lock"
touch "$state_dir/grok_process_started"

( env -u GROK_AGENT bash "$MNGR_AGENT_STATE_DIR/commands/grok_background_tasks.sh" "$(tmux display-message -p -t "$TMUX_PANE" '#{session_name}')" ) &

new_session_id() {
    python3 -I -c 'import uuid; print(uuid.uuid4())'
}

read_optional_file() {
    if [ -f "$1" ]; then
        cat "$1"
    fi
}

# A session grok resumes: one mngr's hook saw start, or one the grok home's session store holds.
is_session_resumable() {
    if [ -f "$plugin_dir/roots" ] && grep -qxF -- "$1" "$plugin_dir/roots"; then
        return 0
    fi
    [ -f "$launch_grok_home/agent-host/sessions/$1/meta.json" ]
}

run_grok() {
    if [ "$launch_is_auth_shared" = "true" ]; then
        set -- "GROK_AUTH_PATH=${GROK_AUTH_PATH:-$launch_user_auth_path}" "$@"
    fi
    set -- ${launch_pinned_environment[@]+"${launch_pinned_environment[@]}"} "$@"
    local removed_name
    for removed_name in ${launch_removed_environment[@]+"${launch_removed_environment[@]}"}; do
        set -- -u "$removed_name" "$@"
    done
    env "$@"
}

session_id="$(read_optional_file "$plugin_dir/session_id")"
if [ -z "$session_id" ]; then
    session_id="$(new_session_id)"
fi

if is_session_resumable "$session_id"; then
    launch_mode="resume"
else
    launch_mode="new"
fi

if [ -n "$launch_model" ]; then
    set -- "$@" -m "$launch_model"
fi
if [ -n "$launch_reasoning_effort" ]; then
    set -- "$@" --reasoning-effort "$launch_reasoning_effort"
fi
role_prompt="$(read_optional_file "$plugin_dir/role_prompt.md")"
if [ -n "$role_prompt" ]; then
    set -- "$@" "--rules=$role_prompt"
fi

log_info "Launching grok ($launch_mode) with session $session_id"
first_attempt_status=0
case "$launch_mode" in
    resume)
        run_grok "$@" --resume "$session_id" || first_attempt_status=$?
        ;;
    new)
        run_grok "$@" --session-id "$session_id" || first_attempt_status=$?
        ;;
    *)
        echo "grok_launch.sh: unknown launch mode $launch_mode" >&2
        exit 70
        ;;
esac

# A grok that reached SessionStart owns its session; a non-zero exit then is not a launch failure.
if [ "$first_attempt_status" -eq 0 ] || [ -e "$state_dir/grok_session_started" ]; then
    exit "$first_attempt_status"
fi

fresh_session_id="$(new_session_id)"
log_warn "grok ($launch_mode) exited with status $first_attempt_status before SessionStart; starting fresh session $fresh_session_id"
echo "grok exited with status $first_attempt_status before its session started; starting a fresh session" >&2
run_grok "$@" --session-id "$fresh_session_id"
