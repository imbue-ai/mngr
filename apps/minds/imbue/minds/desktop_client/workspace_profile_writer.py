"""The workspace profile snapshot (spec section 8), and the command that writes it into an older workspace.

The snapshot (``data/.state/profile/account.json``) is the read-only copy of the account-keyed
settings a workspace's apps consume, written only by a client outside the workspace. It names
the workspace's account and owner, and carries the owning account's keybindings (the one
setting a workspace app reads). The timezone (``data/.state/user_timezone``) is the creating
client's zone, written exactly once, when the file does not exist (spec section 8.4); the
template's bootstrap applies it at boot. Later changes are the user's, made from Workspace
settings through ``workspace_timezone.py``.

A workspace that serves ``PUT /api/workspace/profile`` and ``PUT /api/workspace/timezone`` is
written by the front end, through those routes, while a window is open: when the workspace is
opened and when its account's settings change
(``frontend/src/platform/workspace/heldSettings.ts``, from what ``ui_api_held_settings``
answers). A new workspace holds both before any window opens it, from the initial data its
create hands it (``workspace_initial_data``). This backend's commands write nothing into such a
workspace.

What the writer here keeps is ``mngr exec`` for a workspace whose status names neither
operation, on a template from before the routes: on create (once the agent creator has found
that the new workspace's template ignored its initial data), on every sync pass in which a
running workspace's resolved snapshot differs from the one last written (a content hash kept
per workspace under the install), and on an association change. It runs nothing in a workspace
that could not be asked which routes it serves, nor in one too new for this build.
"""

import hashlib
import json
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.session_store import get_owning_account_id_for_workspace
from imbue.minds.desktop_client.settings.resolve import resolve_keybindings
from imbue.minds.desktop_client.settings.storage import load_settings_context
from imbue.minds.desktop_client.share_materials_injection import atomic_write_clause
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_update_state import is_workspace_readable
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs.workspace_timezone import USER_TIMEZONE_PATH
from imbue.mngr.primitives import AgentId

# The snapshot path inside a workspace, relative to its root. The template's
# ``workspace_profile`` library reads the snapshot; the contract fixture beside this module
# pins its format and keys cross-repo.
WORKSPACE_PROFILE_SNAPSHOT_PATH: Final[str] = "data/.state/profile/account.json"

# The snapshot shape this build writes; bumped only when a reader must tell shapes apart.
SNAPSHOT_FORMAT: Final[int] = 1

_WRITE_EXEC_TIMEOUT_SECONDS: Final[float] = 60.0

_OPERATIONS_WITH_A_COMMAND: Final[frozenset[WorkspaceOperation]] = frozenset(
    {WorkspaceOperation.PROFILE_WRITE, WorkspaceOperation.TIMEZONE_WRITE}
)


@pure
def build_profile_snapshot_document(
    account_id: str,
    device_id: str,
    written_at: datetime,
    # The account's keybinding assignments, the one setting key the template consumes
    # (workspace_profile_contract.json pins the key cross-repo).
    keybindings: dict[str, dict[str, tuple[str, ...]]],
) -> dict[str, object]:
    """The snapshot document for a workspace owned by ``account_id`` (``local`` when unassociated).

    The owner's user id is the account id: a workspace is associated with at most one
    account, and that account's user is its owner.
    """
    return {
        "snapshot_format": SNAPSHOT_FORMAT,
        "account_id": account_id,
        "owner_user_id": account_id,
        "written_at": written_at.isoformat(),
        "written_by": device_id,
        "keybindings": {
            app: {action: list(chords) for action, chords in by_action.items()}
            for app, by_action in keybindings.items()
        },
    }


@pure
def profile_snapshot_content_hash(document: dict[str, object]) -> str:
    """The hash deciding whether a workspace's snapshot must be rewritten.

    ``written_at`` is excluded: it changes on every write, and hashing it would make every
    pass rewrite every snapshot.
    """
    stable = {key: value for key, value in document.items() if key != "written_at"}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode("utf-8")).hexdigest()


@pure
def _snapshot_clause(document: dict[str, object]) -> str:
    return atomic_write_clause(WORKSPACE_PROFILE_SNAPSHOT_PATH, json.dumps(document, indent=2), "tmp_profile")


@pure
def _timezone_once_clause(timezone_name: str) -> str:
    """One shell clause writing the device's zone to the timezone file only when it does not exist."""
    encoded_write = atomic_write_clause(USER_TIMEZONE_PATH, timezone_name + "\n", "tmp_zone")
    return f"{{ test -f {USER_TIMEZONE_PATH} || {{ {encoded_write}; }}; }}"


class WorkspaceProfileWriter(MutableModel):
    """Writes the profile snapshot (and the create-time timezone) over ``mngr exec`` into workspaces on a template
    from before the routes the front end writes them through."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    mngr_caller: MngrCaller = Field(frozen=True, description="Runs the in-workspace writes of an older template")
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description="Asks a workspace which routes it serves; None reads every workspace as serving none",
    )
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Places each workspace's host")
    session_store: MultiAccountSessionStore | None = Field(
        frozen=True, description="Resolves each workspace's owning account; None keys everything to the device"
    )
    settings_store: AccountSettingsStore | None = Field(
        frozen=True,
        description="Answers each account's keybindings for the snapshot; None resolves the declared defaults",
    )
    device_id: str = Field(frozen=True, description="This install's device id, the snapshot's written_by")
    hashes_dir: Path = Field(
        frozen=True, description="Directory holding one <agent_id> file per workspace: the last-written content hash"
    )

    def _hash_path(self, agent_id: AgentId) -> Path:
        return self.hashes_dir / str(agent_id)

    def _resolve_snapshot_document(self, agent_id: AgentId) -> dict[str, object]:
        account_id = get_owning_account_id_for_workspace(
            session_store=self.session_store, workspace_any_id=str(agent_id)
        )
        settings_context = load_settings_context(None, self.settings_store, account_id)
        return build_profile_snapshot_document(
            account_id, self.device_id, datetime.now(timezone.utc), resolve_keybindings(settings_context)
        )

    def _stored_hash(self, agent_id: AgentId) -> str:
        try:
            return self._hash_path(agent_id).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except OSError as e:
            logger.warning("Could not read the workspace profile hash for {}: {}", agent_id, e)
            return ""

    def _store_hash(self, agent_id: AgentId, content_hash: str) -> None:
        try:
            self.hashes_dir.mkdir(parents=True, exist_ok=True)
            self._hash_path(agent_id).write_text(content_hash, encoding="utf-8")
        except OSError as e:
            logger.warning("Could not store the workspace profile hash for {}: {}", agent_id, e)

    def mark_profile_stale(self, agent_id: AgentId) -> None:
        """Forget the last-written hash so the next pass rewrites the snapshot (an association changed)."""
        try:
            self._hash_path(agent_id).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not drop the workspace profile hash for {}: {}", agent_id, e)

    def _operations_left_to_the_command(self, agent_id: AgentId) -> frozenset[WorkspaceOperation]:
        """Which of the snapshot and the timezone this backend writes by its command: those the workspace's
        status does not name. Neither for a workspace that could not be asked, or that is too new for this build
        to run anything in."""
        if self.workspace_routes is None:
            return _OPERATIONS_WITH_A_COMMAND
        status = self.workspace_routes.read_status(agent_id)
        if status.reach is WorkspaceRouteReach.NOT_REACHED:
            logger.debug("Could not ask {} which routes it serves: {}", agent_id, status.failure_detail)
            return frozenset()
        if is_workspace_too_new(self.workspace_routes, agent_id):
            return frozenset()
        return frozenset(operation for operation in _OPERATIONS_WITH_A_COMMAND if not status.is_serving(operation))

    def _exec_write(self, agent_id: AgentId, clauses: list[str]) -> bool:
        address = build_agent_address(agent_id, self.backend_resolver)
        result = self.mngr_caller.call(
            ["exec", address, " && ".join(clauses), "--no-start"], timeout=_WRITE_EXEC_TIMEOUT_SECONDS
        )
        if result.returncode != 0:
            logger.debug("Could not write the profile into {}: {}", agent_id, result.stderr.strip()[-300:])
            return False
        return True

    def write_profile_for_create(self, agent_id: AgentId, timezone_name: str) -> bool:
        """The create-time write into a workspace from before the routes: the snapshot, plus the device's zone
        when no timezone file exists yet. Whether the command ran and landed.

        Best-effort: a workspace the write cannot reach gets its snapshot from the next sync
        pass, and a timezone only if it is created again, which is an accepted loss.
        """
        operations = self._operations_left_to_the_command(agent_id)
        # CLEANUP: remove this whole writer (with its hashes directory, ``mark_profile_stale`` and their callers)
        # once SECURITY_FLOOR_VERSION reaches the first template release that serves the workspace routes: this
        # command is all it does. ``build_profile_snapshot_document`` stays, for ``ui_api_held_settings``.
        clauses: list[str] = []
        document: dict[str, object] | None = None
        if WorkspaceOperation.PROFILE_WRITE in operations:
            document = self._resolve_snapshot_document(agent_id)
            clauses.append(_snapshot_clause(document))
        if timezone_name and WorkspaceOperation.TIMEZONE_WRITE in operations:
            clauses.append(_timezone_once_clause(timezone_name))
        if not clauses or not self._exec_write(agent_id, clauses):
            return False
        if document is not None:
            # Stored so the next sync pass does not rewrite an unchanged snapshot.
            self._store_hash(agent_id, profile_snapshot_content_hash(document))
        return True

    def sync_profiles(self) -> None:
        """One pass: rewrite the snapshot of every running workspace from before the routes whose resolved content
        moved.

        A workspace never written to (no stored hash) is written too, which is how workspaces
        created before this build get their first snapshot. A failed write keeps the previous
        hash and retries next pass.
        """
        for agent_id, host_state in self.backend_resolver.list_active_workspace_host_states().items():
            # An unknown host state counts as reachable, per the resolver's contract; the
            # exec's --no-start keeps a stopped workspace stopped either way.
            if not is_workspace_readable(host_state):
                continue
            document = self._resolve_snapshot_document(agent_id)
            if profile_snapshot_content_hash(document) == self._stored_hash(agent_id):
                continue
            if WorkspaceOperation.PROFILE_WRITE not in self._operations_left_to_the_command(agent_id):
                continue
            # CLEANUP: remove this command with the whole writer (see ``write_profile_for_create``) once
            # SECURITY_FLOOR_VERSION reaches the first template release that serves the workspace routes.
            if self._exec_write(agent_id, [_snapshot_clause(document)]):
                self._store_hash(agent_id, profile_snapshot_content_hash(document))
