"""Keeps the labels inside a workspace's machine in step with the workspace's record.

A workspace's record is the truth for its display name and colour: every
client shows what the record says, and another client (the web, another
desktop) renames or recolours a workspace by writing the record alone. The
desktop also reads both from labels inside the machine, so each sync pass
writes a record's name or colour into the labels that differ from it. Only the
labels are written: the machine's host name changes when this desktop itself
renames, since a rename made elsewhere changes the display name alone.

The record is the truth as the connector holds it, so the pass is given only
the accounts whose records it has just read from there: a copy that could not
be read may hold a name another desktop has since replaced, in the record and
in the label.

A workspace with no record keeps its labels as the truth, and nothing here
touches it.
"""

from collections.abc import Sequence
from typing import Final

from loguru import logger

from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_COLOR_LABEL
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_DISPLAY_NAME_LABEL
from imbue.minds.desktop_client.workspace_color_writes import WorkspaceColorWrites
from imbue.minds.desktop_client.workspace_record_store import WorkspaceLabelCorrection
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_update_state import is_workspace_readable
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.mngr.primitives import AgentId

_LABEL_WRITE_TIMEOUT_SECONDS: Final[float] = 120.0


def write_records_to_labels(
    record_store: WorkspaceRecordStore,
    user_ids: Sequence[str],
    *,
    mngr_caller: MngrCaller,
    backend_resolver: BackendResolverInterface,
    color_writes: WorkspaceColorWrites,
    # Asks a workspace whether it is too new for this build; None where no workspace can be asked.
    workspace_routes: WorkspaceRoutesClient | None,
) -> None:
    """Write each record's display name and colour into the labels of its workspace where they differ.

    ``user_ids`` are the accounts whose records were read from the connector
    in this pass. Only a running workspace whose provider answered its latest
    poll is written to; any other is corrected on the first pass after it can
    be reached. A write that fails is tried again on the next pass. A workspace
    that is too new for this build is never written to: its labels are the
    business of an app that knows its template.
    """
    host_state_by_agent = backend_resolver.list_active_workspace_host_states()
    errored_provider_names = {str(name) for name in backend_resolver.get_provider_errors()}
    for user_id in user_ids:
        for listed in record_store.list_label_corrections(user_id, backend_resolver):
            agent_id = AgentId(listed.agent_id)
            if agent_id not in host_state_by_agent or not is_workspace_readable(host_state_by_agent[agent_id]):
                continue
            info = backend_resolver.get_agent_display_info(agent_id)
            if info is not None and info.provider_name is not None and info.provider_name in errored_provider_names:
                continue
            if is_workspace_too_new(workspace_routes, agent_id):
                continue
            # A colour the user is picking right now is written under this same
            # slot, record included, so the correction is worked out again once
            # the slot is held.
            with color_writes.turn_to_write(agent_id):
                correction = record_store.label_correction_for(user_id, listed.agent_id, backend_resolver)
                if correction is not None:
                    _write_correction(correction, mngr_caller=mngr_caller, backend_resolver=backend_resolver)


def _write_correction(
    correction: WorkspaceLabelCorrection, *, mngr_caller: MngrCaller, backend_resolver: BackendResolverInterface
) -> None:
    agent_id = AgentId(correction.agent_id)
    labels: list[str] = []
    if correction.display_name is not None:
        labels.extend(["--label", f"{WORKSPACE_DISPLAY_NAME_LABEL}={correction.display_name}"])
    if correction.color is not None:
        labels.extend(["--label", f"{WORKSPACE_COLOR_LABEL}={correction.color}"])
    result = mngr_caller.call(
        ["label", build_agent_address(agent_id, backend_resolver), *labels], timeout=_LABEL_WRITE_TIMEOUT_SECONDS
    )
    if result.returncode != 0:
        logger.warning("Deferred the labels of {} that follow its record: {}", agent_id, result.stderr.strip()[-300:])
        return
    logger.info("Wrote the name and colour of machine record {} to the labels that differed", agent_id)
    # Discovery reads the labels again on its next snapshot; until then the
    # resolver answers what was just written, so the next pass does not write it again.
    if correction.display_name is not None:
        backend_resolver.set_workspace_name_override(agent_id, correction.display_name, None)
    if correction.color is not None and isinstance(backend_resolver, MngrCliBackendResolver):
        backend_resolver.set_workspace_color_locally(agent_id, correction.color)
