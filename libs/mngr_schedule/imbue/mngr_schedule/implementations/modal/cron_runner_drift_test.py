"""Drift tests for the constants inlined in cron_runner.py and verification.py, and for cron_runner.py's image layers.

cron_runner.py is deployed standalone into Modal, where the Python
interpreter does NOT see the imbue namespace. It cannot import from
`imbue.mngr.primitives` or `imbue.mngr_schedule.data_types` at module
scope, so values that mirror those enums (RUNNING_STATES,
VALID_VERIFY_MODES) and sentinel values shared with verification.py
(AGENT_MISSING_STATE, RESULT_SENTINEL) are duplicated as bare literals.

These tests import cron_runner.py directly (with stubbed deploy-time
env vars) and compare the literal values against the authoritative
imbue enums. Direct import is the only place this module gets pulled
in by the rest of the test suite -- everything else either lives in
the cron container or in deploy.py / verification.py (which import
neither cron_runner nor the cron-only constants module).

Why not AST-parse the source? AST parsing was the original approach
but is brittle to formatting changes (e.g. switching `frozenset({...})`
to a comprehension would break the parser). Importing under stub env
catches refactors a parser would miss.
"""

import contextlib
import json
import sys
from collections.abc import Generator
from collections.abc import Iterator
from datetime import datetime
from datetime import timezone
from types import ModuleType
from typing import Self

import pytest
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.mngr.primitives import AgentLifecycleState
from imbue.mngr_schedule.data_types import VerifyMode
from imbue.mngr_schedule.implementations.modal import verification
from imbue.mngr_schedule.implementations.modal.deploy import plan_mngr_image_layers

_CRON_RUNNER_MODULE: str = "imbue.mngr_schedule.implementations.modal.cron_runner"


@contextlib.contextmanager
def _isolated_module(module_name: str) -> Generator[None, None, None]:
    """Pop ``module_name`` from sys.modules for the duration of the block,
    then restore the prior entry on exit.

    The next import inside the block re-runs the module-level code (under
    whatever env is set at that point); the restore on exit means other
    tests still see whichever already-imported version they had.
    """
    saved = sys.modules.pop(module_name, None)
    try:
        yield
    finally:
        sys.modules.pop(module_name, None)
        if saved is not None:
            sys.modules[module_name] = saved


@pytest.fixture(scope="module")
def cron_runner(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ModuleType]:
    """Import cron_runner.py under stubbed deploy-time env vars.

    cron_runner.py reads required env vars at module scope under
    `modal.is_local()` and would raise on a developer machine without
    them. Set placeholder values, write the image layer plan of a stub
    Dockerfile the way the deploy does, then import. The image itself
    is lazy at import (Modal only builds it during `modal deploy`), so
    a stub Dockerfile and empty context dir are sufficient.
    """
    tmp = tmp_path_factory.mktemp("cron_runner_drift_stub")
    mngr_image_layers = tmp / "mngr_image_layers.json"
    mngr_image_layers.write_text(
        plan_mngr_image_layers(
            "FROM python:3.12-slim\nRUN true\n", datetime(2026, 12, 1, tzinfo=timezone.utc)
        ).model_dump_json()
    )

    # Placeholder values: nothing under cron_runner's `if modal.is_local()`
    # branch actually executes during a drift-test import beyond storing
    # these in module-level vars and constructing a (lazy) modal.App, so
    # they don't have to resemble real production values.
    deploy_config = {
        "app_name": "PLACEHOLDER-app-name",
        "cron_schedule": "PLACEHOLDER-cron-schedule",
        "cron_timezone": "PLACEHOLDER-cron-timezone",
    }
    with _isolated_module(_CRON_RUNNER_MODULE), pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("SCHEDULE_DEPLOY_CONFIG", json.dumps(deploy_config))
        monkeypatch.setenv("SCHEDULE_BUILD_CONTEXT_DIR", str(tmp))
        monkeypatch.setenv("SCHEDULE_STAGING_DIR", str(tmp))
        monkeypatch.setenv("SCHEDULE_MNGR_IMAGE_LAYERS", str(mngr_image_layers))
        import imbue.mngr_schedule.implementations.modal.cron_runner as cron_runner_module

        yield cron_runner_module


def test_every_lifecycle_state_is_classified(cron_runner: ModuleType) -> None:
    """Every AgentLifecycleState value must be classified as either running
    (cron_runner.RUNNING_STATES, keep polling) or terminal-success
    (verification._TERMINAL_SUCCESS_STATES, exit poll loop), and the two
    sets must be disjoint.

    Adding a new state to AgentLifecycleState without putting it in one
    of these two sets would silently mis-handle it: full-verify would
    treat it as terminal-failure (state not in success-set, raise
    ScheduleDeployError) even though it might still be running.

    Going via the enum (rather than hardcoded literals in the test) keeps
    this an actual cross-module check rather than a third copy that has
    to stay in sync manually.
    """
    running = cron_runner.RUNNING_STATES
    terminal_success = verification._TERMINAL_SUCCESS_STATES
    all_lifecycle = {state.value for state in AgentLifecycleState}

    assert running.isdisjoint(terminal_success), (
        f"running and terminal-success classifications overlap: {running & terminal_success}"
    )
    assert running | terminal_success == all_lifecycle, (
        f"unclassified lifecycle states: {all_lifecycle - (running | terminal_success)}; "
        f"unknown values in classification: {(running | terminal_success) - all_lifecycle}"
    )


def test_cron_runner_valid_verify_modes_match_verify_mode_enum(cron_runner: ModuleType) -> None:
    assert cron_runner.VALID_VERIFY_MODES == frozenset(mode.value.lower() for mode in VerifyMode)


def test_agent_missing_state_matches_between_files(cron_runner: ModuleType) -> None:
    assert cron_runner.AGENT_MISSING_STATE == verification._AGENT_MISSING_STATE


def test_agent_missing_state_disjoint_from_lifecycle_enum(cron_runner: ModuleType) -> None:
    """The sentinel must not collide with any real lifecycle state."""
    assert cron_runner.AGENT_MISSING_STATE not in {state.value for state in AgentLifecycleState}


def test_result_sentinel_matches_between_files(cron_runner: ModuleType) -> None:
    assert cron_runner.RESULT_SENTINEL == verification._RESULT_SENTINEL


class _RecordingImage(FrozenModel):
    """An image that records its base layer and each layer applied on it."""

    base_image: str = Field(description="The registry image the base layer starts from")
    base_layer_setup_commands: tuple[str, ...] = Field(
        description="The Dockerfile lines the base layer runs after its FROM"
    )
    applied_layers: tuple[tuple[tuple[str, ...], str], ...] = Field(
        default=(), description="The command batch and build context of each applied layer, in order"
    )

    def dockerfile_commands(self, commands: list[str], /, *, context_dir: str) -> Self:
        return self.model_copy_update(
            to_update(self.field_ref().applied_layers, (*self.applied_layers, (tuple(commands), context_dir)))
        )


def _recording_image_from_registry(base_image: str, setup_commands: list[str]) -> _RecordingImage:
    return _RecordingImage(base_image=base_image, base_layer_setup_commands=tuple(setup_commands))


def test_cron_runner_builds_the_keyed_base_layer_then_each_planned_batch_as_its_own_layer(
    cron_runner: ModuleType,
) -> None:
    plan = plan_mngr_image_layers(
        "FROM python:3.12-slim\nRUN apt-get install -y git\nWORKDIR /code/\nCOPY . /code/\nRUN make install\n",
        datetime(2026, 12, 12, 23, 59, tzinfo=timezone.utc),
    )

    image = cron_runner._build_mngr_image(
        json.loads(plan.model_dump_json()), "/build-context-58213", _recording_image_from_registry
    )

    assert image.base_image == "python:3.12-slim"
    assert image.base_layer_setup_commands == ("ARG MNGR_BASE_LAYER_REFRESH=2026-12",)
    assert len(plan.dockerfile_layers.instruction_batches) == 3
    assert image.applied_layers == tuple(
        (batch, "/build-context-58213") for batch in plan.dockerfile_layers.instruction_batches
    )
