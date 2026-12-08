"""Shared harness for agent-plugin release (end-to-end) tests.

Every agent-type plugin ships a ``@pytest.mark.release`` test that drives the real
``mngr`` CLI against the real agent binary through the same lifecycle arc:

    create -> WAITING -> message -> turn runs -> transcript captured
           -> stop -> start -> recall a pre-restart secret -> destroy
           -> adopt the preserved session into a fresh agent -> recall again

The arc and its assertions are identical across agents; only the *plumbing* differs
(how the binary is launched and authenticated, how the project_dir is seeded, which
flags ``create`` needs, how tmux is isolated). This module owns the arc and the
shared assertions; each plugin supplies an :class:`AgentReleaseProfile` that owns its
plumbing. A single ``run_agent_release_lifecycle(profile, tmp_path)`` call is then the
whole release test, so the parity the spec describes is enforced executably: every
agent is held to the same lifecycle and the same canonical-transcript contract.

The shared assertions are keyed on the **common transcript** (which every agent emits,
and which `imbue.mngr.agents.common_transcript_records` makes canonical). Every agent is
held to the same core arc -- it surfaces the RUNNING marker and resumes on stop/start and
adoption. Two capabilities still vary by agent: forcing a bash tool call (so the transcript
carries a tool call on the agent step plus its observation record) is gated by
``forces_tool_call`` because antigravity cannot satisfy it (it runs the command async and
ends the turn before the result settles, so a single forced-tool turn carries no
observation -- see its profile), and reporting per-turn token usage is gated by
``asserts_usage`` since not every CLI exposes it.

These tests do not run per PR (release-marked); run a profile's test manually with the
real binary present, e.g.::

    uv run pytest -m release -p no:xdist --no-cov \\
        libs/mngr_opencode/imbue/mngr_opencode/test_opencode_agent.py
"""

from __future__ import annotations

import abc
import json
import subprocess
from collections import Counter
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Final

import pytest
from pydantic import BaseModel
from pydantic import ConfigDict

from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import init_git_repo

# Generous defaults: real provisioning + a real model turn. A profile may widen any of
# these via its own @pytest.mark.timeout; these only bound the individual poll loops.
_CREATE_TIMEOUT_SECONDS = 600.0
_MESSAGE_TIMEOUT_SECONDS = 180.0
_RESPONSE_TIMEOUT_SECONDS = 300.0
_RUNNING_TIMEOUT_SECONDS = 90.0
_LIFECYCLE_TIMEOUT_SECONDS = 150.0

# The command a tool-forcing profile's seed prompt asks the agent to run.
SEED_TOOL_COMMAND: Final[str] = "echo SEEDED"
# The token counts a usage-asserting profile's seed turn reports on an agent step.
_USAGE_METRIC_KEYS: Final[frozenset[str]] = frozenset({"prompt_tokens", "completion_tokens", "cached_tokens"})
RECALL_PROMPT: Final[str] = "What was the exact secret I asked you to remember earlier? Reply with just the secret."
# The message journey's busy step: the next send must meet this prompt's turn still running.
MESSAGE_JOURNEY_BUSY_PROMPT: Final[str] = "Write a four-line poem about terminals, then reply with just DONE."


class AgentReleaseContext(BaseModel):
    """Per-run plumbing produced by a profile's ``setup`` and consumed by the harness.

    ``env`` is how the harness invokes ``mngr`` (via ``profile.run_mngr``); ``project_dir``
    is the git source/work dir (passed as ``--source`` or used as the ``mngr`` cwd, per
    profile); ``host_dir`` is the isolated ``MNGR_HOST_DIR`` the harness reads the agent's
    state (marker + transcript) out of. ``teardown`` runs in a ``finally`` after destroy --
    a profile uses it to tear down anything ``setup`` allocated (e.g. a private tmux
    server); it must be safe to call even if setup half-failed, and is omitted when the
    profile has nothing to tear down.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    env: Mapping[str, str]
    project_dir: Path
    host_dir: Path
    teardown: Callable[[], None] | None = None


class AgentReleaseProfile(abc.ABC):
    """Per-agent plumbing for the shared release lifecycle.

    Concrete profiles live in their own plugin's test module (so skip-guards stay
    per-binary and the packages do not couple). Subclasses set the class attributes and
    implement ``unavailable_reason``/``setup``/``create_extra_args``/``run_mngr``.
    """

    # The `mngr create <name> <agent_type>` type string and the common-transcript
    # subdir under <state>/events/<subdir>/common_transcript/events.jsonl.
    agent_type: str
    common_transcript_subdir: str

    # Capability flags. Observing the RUNNING marker is required of every agent, so it is
    # not a flag. ``forces_tool_call`` is gated because antigravity cannot satisfy it (its
    # tool result is captured only at the next turn boundary, so a single forced-tool turn
    # never carries an observation record -- see its profile). ``asserts_usage`` is gated
    # because not every CLI reports per-turn token usage (codex, opencode, antigravity do not).
    forces_tool_call: bool = False
    asserts_usage: bool = False
    # Paths (relative to the agent state dir, mirrored under the preserved dir) of the
    # agent's *native* resumable session store -- the files preserve-on-destroy copies
    # in addition to the transcripts (e.g. codex's `plugin/codex/home/sessions`). The arc
    # asserts each exists and is non-empty after destroy. Empty when the agent has no
    # native store worth preserving. This is also the store the adoption step adopts
    # (resolved via ``adopt_session_arg``).
    native_session_preserved_relpaths: Sequence[str] = ()
    # Slash command used by the message-delivery journey's relaxed-policy step
    # (e.g. "/clear"); None skips the step for agents without a suitable one.
    clear_slash_command: str | None = None
    # An unrecognized slash command (e.g. "/mngr-invalid-command-probe") for the
    # journey's rejection step; None skips it. Only meaningful for agents that
    # supply rejection evidence probes: the step asserts a
    # send_rejected_by_agent event was recorded, which is the canary for the
    # TUI changing the shape of its rejection record.
    unknown_slash_command: str | None = None

    def count_injected_deliveries(self, host_dir: Path, token: str) -> int:
        """Count deliveries of ``token`` that produced no user step.

        Some TUIs deliver a queued message by removing it from the queue and
        injecting it into the running turn, writing no user record (Claude Code
        does this as of 2.1.21x, via a ``queue-operation``/``remove`` record).
        The journey counts these as deliveries alongside user steps.
        Default: no such mechanism.
        """
        return 0

    @abc.abstractmethod
    def unavailable_reason(self) -> str | None:
        """Return a skip reason if the agent can't run here (missing binary/creds), else None."""

    @abc.abstractmethod
    def setup(self, tmp_path: Path) -> AgentReleaseContext:
        """Seed the project_dir/auth/env and return the run context (incl. teardown)."""

    @abc.abstractmethod
    def create_extra_args(self, ctx: AgentReleaseContext) -> Sequence[str]:
        """Args appended after ``create <name> <agent_type> --no-connect --yes`` (source, model, post-`--`)."""

    @abc.abstractmethod
    def run_mngr(self, ctx: AgentReleaseContext, *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        """Invoke ``mngr`` with ``args`` for this agent (each agent launches mngr its own way)."""

    def seed_prompt(self, secret: str) -> str:
        """The first message: plant ``secret`` and (when ``forces_tool_call``) run a bash echo.

        Overridable; the default plants the secret verbatim so the recall turn can prove
        resume, and -- when ``forces_tool_call`` -- forces a tool call so the transcript
        carries an observation record.
        """
        if self.forces_tool_call:
            return (
                f"Remember this exact value for later: the secret answer is {secret}. "
                f"Then use the bash tool to run exactly: {SEED_TOOL_COMMAND} -- and finally reply with just ACK."
            )
        return f"Remember this exact secret for later: {secret}. Reply with just OK."

    def recall_prompt(self) -> str:
        return RECALL_PROMPT

    @abc.abstractmethod
    def adopt_session_arg(self, preserved_dir: Path) -> str:
        """Return the value to hand the adopting create via ``--adopt``.

        Computed from the just-preserved agent dir (``preserved/<name>--<id>/``): either a
        session/conversation id the plugin can resolve, or an absolute path to the agent's
        native session file/dir under ``preserved_dir``.
        """

    def prepare_adoption_project_dir(self, work_dir: Path) -> None:
        """Seed the fresh worktree the adopting agent is created against.

        A *distinct* dir from the original project_dir, so adoption must rebind the native
        session's original-cwd binding rather than getting it for free. Defaults to an
        empty git repo; override to add agent-specific trust inputs.
        """
        init_git_repo(work_dir, initial_commit=True)

    def is_waiting_after_create(self, host_dir: Path) -> bool:
        """Whether the just-created, un-messaged agent reports WAITING (not running a turn).

        Default: the ``active`` marker is absent. A harness whose lifecycle is not read from that
        marker overrides this.
        """
        return not marker_path(host_dir).exists()

    def is_reporting_running(self, host_dir: Path) -> bool:
        """Whether the agent is reporting RUNNING (a turn in flight).

        Default: the ``active`` marker exists. A harness whose RUNNING signal is not that marker
        overrides this.
        """
        return marker_path(host_dir).exists()


def agent_state_dir(host_dir: Path) -> Path:
    candidates = [path for path in (host_dir / "agents").glob("*") if path.is_dir()]
    assert len(candidates) == 1, f"expected exactly one agent state dir under {host_dir}/agents, found {candidates}"
    return candidates[0]


def marker_path(host_dir: Path) -> Path:
    return agent_state_dir(host_dir) / "active"


def _read_common_records_in_state_dir(state_dir: Path, subdir: str) -> list[dict[str, Any]]:
    path = state_dir / "events" / subdir / "common_transcript" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def read_common_records(host_dir: Path, subdir: str) -> list[dict[str, Any]]:
    return _read_common_records_in_state_dir(agent_state_dir(host_dir), subdir)


# Predicates over the current common-transcript records (ATIF-shaped: a `step` record per
# turn, discriminated by its ATIF `source`, with tool results streamed as `observation`
# records). Module-level (the call sites adapt them to poll_until's no-arg condition with a
# small lambda).
def is_step_from(record: Mapping[str, Any], source: str) -> bool:
    return record["type"] == "step" and record.get("source") == source


def step_message(record: Mapping[str, Any]) -> str:
    return str(record.get("message", ""))


def _has_usage(records: Sequence[Mapping[str, Any]]) -> bool:
    # One agent step suffices: claude omits ``metrics`` entirely on lines that report no
    # usage, and pi can emit a cost-only metrics block, so the counters are not universal.
    return any(is_step_from(r, "agent") and _USAGE_METRIC_KEYS <= set(r.get("metrics") or {}) for r in records)


def _seed_turn_captured(
    records: Sequence[Mapping[str, Any]], secret: str, forces_tool_call: bool, asserts_usage: bool
) -> bool:
    has_user_secret = any(is_step_from(r, "user") and secret in step_message(r) for r in records)
    has_agent = any(is_step_from(r, "agent") for r in records)
    has_tool = (not forces_tool_call) or any(r["type"] == "observation" for r in records)
    # A tool's result can be captured before its turn ends, and the turn's usage only once it has.
    has_usage = (not asserts_usage) or _has_usage(records)
    return has_user_secret and has_agent and has_tool and has_usage


def _agent_recalled_secret(records: Sequence[Mapping[str, Any]], secret: str) -> bool:
    return any(is_step_from(r, "agent") and secret in step_message(r) for r in records)


def wait_for_records(
    host_dir: Path,
    subdir: str,
    predicate: Callable[[list[dict[str, Any]]], bool],
    *,
    timeout: float,
    description: str,
) -> list[dict[str, Any]]:
    """Poll the common transcript until ``predicate`` holds; return the records (or fail)."""
    found = poll_until(
        condition=lambda: predicate(read_common_records(host_dir, subdir)), timeout=timeout, poll_interval=2.0
    )
    records = read_common_records(host_dir, subdir)
    if not found:
        raise AssertionError(
            f"{description} within {timeout}s. Last transcript:\n{json.dumps(records, indent=2)[:4000]}"
        )
    return records


def _assert_records_conform(records: Sequence[Mapping[str, Any]]) -> None:
    for record in records:
        error = validate_common_transcript_record(record)
        assert error is None, f"emitted record does not match the canonical schema ({error}): {record}"


def _preserved_agent_dir(host_dir: Path, agent_name: str) -> Path:
    """Return the unique ``preserved/<agent_name>--<id>/`` dir, asserting it exists.

    Mirrors the on-disk layout the preservation module writes (see
    ``imbue.mngr.api.preservation.get_preserved_agent_dir``); the id is unknown to the
    test, so it globs by the ``<name>--`` prefix and requires exactly one match.
    """
    preserved_root = host_dir / "preserved"
    matches = (
        [path for path in preserved_root.iterdir() if path.is_dir() and path.name.startswith(f"{agent_name}--")]
        if preserved_root.exists()
        else []
    )
    assert len(matches) == 1, (
        f"expected exactly one preserved dir for {agent_name} under {preserved_root}, found {matches}"
    )
    return matches[0]


def _assert_transcripts_preserved(
    host_dir: Path, agent_name: str, subdir: str, secret: str, native_session_relpaths: Sequence[str]
) -> None:
    """Assert destroy preserved the agent's transcripts + native session store to preserved/.

    The destroy that triggers this logs preservation failures as warnings and does not
    abort, so without this assertion a broken preservation path passes silently. Keying
    on the seeded ``secret`` proves real transcript *content* (not just an empty tree)
    survived to the preserved location. Both the common transcript (canonical, what the
    arc reads from the live state dir) and the raw transcript directory
    (``build_transcript_preserved_items``'s other half) are checked, plus each
    ``native_session_relpaths`` entry (the agent's own resumable session store).

    This asserts the bytes landed on disk; that they actually *resume* is exercised
    separately by the adopt-from-preserved arc step, which adopts this store into a fresh
    agent and asserts it recalls the pre-destroy secret. Resuming into a fresh agent (a new
    worktree) takes more than a byte copy: each plugin rebinds the session's recorded
    working directory (and resume pointer) to the new work_dir so its CLI resumes cleanly
    instead of stalling on a missing-directory prompt -- the per-agent rebind specifics live
    in each plugin's adoption path.
    """
    preserved_dir = _preserved_agent_dir(host_dir, agent_name)
    common = preserved_dir / "events" / subdir / "common_transcript" / "events.jsonl"
    assert common.exists(), (
        f"common transcript not preserved at {common}; preserved tree: {list(preserved_dir.rglob('*'))}"
    )
    common_text = common.read_text()
    assert secret in common_text, (
        f"preserved common transcript missing the seeded secret {secret!r}: {common_text[:2000]}"
    )
    raw_dir = preserved_dir / "logs" / f"{subdir}_transcript"
    assert raw_dir.is_dir() and any(raw_dir.iterdir()), (
        f"raw transcript dir not preserved (or empty) at {raw_dir}; preserved tree: {list(preserved_dir.rglob('*'))}"
    )
    for relpath in native_session_relpaths:
        native = preserved_dir / relpath
        non_empty = (native.is_file() and native.stat().st_size > 0) or (native.is_dir() and any(native.iterdir()))
        assert non_empty, (
            f"native session store not preserved (or empty) at {native}; "
            f"preserved tree: {list(preserved_dir.rglob('*'))}"
        )


def _adopt_preserved_and_recall(
    profile: AgentReleaseProfile,
    ctx: AgentReleaseContext,
    *,
    subdir: str,
    secret: str,
    preserved_dir: Path,
    tmp_path: Path,
) -> None:
    """Create a fresh agent that adopts the just-preserved session, then assert it recalls
    the pre-destroy secret.

    Runs after the source agent is destroyed (so its live state dir is gone and the only
    agent under ``agents/`` is this adopting one). The adopting agent is created against a
    *new* worktree -- exercising the per-agent original-cwd rebind -- with the resolved
    adopt argument passed via ``--adopt``. No secret is seeded: recall must succeed
    purely from the adopted session's restored context.
    """
    host_dir = ctx.host_dir
    adopt_work = tmp_path / "adopt_work"
    profile.prepare_adoption_project_dir(adopt_work)
    # Reconstruct (rather than model_copy(update=...)) so the new context is re-validated:
    # same plumbing as the source run, but pointed at the fresh adoption worktree.
    adopt_ctx = AgentReleaseContext(env=ctx.env, project_dir=adopt_work, host_dir=ctx.host_dir, teardown=ctx.teardown)
    adopt_name = f"{profile.agent_type.replace('-', '')}-adopt-{get_short_random_string()}"
    created = False
    try:
        create = profile.run_mngr(
            adopt_ctx,
            "create",
            adopt_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            "--adopt",
            profile.adopt_session_arg(preserved_dir),
            *profile.create_extra_args(adopt_ctx),
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"adopt create failed:\n{create.stdout}\n{create.stderr}"
        created = True

        recall = profile.run_mngr(
            adopt_ctx, "message", adopt_name, "--message", profile.recall_prompt(), timeout=_MESSAGE_TIMEOUT_SECONDS
        )
        assert recall.returncode == 0, f"adopt recall message failed:\n{recall.stdout}\n{recall.stderr}"
        wait_for_records(
            host_dir,
            subdir,
            lambda records: _agent_recalled_secret(records, secret),
            timeout=_RESPONSE_TIMEOUT_SECONDS,
            description=f"adopting agent did not recall the secret {secret!r} from the preserved session",
        )
    finally:
        if created:
            profile.run_mngr(adopt_ctx, "destroy", adopt_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)


def run_agent_release_lifecycle(profile: AgentReleaseProfile, tmp_path: Path) -> None:
    """Drive the full create -> lifecycle -> transcript -> resume -> destroy arc for ``profile``.

    Skips (rather than fails) when the agent binary/credentials are absent, so the test
    is a no-op in environments without them. Every assertion that is reasonable for all
    agents runs uniformly; capability flags gate the agent-specific ones.
    """
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    host_dir = ctx.host_dir
    subdir = profile.common_transcript_subdir
    agent_name = f"{profile.agent_type.replace('-', '')}-e2e-{get_short_random_string()}"
    secret = f"SECRET-{get_short_random_string()}"
    destroyed = False

    try:
        # 1. Create (no inline message), then assert the agent is idle: marker absent.
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        assert profile.is_waiting_after_create(host_dir), "expected WAITING (no turn in flight) right after create"

        # 2. Seed the secret and observe RUNNING (``profile.is_reporting_running``).
        seed = profile.run_mngr(
            ctx, "message", agent_name, "--message", profile.seed_prompt(secret), timeout=_MESSAGE_TIMEOUT_SECONDS
        )
        assert seed.returncode == 0, f"seed message failed:\n{seed.stdout}\n{seed.stderr}"
        assert poll_until(
            condition=lambda: profile.is_reporting_running(host_dir),
            timeout=_RUNNING_TIMEOUT_SECONDS,
            poll_interval=0.2,
        ), "agent never reported RUNNING"

        # 3. The seed turn must be captured: a user step carries the secret, plus a reply
        #    (an observation record when the agent forces a tool call, and the turn's token
        #    usage when the agent reports it).
        records = wait_for_records(
            host_dir,
            subdir,
            lambda records: _seed_turn_captured(records, secret, profile.forces_tool_call, profile.asserts_usage),
            timeout=_RESPONSE_TIMEOUT_SECONDS,
            description="seed turn was not captured",
        )

        # 4. The captured records must all match the canonical envelope, plus the forced-tool
        #    assertions (the call on the agent step, and its observation record) when applicable.
        _assert_records_conform(records)
        # Every record carries the emitting source, the header included.
        assert all(r["emitter"] == f"{subdir}/common_transcript" for r in records), records
        repeated_event_ids = [
            event_id for event_id, count in Counter(r["event_id"] for r in records).items() if count > 1
        ]
        assert not repeated_event_ids, f"event_ids must be unique; repeated: {repeated_event_ids}"
        if profile.forces_tool_call:
            assert any(
                c.get("function_name") for r in records if is_step_from(r, "agent") for c in r.get("tool_calls") or []
            ), f"expected a tool call on an agent step: {records}"
            assert any(r["type"] == "observation" for r in records), records
        if profile.asserts_usage:
            assert _has_usage(records), records

        # 5. Stop then start -> the launch command must resume the prior conversation.
        stop = profile.run_mngr(ctx, "stop", agent_name, timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        assert stop.returncode == 0, f"stop failed:\n{stop.stdout}\n{stop.stderr}"
        start = profile.run_mngr(ctx, "start", agent_name, "--no-connect", timeout=_CREATE_TIMEOUT_SECONDS)
        assert start.returncode == 0, f"start failed:\n{start.stdout}\n{start.stderr}"

        # 6. Ask for the secret; resume worked iff the model recalls it from pre-restart context.
        recall = profile.run_mngr(
            ctx, "message", agent_name, "--message", profile.recall_prompt(), timeout=_MESSAGE_TIMEOUT_SECONDS
        )
        assert recall.returncode == 0, f"recall message failed:\n{recall.stdout}\n{recall.stderr}"
        post = wait_for_records(
            host_dir,
            subdir,
            lambda records: _agent_recalled_secret(records, secret),
            timeout=_RESPONSE_TIMEOUT_SECONDS,
            description=f"agent did not recall the secret {secret!r} after stop/start (resume failed)",
        )

        # 7. History survived the restart: the pre-restart seed user step is still present
        #    (guards the opencode rebuild-on-idle raw-seeding; trivially holds for append-only emitters).
        assert any(is_step_from(r, "user") and secret in step_message(r) for r in post), (
            "pre-restart turn was lost from the common transcript after stop/start"
        )
        _assert_records_conform(post)

        # 8. Destroy must preserve the agent's transcripts to the local preserved/ dir before the
        #    state dir is deleted (the preserve-on-destroy feature). Done here in the try -- not as
        #    bare cleanup in the finally -- so the preservation assertion runs only on the success
        #    path and a swallowed preservation failure can no longer pass silently. The finally
        #    still force-destroys for the failure path (guarded by ``destroyed``).
        destroy = profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        assert destroy.returncode == 0, f"destroy failed:\n{destroy.stdout}\n{destroy.stderr}"
        destroyed = True
        _assert_transcripts_preserved(host_dir, agent_name, subdir, secret, profile.native_session_preserved_relpaths)

        # 9. Adopt the just-preserved session into a fresh agent (new worktree) and prove
        #    it recalls the pre-destroy secret -- that the preserved store *resumes*, not
        #    just that its bytes survived. Every agent must support this (its plugin
        #    implements the resolve + cwd-rebind path that ``--adopt`` triggers).
        _adopt_preserved_and_recall(
            profile,
            ctx,
            subdir=subdir,
            secret=secret,
            preserved_dir=_preserved_agent_dir(host_dir, agent_name),
            tmp_path=tmp_path,
        )
    finally:
        try:
            if not destroyed:
                profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        finally:
            if ctx.teardown is not None:
                ctx.teardown()


# Message-delivery journey: evidence-confirmed sends under racy conditions.

# Sending to a busy agent may not confirm until the running turn dequeues the
# prompt, so the per-send budget must comfortably exceed one model turn.
_DELIVERY_SEND_TIMEOUT_SECONDS = 180.0


def agent_state_dir_by_name(host_dir: Path, agent_name: str) -> Path:
    """Resolve an agent's state dir by its recorded name (for multi-agent hosts)."""
    agents_root = host_dir / "agents"
    matches: list[Path] = []
    for path in agents_root.glob("*"):
        data_path = path / "data.json"
        if not data_path.exists():
            continue
        data = json.loads(data_path.read_text())
        if data.get("name") == agent_name:
            matches.append(path)
    assert len(matches) == 1, f"expected exactly one agent named {agent_name} under {agents_root}, found {matches}"
    return matches[0]


def _read_common_records_for_agent(host_dir: Path, subdir: str, agent_name: str) -> list[dict[str, Any]]:
    return _read_common_records_in_state_dir(agent_state_dir_by_name(host_dir, agent_name), subdir)


def _user_steps_containing(records: Sequence[Mapping[str, Any]], token: str) -> list[Mapping[str, Any]]:
    return [r for r in records if is_step_from(r, "user") and token in step_message(r)]


def count_user_steps_containing(records: Sequence[Mapping[str, Any]], token: str) -> int:
    return len(_user_steps_containing(records, token))


def _is_delivered_exactly_once(host_dir: Path, subdir: str, agent_name: str, token: str) -> bool:
    records = _read_common_records_for_agent(host_dir, subdir, agent_name)
    return count_user_steps_containing(records, token) == 1


def wait_for_user_message(host_dir: Path, subdir: str, token: str, *, description: str) -> None:
    wait_for_records(
        host_dir,
        subdir,
        lambda records: count_user_steps_containing(records, token) >= 1,
        timeout=_RESPONSE_TIMEOUT_SECONDS,
        description=description,
    )


def _wait_for_delivery(
    profile: AgentReleaseProfile, host_dir: Path, subdir: str, token: str, *, description: str
) -> None:
    """Wait until ``token`` was delivered: a user step OR an injected delivery.

    Used for sends that may be queued: the TUI either dequeues the message as a
    user step or injects it into the running turn with no user step (see
    ``count_injected_deliveries``).
    """
    wait_for_records(
        host_dir,
        subdir,
        lambda records: count_user_steps_containing(records, token) >= 1
        or profile.count_injected_deliveries(host_dir, token) >= 1,
        timeout=_RESPONSE_TIMEOUT_SECONDS,
        description=description,
    )


def _has_rejection_event(host_dir: Path, message: str) -> bool:
    for events_path in host_dir.glob("agents/*/events/messages/events.jsonl"):
        for line in events_path.read_text().splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "send_rejected_by_agent" and message in event.get("detail", ""):
                return True
    return False


def _wait_for_rejection_event(host_dir: Path, message: str) -> None:
    """Wait for a send_rejected_by_agent delivery event mentioning ``message``.

    The rejection probe fires only when the TUI's structured rejection record
    appears in the transcript, so this failing on a previously green setup
    means the TUI changed that record's shape and the agent's rejection filter
    must be updated to match.
    """
    assert poll_until(lambda: _has_rejection_event(host_dir, message), timeout=30.0, poll_interval=2.0), (
        f"no send_rejected_by_agent event recorded for {message!r}: the rejection probe never fired. "
        "If the TUI changed its rejection record (e.g. the 'Unknown command' warning), "
        "update the agent's rejection filter to match the new shape."
    )


def send_expecting_success(
    profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str, message: str
) -> None:
    result = profile.run_mngr(ctx, "message", agent_name, "--message", message, timeout=_DELIVERY_SEND_TIMEOUT_SECONDS)
    assert result.returncode == 0, f"message send failed for {message!r}:\n{result.stdout}\n{result.stderr}"


@contextmanager
def _created_release_agent(
    profile: AgentReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> Generator[None, None, None]:
    """Create ``agent_name`` for the block, then destroy it and tear down ``ctx``, even if the block fails.

    A clean exit asserts the destroy succeeded; after a failure the destroy is best-effort.
    """
    is_destroyed = False
    try:
        create = profile.run_mngr(
            ctx,
            "create",
            agent_name,
            profile.agent_type,
            "--no-connect",
            "--yes",
            *profile.create_extra_args(ctx),
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        assert create.returncode == 0, f"create failed:\n{create.stdout}\n{create.stderr}"
        yield
        destroy = profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        assert destroy.returncode == 0, f"destroy failed:\n{destroy.stdout}\n{destroy.stderr}"
        is_destroyed = True
    finally:
        try:
            if not is_destroyed:
                profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        finally:
            if ctx.teardown is not None:
                ctx.teardown()


def run_message_delivery_journey(profile: AgentReleaseProfile, tmp_path: Path) -> None:
    """Drive the evidence-confirmed send pipeline through its racey delivery scenarios.

    One live agent walks: idle delivery -> delivery while a turn is running
    (queued input) -> rapid sequential sends -> a long (buffer-pasted) message
    -> a relaxed slash command (when the profile supplies one). Consolidated
    into a single session to bound model cost and rate-limit pressure.

    ``mngr message`` exiting 0 is load-bearing at every step: with strict
    confirmation it can only succeed once durable evidence shows the agent
    accepted the message. The exactly-once assertions prove the engine's
    pane-gated Enter retries never duplicate a message.
    """
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    host_dir = ctx.host_dir
    subdir = profile.common_transcript_subdir
    agent_name = f"{profile.agent_type.replace('-', '')}-msgs-{get_short_random_string()}"
    run_id = get_short_random_string()

    with _created_release_agent(profile, ctx, agent_name):
        # 1. Idle delivery: the agent is WAITING; the send must confirm and the
        #    message must land in the durable transcript.
        idle_token = f"IDLE-{run_id}"
        send_expecting_success(
            profile, ctx, agent_name, f"Remember this exact value: {idle_token}. Reply with just OK."
        )
        wait_for_user_message(host_dir, subdir, idle_token, description="idle-delivery message was not captured")

        # 2. Busy delivery: start a turn, then send again while it (likely) runs.
        #    The TUI queues the input; the send must still confirm (for agents
        #    with acceptance evidence, the instant it is queued) and the message
        #    must eventually be processed.
        busy_token = f"BUSY-{run_id}"
        send_expecting_success(profile, ctx, agent_name, MESSAGE_JOURNEY_BUSY_PROMPT)
        send_expecting_success(
            profile, ctx, agent_name, f"Also remember this exact value: {busy_token}. Reply with just OK."
        )
        _wait_for_delivery(profile, host_dir, subdir, busy_token, description="busy-delivery message was not captured")

        # 3. Rapid sequential sends: back-to-back through mngr (each send holds
        #    the per-agent message lock and confirms before returning).
        rapid_tokens = [f"RAPID-{index}-{run_id}" for index in range(3)]
        for rapid_token in rapid_tokens:
            send_expecting_success(
                profile, ctx, agent_name, f"Acknowledge this exact value: {rapid_token}. Reply with just OK."
            )
        for rapid_token in rapid_tokens:
            _wait_for_delivery(
                profile,
                host_dir,
                subdir,
                rapid_token,
                description=f"rapid-sequential message {rapid_token} was not captured",
            )

        # 4. Long message: crosses the send-keys length threshold, so it takes
        #    the tmux load-buffer/paste-buffer path. It spans several pty reads, and a
        #    TUI that takes an unbracketed paste as keystrokes keeps only the last
        #    read, so a token at each end catches a message that lost its head.
        long_head_token = f"LONGHEAD-{run_id}"
        long_token = f"LONG-{run_id}"
        filler = "The quick brown fox jumps over the lazy dog. " * 220
        send_expecting_success(
            profile,
            ctx,
            agent_name,
            f"Start of filler: {long_head_token}.\n{filler}\n"
            f"End of filler. Remember this exact value: {long_token}. Reply with just OK.",
        )
        _wait_for_delivery(profile, host_dir, subdir, long_token, description="long message was not captured")
        _wait_for_delivery(
            profile, host_dir, subdir, long_head_token, description="long message arrived without its start"
        )

        # 5. Relaxed slash command: TUI-local, so confirmation is best-effort --
        #    but the send must still exit 0.
        if profile.clear_slash_command is not None:
            send_expecting_success(profile, ctx, agent_name, profile.clear_slash_command)

        # 6. Unknown slash command: the send still exits 0 (delivery semantics),
        #    and the rejection probe must catch the TUI's structured rejection
        #    record and record a send_rejected_by_agent event. A busy TUI queues the
        #    command, and that enqueue confirms the send before the rejection lands,
        #    so it is sent only once the earlier turns have finished.
        if profile.unknown_slash_command is not None:
            assert poll_until(lambda: not profile.is_reporting_running(host_dir), timeout=_RESPONSE_TIMEOUT_SECONDS), (
                "agent was still running a turn before the unknown slash command"
            )
            send_expecting_success(profile, ctx, agent_name, profile.unknown_slash_command)
            _wait_for_rejection_event(host_dir, profile.unknown_slash_command)

        # Exactly-once: no token was delivered twice. The engine re-sends Enter,
        # never the text. A queued message the TUI injected into the running turn
        # has no user step at all; one injected delivery counts instead.
        final_records = read_common_records(host_dir, subdir)
        for token in [idle_token, busy_token, *rapid_tokens, long_head_token, long_token]:
            deliveries = _user_steps_containing(final_records, token)
            # The event_ids separate the two causes: one id twice is the transcript
            # recording a line twice, two ids is the token really being sent twice.
            assert len(deliveries) <= 1, (
                f"expected at most one user-step delivery of {token}, found {len(deliveries)}: "
                f"{[(r['event_id'], r.get('timestamp')) for r in deliveries]}"
            )
            if not deliveries:
                injected = profile.count_injected_deliveries(host_dir, token)
                assert injected == 1, (
                    f"expected exactly one delivery of {token}, found no user step and {injected} injected deliveries"
                )


def _count_user_steps_reading(records: Sequence[Mapping[str, Any]], text: str) -> int:
    return sum(1 for record in records if is_step_from(record, "user") and step_message(record).strip() == text)


def run_question_mark_message_delivery(profile: AgentReleaseProfile, tmp_path: Path) -> None:
    """Deliver messages starting with ``?``, which agent TUIs bind as a help key, and assert each lands whole.

    A lone ``?`` and a longer message starting with ``?`` must each be confirmed and recorded
    exactly once as a user turn carrying the message's full text: a TUI that took the ``?`` as
    its help key would drop the lone one entirely, and could swallow the rest of the longer one.
    """
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    host_dir = ctx.host_dir
    subdir = profile.common_transcript_subdir
    agent_name = f"{profile.agent_type.replace('-', '')}-qmark-{get_short_random_string()}"
    run_id = get_short_random_string()

    with _created_release_agent(profile, ctx, agent_name):
        # A lone `?`: confirmed, and recorded as a turn reading exactly `?`.
        send_expecting_success(profile, ctx, agent_name, "?")
        wait_for_records(
            host_dir,
            subdir,
            lambda records: _count_user_steps_reading(records, "?") >= 1,
            timeout=_RESPONSE_TIMEOUT_SECONDS,
            description="a lone `?` message was not recorded as a user turn",
        )

        # A longer message starting with `?`: recorded with its `?` and everything after it.
        assert poll_until(lambda: not profile.is_reporting_running(host_dir), timeout=_RESPONSE_TIMEOUT_SECONDS), (
            "agent was still running the `?` turn before the next message"
        )
        leading_token = f"QMARK-{run_id}"
        leading_message = f"?Remember this exact value: {leading_token}. Reply with just OK."
        send_expecting_success(profile, ctx, agent_name, leading_message)
        wait_for_user_message(
            host_dir, subdir, leading_token, description="a message starting with `?` was not recorded whole"
        )

        final_records = read_common_records(host_dir, subdir)
        assert _count_user_steps_reading(final_records, "?") == 1, "expected the lone `?` to be recorded exactly once"
        assert _count_user_steps_reading(final_records, leading_message) == 1, (
            f"expected exactly one user turn reading {leading_message!r}, got: "
            f"{[step_message(r) for r in final_records if is_step_from(r, 'user')]}"
        )


def run_concurrent_message_delivery(profile: AgentReleaseProfile, tmp_path: Path) -> None:
    """Two agents on one host (one tmux server), messaged concurrently.

    Both sends must succeed and each message must land exactly once on its own
    agent -- proving concurrent sends cannot cross-confirm against each
    other's submission evidence (the per-agent baseline + per-agent evidence
    files keep them independent even on a shared tmux server).
    """
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    host_dir = ctx.host_dir
    subdir = profile.common_transcript_subdir
    run_id = get_short_random_string()
    agent_names = [f"{profile.agent_type.replace('-', '')}-conc-{index}-{run_id}" for index in range(2)]
    tokens = [f"CONC-{index}-{run_id}" for index in range(2)]
    created: list[str] = []

    try:
        for agent_name in agent_names:
            create = profile.run_mngr(
                ctx,
                "create",
                agent_name,
                profile.agent_type,
                "--no-connect",
                "--yes",
                *profile.create_extra_args(ctx),
                timeout=_CREATE_TIMEOUT_SECONDS,
            )
            assert create.returncode == 0, f"create {agent_name} failed:\n{create.stdout}\n{create.stderr}"
            created.append(agent_name)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(
                    profile.run_mngr,
                    ctx,
                    "message",
                    agent_name,
                    "--message",
                    f"Remember this exact value: {token}. Reply with just OK.",
                    timeout=_DELIVERY_SEND_TIMEOUT_SECONDS,
                )
                for agent_name, token in zip(agent_names, tokens, strict=True)
            ]
            results = [future.result() for future in futures]
        for agent_name, result in zip(agent_names, results, strict=True):
            assert result.returncode == 0, f"concurrent send to {agent_name} failed:\n{result.stdout}\n{result.stderr}"

        # Each message landed exactly once on its own agent, and never on the other.
        for index in range(2):
            agent_name = agent_names[index]
            token = tokens[index]
            other_token = tokens[1 - index]
            found = poll_until(
                condition=lambda name=agent_name, wanted=token: _is_delivered_exactly_once(
                    host_dir, subdir, name, wanted
                ),
                timeout=_RESPONSE_TIMEOUT_SECONDS,
                poll_interval=2.0,
            )
            records = _read_common_records_for_agent(host_dir, subdir, agent_name)
            delivery_count = count_user_steps_containing(records, token)
            assert found, (
                f"expected exactly one delivery of {token} to {agent_name}, found {delivery_count}: "
                f"{json.dumps(records, indent=2)[:2000]}"
            )
            assert count_user_steps_containing(records, other_token) == 0, (
                f"agent {agent_name} received the OTHER agent's message {other_token}"
            )
    finally:
        try:
            for agent_name in created:
                profile.run_mngr(ctx, "destroy", agent_name, "--force", timeout=_LIFECYCLE_TIMEOUT_SECONDS)
        finally:
            if ctx.teardown is not None:
                ctx.teardown()
