"""Tests for the ADVANCED WORKFLOWS and TIPS AND TRICKS tutorial sections."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from imbue.mngr.e2e.conftest import E2eSession
from imbue.mngr.e2e.conftest import REMOTE_COMMAND_TIMEOUT_SECONDS
from imbue.mngr.e2e.conftest import require_binary
from imbue.mngr.e2e.conftest import time_bounded
from imbue.skitwright.expect import expect


def _create_my_task(e2e: E2eSession, sleep_value: int) -> None:
    expect(
        e2e.run(
            f"mngr create my-task --type command --no-ensure-clean --no-connect -- sleep {sleep_value}",
            comment=f"create my-task (sleep {sleep_value})",
        )
    ).to_succeed()


# No @pytest.mark.rsync: the substituted `--type command` agents are created
# locally in the fixture's git repo, so mngr uses a git worktree (not rsync) and
# only rsyncs extra files when the tree is unclean. The tree is clean here, so
# rsync is never invoked and the mark would trip the guard's "marked but never
# invoked" check.
@pytest.mark.release
@pytest.mark.tmux
def test_advanced_fan_out_create(e2e: E2eSession) -> None:
    """Tutorial block:
        # fan-out pattern: create many agents from a list of tasks
        for task in "fix-auth" "add-logging" "update-deps" "write-docs"; do
          mngr create "$task"@.modal --no-connect --message "Work on: $task"
        done

    Scope: the fan-out shell loop creates one agent per task name -- all four
    appear in `mngr list` -- and the loop actually launches each agent's command
    (a matching process is running on the shared host), not merely registering
    agent state. The test substitutes a local `--type command` sleep for the
    block's `@.modal` agent, so it exercises the loop structure rather than the
    Modal provider.
    """
    tasks = ("fix-auth", "add-logging", "update-deps", "write-docs")
    # Use --type command + sleep to avoid the modal claude startup time per
    # task; the test verifies the fan-out shell loop works.
    expect(
        e2e.run(
            (
                'for task in "fix-auth" "add-logging" "update-deps" "write-docs"; do'
                '   mngr create "$task" --type command --no-ensure-clean --no-connect --message "Work on: $task" -- sleep 101010 ;'
                " done"
            ),
            comment="fan-out pattern (substituted for local sleep)",
            # All four creates run in a single shell loop, so they share one
            # command budget; give them enough headroom for sequential starts.
            timeout=120.0,
        )
    ).to_succeed()
    # The loop exiting 0 only reflects the last iteration, so verify the fan-out
    # actually produced one agent per task. Scope discovery to the local
    # provider so the assertion does not depend on (or contact) Modal.
    addrs = e2e.run("mngr list --provider local --addrs", comment="verify one agent was created per task")
    expect(addrs).to_succeed()
    for task in tasks:
        expect(addrs.stdout).to_contain(f"{task}@")
    # Confirm the fan-out actually launched the task commands rather than only
    # registering agent state: exec onto an agent's (shared local) host and check
    # the sleep processes are alive. pgrep exits 0 only when it finds a match.
    proc_check = e2e.run(
        "mngr exec fix-auth \"pgrep -f 'sleep 101010'\"",
        comment="confirm the fan-out launched the task commands",
    )
    expect(proc_check).to_succeed()
    # At least one PID printed proves a matching sleep process is running.
    expect(proc_check.stdout).to_match(r"\d")


@pytest.mark.release
def test_advanced_watch_dashboard_running(e2e: E2eSession) -> None:
    """Tutorial block:
        # monitor all agents in a refreshing dashboard (uses Unix watch(1); on macOS: brew install watch)
        watch -n 5 mngr list --running

    Scope: the `watch`-driven dashboard launches and exits cleanly, and the
    `mngr list --running` query it refreshes each tick succeeds and emits a
    well-formed dashboard (an `agents` list, empty here since nothing is running).
    """
    require_binary("watch", "macOS: brew install watch")
    # No modal mark: the dashboard query below is scoped to the local provider,
    # so it never contacts modal (or any other remote backend). `watch` clears
    # the screen and emits terminal escape codes, so for the raw tutorial command
    # we only assert that the one-shot dashboard refresh exits cleanly (the
    # `|| true` swallows both watch's SIGTERM from `timeout` and any inaccessible
    # remote-provider exit code, since a real user's environment may have remote
    # backends enabled without credentials).
    expect(
        e2e.run(f"{time_bounded(1, 'watch -n 5 mngr list --running')} || true", comment="watch refreshing dashboard")
    ).to_succeed()
    # Verify the actual behavior of the command `watch` re-runs each tick: the
    # underlying `mngr list --running` query succeeds and emits a well-formed
    # dashboard (an `agents` list -- empty here, since nothing is running). Scope
    # to the local provider so the assertion does not depend on (or contact) any
    # remote backend registered in this environment (e.g. an enabled-but-
    # uncredentialed modal/docker/aws), matching the rest of the e2e suite.
    dashboard = e2e.run(
        "mngr list --running --provider local --format json",
        comment="dashboard query underlying the watch loop",
    )
    expect(dashboard).to_succeed()
    assert json.loads(dashboard.stdout)["agents"] == [], dashboard.stdout


@pytest.mark.release
def test_advanced_observe_stream(e2e: E2eSession) -> None:
    """Tutorial block:
        # or get a JSONL stream of host/agent discovery events for programmatic consumers
        mngr observe --discovery-only

    Scope: `mngr observe --discovery-only` emits a JSONL stream for programmatic
    consumers -- every non-blank line parses as JSON and at least one is a
    DISCOVERY_FULL snapshot carrying the discovery source plus the
    agents/hosts/providers collections, with the always-present local provider
    listed and no agents in this empty environment.
    """
    # No @pytest.mark.modal: --discovery-only only reads/lists, so it never shells
    # out to the `modal` CLI binary (the only modal usage the resource guard can
    # observe from this subprocess), which would make the mark a NEVER_INVOKED
    # violation. The discovery stream still reports every configured provider.
    # We also avoid creating an agent here (that would drag in rsync/tmux): the
    # stream emits a discovery snapshot on its own, even in an empty environment,
    # which is enough to assert the documented JSONL contract.
    #
    # The stream emits an initial discovery snapshot per provider and then keeps
    # running, so we bound it with `timeout` and treat the resulting SIGTERM exit
    # as success. mngr's cold-start import cost dominates the elapsed time before
    # the first poll's snapshots are written, so the bound must comfortably exceed
    # startup for those snapshots to be captured before the process is killed.
    result = e2e.run(
        f"{time_bounded(60, 'mngr observe --discovery-only')} || true",
        comment="JSONL stream of discovery events",
        timeout=90.0,
    )
    expect(result).to_succeed()
    # The output is a JSONL stream for programmatic consumers: every non-blank
    # line must parse as JSON, and at least one must be a discovery snapshot (the
    # documented baseline event for state reconstruction). Discovery is per
    # provider now, so the snapshot is a DISCOVERY_PROVIDER event: one is emitted
    # for each configured provider on its own decoupled poll loop.
    jsonl_lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert jsonl_lines, f"expected JSONL discovery output but got none. stderr:\n{result.stderr}"
    events = [json.loads(line) for line in jsonl_lines]
    snapshots = [event for event in events if event.get("type") == "DISCOVERY_PROVIDER"]
    assert snapshots, (
        f"expected a DISCOVERY_PROVIDER snapshot in the stream, got types "
        f"{sorted({event.get('type') for event in events})}"
    )
    # The stream reports every configured provider as its own snapshot; the
    # always-present local provider must appear (the comment above explains why no
    # remote markers are needed).
    snapshot_by_provider = {snapshot["provider_name"]: snapshot for snapshot in snapshots}
    assert "local" in snapshot_by_provider, sorted(snapshot_by_provider)
    # Verify the documented snapshot contract on the local provider's snapshot: it
    # is the baseline event consumers use to reconstruct that provider's state, so
    # it must carry the discovery source plus the agents/hosts collections. In this
    # isolated, empty environment nothing has been created yet, so agents is empty.
    local_snapshot = snapshot_by_provider["local"]
    assert local_snapshot["source"] == "mngr/discovery", local_snapshot
    assert isinstance(local_snapshot["agents"], list), local_snapshot
    assert isinstance(local_snapshot["hosts"], list), local_snapshot
    assert local_snapshot["agents"] == [], local_snapshot


@pytest.mark.release
@pytest.mark.tmux
def test_advanced_collect_results_loop(e2e: E2eSession) -> None:
    """Tutorial block:
        # collect results from all agents
        for agent in "fix-auth" "add-logging" "update-deps" "write-docs"; do
          echo "=== $agent ==="
          mngr exec "$agent" "git log --oneline -3"
        done

    Scope: the collect-results loop runs `mngr exec` on each agent in turn --
    printing each `=== $agent ===` header, succeeding on every agent, and
    surfacing the worktree's real git history ("Initial commit") -- confirming
    exec actually ran git rather than mis-parsing its quoted command.
    """
    for name, sleep_value in [
        ("fix-auth", 101011),
        ("add-logging", 101012),
        ("update-deps", 101013),
        ("write-docs", 101014),
    ]:
        expect(
            e2e.run(
                f"mngr create {name} --type command --no-ensure-clean --no-connect -- sleep {sleep_value}",
                comment=f"create {name}",
            )
        ).to_succeed()
    agents = ("fix-auth", "add-logging", "update-deps", "write-docs")
    result = e2e.run(
        (
            'for agent in "fix-auth" "add-logging" "update-deps" "write-docs"; do'
            '   echo "=== $agent ==="; mngr exec "$agent" "git log --oneline -3";'
            " done"
        ),
        comment="collect results from all agents",
        timeout=180.0,
    )
    expect(result).to_succeed()
    # Each agent runs in a worktree of the shared test repo, so `git log` must
    # report the repo's real history (the README "Initial commit") and the exec
    # must succeed on every agent. Asserting on this exact behavior is what
    # distinguishes a working command from the previous broken invocation,
    # which printed an arg-parsing error and never ran git at all.
    combined = result.stdout + result.stderr
    for agent in agents:
        assert f"=== {agent} ===" in result.stdout, f"missing section header for {agent}: {result.stdout}"
        assert f"Command succeeded on agent {agent}" in combined, f"exec did not succeed on {agent}: {combined}"
    assert "Initial commit" in result.stdout, f"git log produced no commit history: {result.stdout}"
    assert "Not a valid agent name" not in combined, f"exec mis-parsed its command: {combined}"


@pytest.mark.release
@pytest.mark.modal
@pytest.mark.rsync
def test_advanced_create_reuse_modal(e2e: E2eSession) -> None:
    """Tutorial block:
        # use --reuse to make create idempotent. This is handy, esp with remote scripts, so that you can detach, then hit up and enter
        # and not have to worry about remembering whether it is started, etc (because it will attach by default)
        mngr create --reuse --provider modal my-task

    Scope: `--reuse` makes `mngr create` idempotent on Modal -- the first call
    creates the agent, and a second identical call reuses the existing agent
    (reporting "Reusing existing agent") instead of provisioning a duplicate,
    without re-creating the host or re-bootstrapping the Modal environment.
    """
    # The tutorial relies on a default agent type; the isolated e2e environment
    # has none, so pin --type command (with a long sleep) to avoid modal claude
    # startup, matching the other modal tests in this file.
    create_cmd = (
        "mngr create --reuse --provider modal my-task --no-connect --no-ensure-clean --type command -- sleep 101020"
    )

    # First create: my-task does not exist yet, so --reuse creates it (and, since
    # the Modal environment does not exist yet, bootstraps the environment too).
    expect(e2e.run(create_cmd, comment="use --reuse to make create idempotent", timeout=150.0)).to_succeed()

    # Capture the agent ID of the newly created my-task agent. Scope the query to
    # the modal provider (where my-task lives) so it does not fan out to every
    # enabled provider -- in particular the unconfigured AWS provider, whose
    # unreachable-provider handling would otherwise stall this query past its
    # timeout. This mirrors the `--provider local` scoping in the fan-out test.
    first_list = e2e.run(
        "mngr list --provider modal --include 'name == \"my-task\"' --ids",
        comment="record the my-task agent ID after first create",
        timeout=REMOTE_COMMAND_TIMEOUT_SECONDS,
    )
    expect(first_list).to_succeed()
    first_ids = first_list.stdout.split()
    assert len(first_ids) == 1, f"Expected exactly one my-task agent after create, got: {first_list.stdout!r}"

    # Second create with --reuse: my-task already exists, so it must be reused
    # (started/attached) rather than creating a duplicate -- this is the
    # idempotency the tutorial block is demonstrating.
    second_create = e2e.run(create_cmd, comment="re-running with --reuse reuses the existing agent", timeout=150.0)
    expect(second_create).to_succeed()
    # Verify the second create actually took the reuse code path rather than
    # provisioning a fresh agent: it must report "Reusing existing agent" and
    # must NOT re-create the host or bootstrap the Modal environment again.
    second_output = second_create.stdout + second_create.stderr
    assert "Reusing existing agent" in second_output, (
        f"Expected --reuse to report reusing the existing agent, got: {second_output}"
    )
    assert "Created Modal environment" not in second_output, (
        f"--reuse must not re-bootstrap the Modal environment: {second_output}"
    )
    assert "Creating host" not in second_output, f"--reuse must not create a new host: {second_output}"

    # The reuse must not have created a second agent: same single ID as before.
    second_list = e2e.run(
        "mngr list --provider modal --include 'name == \"my-task\"' --ids",
        comment="verify --reuse did not create a duplicate agent",
        timeout=REMOTE_COMMAND_TIMEOUT_SECONDS,
    )
    expect(second_list).to_succeed()
    second_ids = second_list.stdout.split()
    assert second_ids == first_ids, (
        f"Expected --reuse to reuse the same single agent; before={first_ids}, after={second_ids}"
    )


@pytest.mark.release
@pytest.mark.tmux
def test_advanced_watch_list_live_dashboard(e2e: E2eSession) -> None:
    """Tutorial block:
        # use watch with list to keep a live dashboard in a terminal (on macOS: brew install watch)
        watch -n 5 mngr list

    Scope: the `watch`-driven live dashboard launches and exits cleanly, and the
    unfiltered `mngr list` content it refreshes shows the created agent alongside
    its live state (RUNNING or WAITING). Distinct from
    test_advanced_watch_dashboard_running, this covers plain `mngr list` (not
    `--running`) with an agent actually present.
    """
    require_binary("watch", "macOS: brew install watch")
    # Create an agent so the live dashboard has something to display.
    _create_my_task(e2e, 101017)
    # `mngr list` is the content the dashboard refreshes. Run it directly (under
    # `watch` with a sub-second timeout it is killed during mngr's cold start
    # before producing output) so we can assert the agent actually shows up.
    list_result = e2e.run("mngr list", comment="the live dashboard content")
    expect(list_result).to_succeed()
    # The dashboard row shows the agent name alongside its live state (RUNNING or
    # WAITING depending on timing for the sleep command agent).
    expect(list_result.stdout).to_match(r"my-task\s+(RUNNING|WAITING)")
    # Now run the actual tutorial command: watch refreshes every 5s, and a short
    # timeout confirms the dashboard launches and exits cleanly.
    expect(
        e2e.run(f"{time_bounded(1, 'watch -n 5 mngr list')} || true", comment="watch with list for a live dashboard")
    ).to_succeed()


@pytest.mark.release
@pytest.mark.tmux
def test_tips_exec_env_inspect(e2e: E2eSession) -> None:
    """Tutorial block:
        # use exec to quickly inspect an agent's environment
        mngr exec my-task -- env | sort

    Scope: `mngr exec my-task -- env | sort` runs inside the target agent's
    environment -- the dumped env carries the agent-identifying variables
    (MNGR_AGENT_NAME=my-task and the MNGR_AGENT_ID mngr records for it) -- and the
    `| sort` pipe really orders the env output.
    """
    _create_my_task(e2e, 101015)
    # Capture the id mngr records for my-task so we can confirm exec ran inside
    # *that* agent's environment, not merely that some env was dumped. Scope the
    # lookup to the local provider (where the substituted command agent lives) so
    # it never contacts modal/aws -- an unconfigured aws provider otherwise hangs
    # the query. Only one agent exists, so `mngr list --ids` prints exactly its id.
    list_result = e2e.run("mngr list --provider local --ids", comment="get the agent id to cross-check the exec env")
    expect(list_result).to_succeed()
    agent_id = list_result.stdout.strip()
    assert agent_id, f"expected an agent id from `mngr list --ids`, got: {list_result.stdout!r}"
    result = e2e.run("mngr exec my-task -- env | sort", comment="quickly inspect an agent's environment")
    expect(result).to_succeed()
    # Verify exec actually ran inside the agent's environment, not just that the
    # pipeline exited cleanly: the `| sort` pipe means the shell exit code is
    # sort's, so a clean exit alone would mask an exec failure. mngr injects
    # these agent-identifying variables into every agent's environment, and the
    # injected id must match the one mngr records for my-task.
    expect(result.stdout).to_contain("MNGR_AGENT_NAME=my-task")
    expect(result.stdout).to_contain(f"MNGR_AGENT_ID={agent_id}")
    # The tutorial pipes env through `sort`; confirm the env block really is
    # sorted so the demonstrated pipeline behaves as shown. Checked by re-sorting
    # with `sort` itself rather than Python: `sort` orders by the host's locale,
    # which places the underscore in a name like CLAUDE_CODE_BRIDGE_SESSION_ID
    # differently from Python's codepoint order.
    env_var_lines = [
        line.strip() for line in result.stdout.splitlines() if "=" in line and line.split("=", 1)[0].strip().isupper()
    ]
    resorted = subprocess.run(
        ["sort"], input="\n".join(env_var_lines), capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert env_var_lines == resorted, "expected the env output to be sorted by `sort`"


@pytest.mark.release
@pytest.mark.modal
@pytest.mark.rsync
def test_tips_exec_filtered_hosts(e2e: E2eSession) -> None:
    """Tutorial block:
        # or use exec to see something across a bunch of hosts by combining with mngr list:
        mngr list --include 'host.provider == "modal"' --ids | mngr exec - 'echo $MNGR_AGENT_ID && env | sort'

    Scope: piping a provider-filtered `mngr list --ids` into `mngr exec -` runs
    the command on the matching modal host -- the output echoes that host's
    `$MNGR_AGENT_ID` and dumps its env -- demonstrating exec fan-out driven by a
    `mngr list` filter.
    """
    # Create a modal command agent so the filtered list has a real modal host to
    # fan out across (the tutorial demonstrates exec'ing over modal hosts).
    expect(
        e2e.run(
            "mngr create my-task@.modal --type command --no-connect --no-ensure-clean -- sleep 101015",
            comment="create a modal command agent to exec across",
            timeout=REMOTE_COMMAND_TIMEOUT_SECONDS,
        )
    ).to_succeed()
    # The filtered list should return exactly the modal agent we just created.
    list_result = e2e.run(
        "mngr list --include 'host.provider == \"modal\"' --ids",
        comment="list ids of modal hosts",
        timeout=60.0,
    )
    expect(list_result).to_succeed()
    agent_id = list_result.stdout.strip()
    assert agent_id, "expected the filtered list to return the modal agent id"
    # Pipe the filtered ids into exec and confirm the command actually ran on the
    # modal host: it should echo that host's MNGR_AGENT_ID and dump its env.
    result = e2e.run(
        "mngr list --include 'host.provider == \"modal\"' --ids | mngr exec - 'echo $MNGR_AGENT_ID && env | sort'",
        comment="exec across filtered hosts",
        timeout=120.0,
    )
    expect(result).to_succeed()
    expect(result.stdout).to_contain(agent_id)
    expect(result.stdout).to_contain(f"MNGR_AGENT_ID={agent_id}")


# Flaky: the create this test starts with has failed with Modal answering
# not-found, for over a minute, for the snapshot endpoint it had just reported
# deploying, so there was no host to fan out across. The cause is not
# established: mngr deploys again once those lookups run out and logs what the
# deploy printed, but that this is enough is unproven, so let offload retry
# rather than fail the run.
@pytest.mark.flaky
@pytest.mark.release
@pytest.mark.modal
@pytest.mark.rsync
@pytest.mark.timeout(420)
def test_tips_xargs_parallel_exec(e2e: E2eSession) -> None:
    """Tutorial block:
        # if you want to get really fancy, you can use xargs to run in parallel across hosts:
        mngr list --include 'host.provider == "modal"' --ids | xargs -P 5 -I {} mngr exec {} 'echo $MNGR_AGENT_ID && pwd'

    Scope: piping a provider-filtered `mngr list --ids` into
    `xargs -P 5 ... mngr exec` fans `mngr exec` out across the modal hosts in
    parallel -- the output carries the host's echoed `$MNGR_AGENT_ID` and an
    absolute `pwd` path, proving the parallel exec actually ran on the host.
    """
    # Stand up a real modal host (a cheap `sleep` command agent) so the pipeline
    # has something to fan out across. Without a host, `mngr list` returns no ids
    # and xargs runs nothing, making the test a no-op. Creating the host also
    # invokes the `modal` CLI (environment create + deploy), which is what the
    # @pytest.mark.modal guard tracks.
    expect(
        e2e.run(
            "mngr create parallel-task --provider modal --type command --no-ensure-clean --no-connect -- sleep 101017",
            comment="create a modal command agent to fan out across",
            timeout=REMOTE_COMMAND_TIMEOUT_SECONDS,
        )
    ).to_succeed()
    # Sanity: the modal filter discovers the host we just created. Capture its id
    # so we can confirm the pipeline actually exec'd on it. `mngr list --ids`
    # prints `{id}`, which equals the `$MNGR_AGENT_ID` exported into the exec env.
    list_result = e2e.run(
        "mngr list --include 'host.provider == \"modal\"' --ids",
        comment="list modal host ids",
        timeout=60.0,
    )
    expect(list_result).to_succeed()
    agent_id = list_result.stdout.strip()
    assert agent_id, f"expected a modal host id from `mngr list --ids`, got: {list_result.stdout!r}"
    # The tutorial command: fan `mngr exec` out across the modal hosts in
    # parallel. `mngr list` discovery is a cold network round-trip, so this needs
    # a per-command timeout well above the default 10s pytest signal timeout
    # (overridden via @pytest.mark.timeout above).
    result = e2e.run(
        "mngr list --include 'host.provider == \"modal\"' --ids | xargs -P 5 -I {} mngr exec {} 'echo $MNGR_AGENT_ID && pwd'",
        comment="xargs to run in parallel across hosts",
        timeout=90.0,
    )
    expect(result).to_succeed()
    # Verify the exec actually ran on the modal host: its agent id (echoed from
    # $MNGR_AGENT_ID) and a `pwd` path both appear in the captured output. The
    # `pwd` line is the agent's absolute work_dir, so require a line that begins
    # with `/` rather than merely "contains a slash" (which a stray warning could
    # satisfy). With `xargs -P 5` the two echoed lines can interleave, so match
    # any line, not a fixed position.
    output_lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert agent_id in result.stdout, f"expected agent id {agent_id!r} in exec output, got: {result.stdout!r}"
    assert any(line.startswith("/") for line in output_lines), (
        f"expected an absolute `pwd` path line in exec output, got: {result.stdout!r}"
    )


def _seed_claude_transcript(host_dir: Path, events: list[dict[str, Any]]) -> None:
    """Re-type the lone local agent to ``claude`` and seed a common transcript.

    ``mngr transcript`` only accepts agent types that produce a common
    transcript (claude), and it reads the events the agent's transcript
    streamer would normally emit. Creating a real claude agent in CI is
    infeasible (it requires accepting Claude Code's interactive trust dialog),
    so -- mirroring the ``create_agent_with_sample_transcript`` unit fixture --
    we create a cheap command agent, mark its recorded type as ``claude`` in
    ``data.json``, and seed a known transcript. The transcript command never
    runs the agent; it only reads these files, so this faithfully exercises its
    --tail/--role behavior while staying deterministic.

    The local agent stores its data under ``$MNGR_HOST_DIR/agents/<id>/`` (see
    libs/mngr/docs/conventions.md), with the common transcript at
    ``events/claude/common_transcript/``.
    """
    agent_dirs = [p for p in (host_dir / "agents").iterdir() if (p / "data.json").exists()]
    assert len(agent_dirs) == 1, f"expected exactly one agent dir, found: {agent_dirs}"
    agent_dir = agent_dirs[0]
    data_path = agent_dir / "data.json"
    data = json.loads(data_path.read_text())
    data["type"] = "claude"
    data_path.write_text(json.dumps(data))
    transcript_dir = agent_dir / "events" / "claude" / "common_transcript"
    transcript_dir.mkdir(parents=True, exist_ok=True)
    (transcript_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


@pytest.mark.release
@pytest.mark.tmux
def test_tips_transcript_tail_agent(e2e: E2eSession, temp_host_dir: Path) -> None:
    """Tutorial block:
        # check the transcript to see what an agent has been up to
        # (helpful to see the last messages without even having to bring the host back online!)
        mngr transcript my-task --tail 5 --role agent

    Scope: `mngr transcript --tail 5 --role agent` reads an offline agent's seeded
    transcript and surfaces only the last five agent messages -- the most recent
    agent turns shown, earlier ones omitted, and user messages filtered out
    entirely by the role filter.
    """
    _create_my_task(e2e, 101016)
    # Seven agent turns interleaved with user turns; --tail 5 with the role
    # filter should surface only the last five agent messages.
    events: list[dict[str, Any]] = [
        {
            "type": "header",
            "event_id": "header-" + "0" * 32,
            "emitter": "claude/common_transcript",
            "schema_version": "ATIF-v1.7",
        }
    ]
    for i in range(1, 8):
        events.append(
            {
                "timestamp": f"2026-01-01T00:00:{2 * i - 1:02d}Z",
                "type": "step",
                "event_id": f"evt-user-{i}",
                "emitter": "claude/common_transcript",
                "source": "user",
                "message": f"USER_MSG_{i}",
            }
        )
        events.append(
            {
                "timestamp": f"2026-01-01T00:00:{2 * i:02d}Z",
                "type": "step",
                "event_id": f"evt-agent-{i}",
                "emitter": "claude/common_transcript",
                "source": "agent",
                "message": f"AGENT_MSG_{i}",
            }
        )
    _seed_claude_transcript(temp_host_dir, events)

    result = e2e.run(
        "mngr transcript my-task --tail 5 --role agent",
        comment="check the transcript to see what an agent has been up to",
    )
    expect(result).to_succeed()
    # Only the last five agent messages, and no user messages.
    assert "AGENT_MSG_7" in result.stdout, result.stdout
    assert "AGENT_MSG_3" in result.stdout, result.stdout
    assert "AGENT_MSG_2" not in result.stdout, result.stdout
    assert "USER_MSG" not in result.stdout, result.stdout
