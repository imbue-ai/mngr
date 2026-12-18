"""Host class for imbue_cloud-leased agents.

Subclasses mngr's ``Host`` so the standard ``mngr create --provider
imbue_cloud_<account> --new-host`` pipeline can adopt a pool host's
pre-baked agent when its state is on disk (the fast path), and fall back
to mngr's standard create flow when it is not (the slow path's rebuilt
container, or a leased container whose agent state ``mngr destroy`` wiped
on an earlier cycle). Adoption is purely an optimization that skips a slow
file-transfer + provisioning round when we can. On either path the
services agent comes out with the lease's ``agent_id``: that id is the
leased host's durable identity on the connector, whose record stub, share
coordinate, and lease-record sweep are all keyed by it. The adopted agent
keeps the bake's name (a constant such as ``system-services``) verbatim.

Overrides:

- ``get_published_endpoints`` asks the provider for the lease's current
  published ports (specs/published-ports), which a restore re-picks; the
  host the fast path builds answers from its lease response.
- ``set_env_vars`` always merges into the pre-baked ``/mngr/env``
  (clobbering would lose ``MNGR_HOST_DIR``/``MNGR_PREFIX``/etc. that
  the pool baking wrote).
- ``create_agent_state`` preserves the bake's name and patches the
  on-disk ``data.json`` in place when the pre-baked agent state is
  present. It rejects an ``options.agent_id`` that mismatches
  ``pre_baked_agent_id`` (the lease dictates the id) and, in the
  fallback path where ``data.json`` is missing, pins ``options.agent_id``
  to the pre-baked id before delegating to ``super()``.
- ``create_agent_work_dir`` and ``provision_agent`` short-circuit to a
  no-transfer + minimal-provision path *only* when the bake's agent
  state was still on disk; otherwise they delegate to ``super()`` and
  let mngr do a full create + provision. ``provision_agent`` cannot judge
  that from disk alone -- the pinned-id full create has by then written a
  ``data.json`` at the pre-baked id -- so ``create_agent_state`` records
  which path it took on the host object. On either path the create's own
  uploads reach the host before its agent starts.
- ``lock_cooperatively``, ``read_file``, ``write_file``,
  ``_read_agent_data_files`` and ``start_agents`` keep the host env file and
  the pre-baked agent's ``data.json`` in memory on the host the fast path
  builds (see ``is_freshly_leased_by_this_process``): before the lock until
  the first command or outer-host step, and again from taking the lock until
  its agents start. The command and outer-host entry points drop what is
  kept before the lock.
"""

import json as _json
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.mngr.config.agent_config_registry import resolve_agent_type
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.file_upload import upload_file_specs
from imbue.mngr.hosts.host import DEFAULT_HOST_LOCK_TIMEOUT_SECONDS
from imbue.mngr.hosts.host import Host
from imbue.mngr.hosts.host import build_create_lock_generation_record_command
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import CreateWorkDirResult
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.primitives import PublishedEndpoint
from imbue.mngr_imbue_cloud.errors import ClaudeConfigPatchError
from imbue.mngr_imbue_cloud.errors import FixedAgentIdError
from imbue.mngr_imbue_cloud.interfaces import LeasePublishedEndpointsInterface


def _parse_create_time(value: Any) -> datetime:
    """Parse a ``create_time`` ISO string from a serialized ``data.json``.

    Returns the parsed datetime. Falls back to ``datetime.now()`` when the
    field is missing or malformed; both cases are unexpected on a healthy
    pool host but still leave us with a usable agent rather than crashing
    create_agent_state.
    """
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


class ImbueCloudHost(Host):
    """A leased pool host.

    The pre-baked agent's id is captured at lease time so
    ``create_agent_state`` either adopts that agent (keeping the bake's name
    and id) or, when its state is gone, creates the agent afresh at that same
    id instead of minting a new one. The agent name is whatever the bake
    wrote (typically a constant such as ``system-services``).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # ``pre_baked_agent_id`` is inherited from the base ``Host`` class
    # (default None on every other provider's hosts; this provider's
    # ``create_host`` populates it from the lease). Keeping it on the base
    # lets ``api/create.py``'s duplicate-name check recognize the adopt
    # scenario without a getattr-on-host shim.
    lease_db_id: str | None = Field(
        default=None,
        frozen=True,
        description="Database id of this lease (UUID returned by /hosts/lease).",
    )
    is_freshly_leased_by_this_process: bool = Field(
        default=False,
        frozen=True,
        description=(
            "Whether this is the host the fast path built right after this process took its lease. Until the "
            "host's agents start it is then the sole writer of the host env file and the pre-baked agent's "
            "data.json, except through commands and outer-host steps, so those files are kept in memory "
            "instead of re-read over SSH."
        ),
    )
    # The provider, under the one interface this host needs of it beyond the
    # generic ``provider_instance``: the lease record's published endpoints.
    published_endpoint_source: LeasePublishedEndpointsInterface = Field(
        frozen=True,
        description="Answers the lease's current published endpoints (specs/published-ports); the provider itself",
    )
    lease_published_endpoints: tuple[PublishedEndpoint, ...] | None = Field(
        default=None,
        frozen=True,
        description=(
            "The published endpoints of the lease response this host was built from, set only on the host the fast "
            "path builds right after its lease; None to ask ``published_endpoint_source`` instead"
        ),
    )

    # Set by ``create_agent_state`` when it found no baked agent state and ran
    # the full create at the pinned id. ``provision_agent`` needs it because
    # that create writes a ``data.json`` at the pre-baked id, so by the time
    # provisioning runs the on-disk check alone would mistake the fresh state
    # for the bake's and skip the full provisioning the container still needs.
    _is_agent_created_without_baked_state: bool = PrivateAttr(default=False)
    _is_host_lock_held: bool = PrivateAttr(default=False)
    _is_sole_writer_window_over: bool = PrivateAttr(default=False)
    # The bytes of the sole-writer files as this host last read or wrote them.
    _sole_writer_content_by_path: dict[Path, bytes] = PrivateAttr(default_factory=dict)

    def _is_sole_writer(self) -> bool:
        # Relies on every write to these files in this window going through
        # this host; a step that may write them some other way must end the
        # window first.
        return self.is_freshly_leased_by_this_process and not self._is_sole_writer_window_over

    def _end_sole_writer_window(self) -> None:
        self._is_sole_writer_window_over = True
        self._sole_writer_content_by_path.clear()

    def _forget_contents_kept_before_the_lock(self) -> None:
        # Before the lock the create runs post-host-create commands (inner and
        # outer), which may write these files without going through this host.
        if not self._is_host_lock_held:
            self._sole_writer_content_by_path.clear()

    @contextmanager
    def lock_cooperatively(
        self, timeout_seconds: float | None = DEFAULT_HOST_LOCK_TIMEOUT_SECONDS
    ) -> Generator[None, None, None]:
        with super().lock_cooperatively(timeout_seconds=timeout_seconds):
            # A holder of the lock before this one may have written the files.
            self._sole_writer_content_by_path.clear()
            self._is_host_lock_held = True
            try:
                yield
            finally:
                self._is_host_lock_held = False
                self._end_sole_writer_window()

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        raise_on_timeout: bool = False,
    ) -> CommandResult:
        self._forget_contents_kept_before_the_lock()
        return super().execute_idempotent_command(
            command, user=user, cwd=cwd, env=env, timeout_seconds=timeout_seconds, raise_on_timeout=raise_on_timeout
        )

    def execute_stateful_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        on_output: Callable[[str, bool], None] | None = None,
    ) -> CommandResult:
        self._forget_contents_kept_before_the_lock()
        return super().execute_stateful_command(
            command, user=user, cwd=cwd, env=env, timeout_seconds=timeout_seconds, on_output=on_output
        )

    def execute_streaming_command(
        self,
        command: str,
        on_line: Callable[[str], None],
        *,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self._forget_contents_kept_before_the_lock()
        return super().execute_streaming_command(command, on_line, env=env, timeout_seconds=timeout_seconds)

    @contextmanager
    def outer_host(self) -> Generator[OuterHostInterface | None, None, None]:
        self._forget_contents_kept_before_the_lock()
        try:
            with super().outer_host() as outer:
                yield outer
        finally:
            self._forget_contents_kept_before_the_lock()

    def _pre_baked_data_path(self, pre_baked_agent_id: AgentId) -> Path:
        return get_agent_state_dir_path(self.host_dir, pre_baked_agent_id) / "data.json"

    def _is_sole_writer_file(self, path: Path) -> bool:
        if path == self.get_host_env_path():
            return True
        return self.pre_baked_agent_id is not None and path == self._pre_baked_data_path(self.pre_baked_agent_id)

    def _remember_sole_writer_content(self, path: Path, content: bytes) -> None:
        if self._is_sole_writer() and self._is_sole_writer_file(path):
            self._sole_writer_content_by_path[path] = content

    def read_file(self, path: Path) -> bytes:
        remembered = self._sole_writer_content_by_path.get(path) if self._is_sole_writer() else None
        if remembered is not None:
            return remembered
        content = super().read_file(path)
        self._remember_sole_writer_content(path, content)
        return content

    def write_file(self, path: Path, content: bytes, mode: str | None = None, is_atomic: bool = True) -> None:
        self._sole_writer_content_by_path.pop(path, None)
        super().write_file(path, content, mode=mode, is_atomic=is_atomic)
        self._remember_sole_writer_content(path, content)

    def _read_agent_data_files(
        self, timeout_seconds: float | None, agent_ids: Sequence[AgentId] | None
    ) -> dict[str, str] | None:
        """Answer a read of the pre-baked agent's ``data.json`` alone from memory, and remember it from any read.

        The create's duplicate-name check reads every agent's ``data.json``, so
        the work-dir and start steps that follow reuse that read of the
        pre-baked agent's.
        """
        pre_baked_agent_id = self.pre_baked_agent_id
        if pre_baked_agent_id is None:
            return super()._read_agent_data_files(timeout_seconds, agent_ids)
        data_path = self._pre_baked_data_path(pre_baked_agent_id)
        remembered = self._sole_writer_content_by_path.get(data_path) if self._is_sole_writer() else None
        if remembered is not None and agent_ids is not None and list(agent_ids) == [pre_baked_agent_id]:
            return {str(pre_baked_agent_id): remembered.decode("utf-8")}
        content_by_agent_dir_name = super()._read_agent_data_files(timeout_seconds, agent_ids)
        content = (content_by_agent_dir_name or {}).get(str(pre_baked_agent_id))
        if content is not None:
            self._remember_sole_writer_content(data_path, content.encode("utf-8"))
        return content_by_agent_dir_name

    def start_agents(self, agent_ids: Sequence[AgentId]) -> None:
        # Starting the pre-baked agent alone, every read of these files during
        # the start precedes that agent's launch; an agent launched before it
        # could already be writing them.
        if list(agent_ids) != [self.pre_baked_agent_id]:
            self._end_sole_writer_window()
        try:
            super().start_agents(agent_ids)
        finally:
            self._end_sole_writer_window()

    def get_published_endpoints(self) -> list[PublishedEndpoint]:
        """The slice's published ports at its current placement, read from the provider's lease record.

        Re-read on every call rather than captured at construction: a restore
        re-picks the box ports, and the provider's lease listing is what moves
        with the host (as the SSH ports do). The host the fast path builds
        answers from its lease response instead: its SSH coordinates come from
        that same response, so it is as current as the connection this host
        uses, and asking again would cost a connector listing.
        """
        if self.lease_published_endpoints is not None:
            return list(self.lease_published_endpoints)
        return self.published_endpoint_source.published_endpoints_for(self.id)

    def set_env_vars(self, env: Mapping[str, str]) -> None:
        """Merge ``env`` into the pre-baked ``/mngr/env`` instead of overwriting.

        The pool host's host env file already contains values that the agent
        runtime needs (``MNGR_HOST_DIR``, ``MNGR_PREFIX``, etc.). The standard
        ``Host.set_env_vars`` would clobber them, so we read-modify-write to
        keep the pre-baked entries that the caller didn't override.
        """
        if not env:
            return
        existing = self.get_env_vars()
        existing.update(env)
        super().set_env_vars(existing)

    def _read_pre_baked_data(self) -> dict[str, Any] | None:
        """Try to read the pre-baked agent's ``data.json`` from the leased container.

        Returns the parsed dict when present, ``None`` when this host has
        no ``pre_baked_agent_id`` (constructed outside the lease flow) or
        the file is missing on disk (e.g. ``mngr destroy`` deleted the
        agent state on a previous lease cycle). Callers use this to
        decide whether the optimized adopt path is available; ``None``
        means "fall back to mngr's standard create flow".
        """
        if self.pre_baked_agent_id is None:
            return None
        try:
            return _json.loads(self.read_text_file(self._pre_baked_data_path(self.pre_baked_agent_id)))
        except FileNotFoundError:
            return None

    def create_agent_work_dir(
        self,
        host: OnlineHostInterface,
        path: Path,
        options: CreateAgentOptions,
    ) -> CreateWorkDirResult:
        """Adopt the pre-baked work_dir when one is on disk, otherwise transfer normally.

        When the pre-baked agent's ``data.json`` is still present on the
        leased container (the common case, right after a fresh lease), we
        skip the file transfer and return the recorded ``work_dir`` -- the
        default workspace template baked it (``target_path = "/home/user/workspace/"``
        in the template's provider blocks) and we just trust whatever was written.

        Otherwise, fall through to mngr's standard ``create_agent_work_dir``
        which runs the configured transfer mode against ``host`` / ``path``.
        """
        data = self._read_pre_baked_data()
        if data is not None:
            recorded_work_dir = data.get("work_dir")
            if isinstance(recorded_work_dir, str) and recorded_work_dir:
                return CreateWorkDirResult(path=Path(recorded_work_dir))
        return super().create_agent_work_dir(host, path, options)

    def create_agent_state(
        self,
        work_dir_path: Path,
        options: CreateAgentOptions,
        created_branch_name: str | None = None,
        checked_out_branch_name: str | None = None,
    ) -> AgentInterface:
        """Adopt the pre-baked agent's state instead of writing a fresh ``data.json``.

        When ``pre_baked_agent_id`` is set (i.e. this is the leased-pool-host
        path), we *load* the existing ``data.json`` from the host -- which the
        bake wrote with ``--template main --template vultr`` and therefore
        already contains the ``additional_commands`` that start
        ``system-interface``, ``cloudflared``, etc. -- and patch only
        the minds-driven fields in place: ``labels`` and ``command``
        (regenerated via ``assemble_command`` so the embedded
        ``<MNGR_PREFIX><name>`` tmux session reference still resolves).
        Everything else (``name``, ``additional_commands``, ``create_time``,
        ``work_dir``, ``agent_type``, the agent UUID baked into the
        ``--session-id`` fallback) is preserved verbatim from the bake: that
        UUID is the lease's ``agent_id``, the identity the connector knows
        the host by, and the name is not part of it.

        Falls back to ``super()`` when ``pre_baked_agent_id`` is unset, and
        to ``super()`` with the id pinned to ``pre_baked_agent_id`` when the
        on-disk ``data.json`` is missing (the slow path's rebuilt container,
        or a lease whose earlier cycle ``mngr destroy`` wiped).
        """
        if self.pre_baked_agent_id is None:
            return super().create_agent_state(
                work_dir_path,
                options,
                created_branch_name=created_branch_name,
                checked_out_branch_name=checked_out_branch_name,
            )
        if options.agent_id is not None and options.agent_id != self.pre_baked_agent_id:
            raise FixedAgentIdError(
                f"imbue_cloud agent id is fixed by the lease ({self.pre_baked_agent_id}); "
                f"caller requested {options.agent_id}. Drop --id to let the lease decide."
            )

        existing = self._read_pre_baked_data()
        if existing is None:
            # No baked agent state on disk: the slow path's rebuilt container,
            # or a leased container whose state an earlier ``mngr destroy``
            # wiped. Run the standard create with the id pinned to the
            # lease's, so the host keeps the agent identity the connector knows
            # it by; the template's create supplies the agent's commands.
            self._is_agent_created_without_baked_state = True
            self._end_sole_writer_window()
            options_with_id = options.model_copy(update={"agent_id": self.pre_baked_agent_id})
            return super().create_agent_state(
                work_dir_path,
                options_with_id,
                created_branch_name=created_branch_name,
                checked_out_branch_name=checked_out_branch_name,
            )

        # Hydrate the agent class with the bake's name, kept verbatim: the
        # caller's ``options.name`` is only the default for the non-adopt
        # paths, and nothing derives an identity from the agent's name.
        agent_type = AgentTypeName(str(existing.get("type", "claude")))
        resolved = resolve_agent_type(agent_type, self.mngr_ctx.config)
        baked_work_dir = Path(str(existing.get("work_dir", str(work_dir_path))))
        create_time = _parse_create_time(existing.get("create_time"))
        baked_name = AgentName(str(existing["name"]))

        agent = resolved.agent_class(
            id=self.pre_baked_agent_id,
            name=baked_name,
            agent_type=agent_type,
            work_dir=baked_work_dir,
            create_time=create_time,
            host_id=self.id,
            host=self,
            mngr_ctx=self.mngr_ctx,
            agent_config=resolved.agent_config,
        )
        new_command = agent.assemble_command(
            host=self,
            agent_args=options.agent_args,
            command_override=options.command,
            initial_message=options.initial_message,
        )

        # Merge labels: the bake's defaults plus the caller's (the latter win).
        merged_labels: dict[str, str] = dict(existing.get("labels") or {})
        merged_labels.update(options.label_options.labels)

        # Build the new data dict by patching the existing one in place. Any
        # bake-time fields we don't explicitly touch (``additional_commands``,
        # ``permissions``, ``start_on_boot``, ``initial_message`` /
        # ``resume_message`` / ``ready_timeout_seconds`` if minds didn't
        # supply replacements, etc.) survive untouched. ``agent_id`` and
        # ``name`` stay the bake's by construction.
        patched: dict[str, Any] = dict(existing)
        patched["command"] = str(new_command)
        patched["labels"] = merged_labels
        if options.initial_message is not None:
            patched["initial_message"] = options.initial_message
        if options.resume_message is not None:
            patched["resume_message"] = options.resume_message
        if options.ready_timeout_seconds is not None:
            patched["ready_timeout_seconds"] = options.ready_timeout_seconds
        # Retarget the bake's pre-set branch to the minds-supplied per-host
        # branch when the caller passes one. Caller-supplied wins; otherwise
        # leave the bake's value intact (e.g. when an external mngr CLI user
        # invokes the lease flow without driving branch naming).
        if created_branch_name is not None:
            patched["created_branch_name"] = created_branch_name
        if checked_out_branch_name is not None:
            patched["checked_out_branch_name"] = checked_out_branch_name

        self.write_text_file(self._pre_baked_data_path(self.pre_baked_agent_id), _json.dumps(patched, indent=2))
        self.execute_idempotent_command(
            build_create_lock_generation_record_command(self.host_dir, self.pre_baked_agent_id)
        )
        return agent

    def provision_agent(
        self,
        agent: AgentInterface,
        options: CreateAgentOptions,
        mngr_ctx: MngrContext,
    ) -> None:
        """Minimal provisioning when the pool host is already provisioned, full otherwise.

        When the pre-baked agent's ``data.json`` is still on disk, the
        container has all the packages and file transfers the default workspace template
        installed and we only need to (a) write the agent env file (so
        ``MNGR_AGENT_NAME`` / ``--env`` overrides land) and (b) patch the
        claude config when ``ANTHROPIC_API_KEY`` is set anywhere in env
        (the LiteLLM key flows through ``--pass-host-env`` for minds, so
        we have to look at host env, not just agent env).

        When ``create_agent_state`` found no baked agent state (the slow
        path's rebuilt container, or a lease whose earlier cycle ``mngr
        destroy`` wiped) it created the agent afresh at the pre-baked id, so
        a ``data.json`` now sits there without the bake's packages behind it;
        the flag it set, or a still-missing ``data.json``, sends this through
        mngr's standard ``provision_agent`` so packages/file transfers/agent-type
        provisioning run from scratch.

        Either way the create's own uploads (``--upload-file``) are on the host
        when this returns, which is before the create starts the agent: mngr's
        provisioning makes them on the full path, and the minimal path writes
        them itself.
        """
        if self._is_agent_created_without_baked_state or self._read_pre_baked_data() is None:
            super().provision_agent(agent, options, mngr_ctx)
            return
        agent_env = self._collect_agent_env_vars(agent, options)
        self._write_agent_env_file(agent, agent_env)
        anthropic_api_key = agent_env.get("ANTHROPIC_API_KEY") or self.get_env_vars().get("ANTHROPIC_API_KEY")
        if anthropic_api_key:
            patch_command = _build_patch_claude_config_command(anthropic_api_key, agent.id, self.host_dir)
            result = self.execute_idempotent_command(patch_command)
            if not result.success:
                raise ClaudeConfigPatchError(
                    f"Failed to patch claude config on imbue_cloud host {self.id}: {result.stderr}"
                )
        self._write_create_uploads(options.provisioning.upload_files)

    def _write_create_uploads(self, uploads: Sequence[UploadFileSpec]) -> None:
        """Write the create's own uploads to a host whose provisioning the bake already ran.

        The uploads an agent type declares were made when the pool host was baked, so only the ones this
        create names are written.
        """
        if not uploads:
            return
        upload_file_specs(self, uploads, self._resolve_remote_home_for_uploads())


def _build_patch_claude_config_command(litellm_key: str, agent_id: AgentId, host_dir: Path) -> str:
    """Build a python one-liner that patches the agent's claude config to approve the new key."""
    claude_config_path = f"{host_dir}/agents/{agent_id}/plugin/claude/anthropic/.claude.json"
    key_suffix = litellm_key[-20:]
    return (
        'python3 -c "'
        "import json; "
        f"p='{claude_config_path}'; "
        "d=json.load(open(p)); "
        f"d['primaryApiKey']='{litellm_key}'; "
        "a=d.setdefault('customApiKeyResponses',{}).setdefault('approved',[]); "
        f"s='{key_suffix}'; "
        "a.append(s) if s not in a else None; "
        "d['customApiKeyResponses']['rejected']=[]; "
        "json.dump(d,open(p,'w'),indent=2)"
        '"'
    )
