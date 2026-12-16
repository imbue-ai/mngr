from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import click
import pluggy
from click_option_group import GroupedOption
from click_option_group import OptionGroup
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.data_types import HostDetails
from imbue.mngr.interfaces.help_topic import TopicHelpPage
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.interfaces.host import HostInterface
from imbue.mngr.interfaces.host import NewHostOptions
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.provider_backend import LazyProviderBackend
from imbue.mngr.interfaces.provider_backend import ProviderBackendInterface
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderInstanceName

hookspec = pluggy.HookspecMarker("mngr")


@hookspec
def register_provider_backend() -> (
    tuple[type[ProviderBackendInterface], type[ProviderInstanceConfig]] | LazyProviderBackend | None
):
    """Register a provider backend with mngr.

    Plugins should implement this hook to register provider backends along with
    their configuration class.

    Return one of:

    - a tuple of ``(backend_class, config_class)`` to register a backend eagerly
      (fine for lightweight backends with no heavy imports), or
    - a ``LazyProviderBackend`` to register only the backend's lightweight
      metadata (name, config class, CLI help text) and defer importing the heavy
      backend implementation -- and its cloud SDK -- until the backend is first
      used. Backends whose module pulls in a large cloud SDK should prefer this
      form so that provider-independent commands (``mngr config``, ``mngr list``,
      ``mngr --help``) do not pay that import cost at startup.
    - ``None`` if not registering a backend.

    The config_class should be a subclass of ProviderInstanceConfig that defines
    the configuration options for this backend.
    """


@hookspec
def register_agent_type() -> tuple[str, type[AgentInterface] | None, type | None] | None:
    """Register an agent type with mngr.

    Types should implement this hook as a static method to register themselves.
    Return a tuple of (agent_type_name, agent_class, config_class) or None.
    - agent_type_name: The string name for this agent type (e.g., "claude", "codex")
    - agent_class: The AgentInterface implementation class. Return ``BaseAgent``
      explicitly if all you need is a config-driven shell command (see
      ``command_agent.py``). Returning ``None`` skips class
      registration entirely, which means ``resolve_agent_type`` will reject the
      name for ``mngr create``; only do this for config-only registrations that
      pair with a separate class registration elsewhere.
    - config_class: The AgentTypeConfig subclass (or None to use AgentTypeConfig)
    """


@hookspec
def register_agent_aliases() -> Mapping[str, str] | None:
    """Register alternate names (aliases) for agent types with mngr.

    Plugins implement this hook to expose short, alternate names for the
    agent types they register via ``register_agent_type``. For example, the
    antigravity plugin can alias ``agy`` to ``antigravity`` so that
    ``mngr create my-agent agy`` is equivalent to
    ``mngr create my-agent antigravity``.

    Return a mapping of ``alias_name -> canonical_agent_type_name``, or None.
    An alias is a name-resolution entry, not a distinct agent type: it is never
    registered into the agent class/config registries, but is resolved to its
    canonical type before any lookup. It is therefore accepted anywhere the
    canonical name is and shares the canonical type's class, config, and
    disabled-plugin handling. The canonical target must be a type the same
    plugin registers; aliases pointing at an unregistered target are skipped.
    An alias whose name collides with an already-registered agent type or
    another alias is skipped so plugins cannot shadow existing types.
    """


@hookspec
def on_before_host_create(name: HostName, provider_name: ProviderInstanceName, mngr_ctx: MngrContext) -> None:
    """[experimental] Called before a new host is created.

    This hook fires before provider.create_host() is called during `mngr create`
    when a new host is being created. It does not fire when an existing host is reused.

    If a hook raises an exception, host creation is aborted.
    """


@hookspec
def on_host_created(host: HostInterface, mngr_ctx: MngrContext) -> None:
    """Called after a new host has been created.

    This hook fires after provider.create_host() completes during `mngr create`
    when a new host was created. It does not fire when an existing host is reused.
    """


@hookspec
def on_before_host_destroy(host: HostInterface, mngr_ctx: MngrContext) -> None:
    """[experimental] Called before a host is destroyed.

    This hook fires before provider.destroy_host() is called. The host is still
    accessible when this hook runs.

    If a hook raises an exception, host destruction is aborted.
    """


@hookspec
def on_host_destroyed(host: HostInterface, mngr_ctx: MngrContext) -> None:
    """[experimental] Called after a host has been destroyed.

    This hook fires after provider.destroy_host() completes. The host's
    infrastructure is gone but the Python object is still available for
    reading metadata (name, id, etc.).
    """


@hookspec
def on_before_initial_file_copy(agent_options: CreateAgentOptions, host: OnlineHostInterface) -> None:
    """[experimental] Called before copying files to create the agent's work directory.

    This hook fires before host.create_agent_work_dir() is called during `mngr create`.
    Only fires when create_work_dir is True.
    """


@hookspec
def on_after_initial_file_copy(
    agent_options: CreateAgentOptions, host: OnlineHostInterface, work_dir_path: Path
) -> None:
    """[experimental] Called after copying files to create the agent's work directory.

    This hook fires after host.create_agent_work_dir() completes during `mngr create`.
    Only fires when create_work_dir is True.
    """


@hookspec
def on_agent_state_dir_created(agent: AgentInterface, host: OnlineHostInterface) -> None:
    """[experimental] Called after the agent's state directory has been created.

    This hook fires inside host.create_agent_state(), after the state directory
    and data.json have been written but before provisioning begins.
    """


@hookspec
def on_before_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """[experimental] Called before provisioning an agent.

    This hook fires before host.provision_agent() is called during `mngr create`.
    """


@hookspec
def on_after_provisioning(agent: AgentInterface, host: OnlineHostInterface, mngr_ctx: MngrContext) -> None:
    """[experimental] Called after provisioning an agent.

    This hook fires after host.provision_agent() completes during `mngr create`.
    """


@hookspec
def on_agent_created(agent: AgentInterface, host: OnlineHostInterface) -> None:
    """Called after an agent has been fully created and started.

    This hook fires at the end of create(), after the agent is started.
    Plugins can use this to perform actions like logging, notifications,
    or custom setup.
    """


@hookspec
def on_before_agent_destroy(agent: AgentInterface, host: OnlineHostInterface) -> None:
    """[experimental] Called before an online agent is destroyed.

    This hook fires before host.destroy_agent() is called. The agent is still
    accessible when this hook runs.

    Only fires for online agents. When an offline host is destroyed (which
    implicitly destroys its agents), on_before_host_destroy fires instead.

    If a hook raises an exception, agent destruction is aborted.
    """


@hookspec
def on_agent_destroyed(agent: AgentInterface, host: OnlineHostInterface) -> None:
    """[experimental] Called after an online agent has been destroyed.

    This hook fires after host.destroy_agent() completes. The agent's state
    directory is gone but the Python object is still available for reading
    metadata (name, id, type, etc.).

    Only fires for online agents. When an offline host is destroyed (which
    implicitly destroys its agents), on_host_destroyed fires instead.
    """


@hookspec
def get_files_for_upgrade(agent: AgentInterface) -> Mapping[Path, HarnessFileSpec] | None:
    """[experimental] Return the generated files (scripts, plugins) this plugin writes into the agent's state dir, keyed by path relative to it.

    Only generated files, not per-agent state the plugin records. Reads no host and no config. Each file has the
    bytes and mode the plugin writes at provisioning. The mapping is one set: `mngr upgrade` rewrites the whole set
    when the agent already has any file of it, and adds nothing otherwise.
    Raises a MngrError when the files cannot be built, which fails only that agent's upgrade. A path the harness or
    another plugin also writes fails the agent's upgrade.
    Returns None when the plugin writes nothing into the agent.
    """


@hookspec
def on_before_send_message(agent: AgentInterface, host: OnlineHostInterface, message: str) -> None:
    """[experimental] Called before delivering an interactive message to an agent.

    Plugins can use this hook to perform pre-message actions such as context
    compaction or logging.
    """


class OptionStackItem(FrozenModel):
    """Specification for a CLI option that plugins can register.

    This provides a typed interface for plugins to add custom CLI options
    to mngr subcommands. The fields correspond to click.Option parameters.
    """

    param_decls: tuple[str, ...] = Field(description="Option names, e.g. ('--my-option', '-m')")
    type: Any = Field(
        default=str,
        description="The click type for the option value",
    )
    default: Any = Field(
        default=None,
        description="Default value if option not provided",
    )
    help: str | None = Field(
        default=None,
        description="Help text shown in --help output",
    )
    is_flag: bool = Field(
        default=False,
        description="Whether this is a boolean flag (no value needed)",
    )
    multiple: bool = Field(
        default=False,
        description="Whether the option can be specified multiple times",
    )
    required: bool = Field(
        default=False,
        description="Whether the option is required",
    )
    envvar: str | None = Field(
        default=None,
        description="Environment variable to read value from",
    )
    flag_value: Any = Field(
        default=None,
        description="Value to use when the option is provided without an argument. "
        "Enables dual flag/value behavior when set (e.g., --opt uses flag_value, --opt VALUE uses VALUE).",
    )

    def to_click_option(self, group: OptionGroup | None = None) -> click.Option:
        """Convert this spec to a click.Option instance.

        If a group is provided, returns a GroupedOption that belongs to that group.
        Otherwise returns a regular click.Option.
        """
        option_class: type[click.Option] = GroupedOption if group else click.Option
        group_kwargs: dict[str, Any] = {"group": group} if group else {}

        # For flag options, don't pass type - click handles it internally
        if self.is_flag:
            return option_class(
                self.param_decls,
                default=self.default,
                help=self.help,
                is_flag=True,
                multiple=self.multiple,
                required=self.required,
                envvar=self.envvar,
                **group_kwargs,
            )
        # When flag_value is set, omit default so click leaves it as UNSET
        # internally. This enables _flag_needs_value=True in click's parser,
        # which allows the option to be used as either a flag (--opt -> flag_value)
        # or with an argument (--opt VALUE -> VALUE). Click resolves UNSET to
        # None when the option is not specified.
        if self.flag_value is not None:
            return option_class(
                self.param_decls,
                type=self.type,
                help=self.help,
                is_flag=False,
                flag_value=self.flag_value,
                multiple=self.multiple,
                required=self.required,
                envvar=self.envvar,
                **group_kwargs,
            )
        return option_class(
            self.param_decls,
            type=self.type,
            default=self.default,
            help=self.help,
            is_flag=False,
            multiple=self.multiple,
            required=self.required,
            envvar=self.envvar,
            **group_kwargs,
        )


@hookspec
def register_cli_options(command_name: str) -> Mapping[str, list[OptionStackItem]] | None:
    """Register custom CLI options for a mngr subcommand.

    Plugins can implement this hook to add custom command-line options
    to mngr subcommands. This is similar to pytest's pytest_addoption hook.

    Return a mapping of group_name -> list[OptionStackItem], or None if no options
    are being added. If the group already exists on the command, new options will
    be merged into it. If the group is new, a new option group will be created.
    """


@hookspec
def on_load_config(config_dict: dict[str, Any]) -> None:
    """Called when loading configuration, before final validation.

    This hook is called right before MngrConfig.model_validate() is called,
    allowing plugins to dynamically modify the configuration dictionary.

    The config_dict is passed by reference, so plugins can modify it in place.
    Any changes made will be reflected in the final config object.

    Use cases:
    - Dynamically set configuration values based on environment
    - Inject plugin-specific defaults
    - Transform or normalize configuration values
    """


@hookspec
def register_cli_commands() -> Sequence[click.Command] | None:
    """Register custom CLI commands with mngr.

    Plugins can implement this hook to add new top-level commands to mngr.
    Return a sequence of click.Command objects to register, or None if not
    registering any commands.

    Each command will be added to the main mngr CLI group and will be available
    as `mngr <command_name>`. The command's name attribute determines the
    subcommand name.

    Example plugin implementation::

        @hookimpl
        def register_cli_commands() -> Sequence[click.Command] | None:
            return [my_custom_command]

        @click.command()
        @click.option("--example", help="An example option")
        def my_custom_command(example: str) -> None:
            logger.info("Running custom command with: {}", example)
    """


@hookspec
def register_help_topics() -> Sequence[TopicHelpPage] | None:
    """Register standalone help topic pages with mngr.

    Plugins implement this hook to contribute topic pages (the kind mngr ships
    for ``address``, ``filter``, etc.); when the plugin is installed they appear
    in ``mngr help`` and are viewable via ``mngr help <topic>``.

    Return a sequence of ``TopicHelpPage`` objects, or None. A topic whose key or
    alias collides with an existing built-in topic is skipped, so plugins cannot
    override mngr's own topics. See the plugin docs (``concepts/plugins.md``) for
    how to author topics.
    """


@hookspec
def override_command_options(
    command_name: str,
    command_class: type,
    params: dict[str, Any],
) -> None:
    """Override or modify command options right before the options object is created.

    This hook is called after CLI argument parsing and config defaults have been
    applied, but before the final command options object is instantiated. Plugins
    can use this to mutate or override any command parameter values.

    The params dict contains all parameters that will be passed to the command
    options class constructor. Plugins should modify this dict in place.

    The command_class is provided so plugins can optionally validate their changes
    by attempting to construct the options object (e.g., command_class(**params)).

    Multiple plugins can implement this hook. They are called in registration
    order, and each plugin receives the params as modified by previous plugins.

    Example plugin implementation::

        @hookimpl
        def override_command_options(
            command_name: str,
            command_class: type,
            params: dict[str, Any],
        ) -> None:
            if command_name == "create" and params.get("type") == "claude":
                # Override the model for claude agents
                params["model"] = "opus"
    """


@hookspec
def get_files_for_deploy(
    mngr_ctx: MngrContext,
    include_user_settings: bool,
    include_project_settings: bool,
    repo_root: Path,
) -> dict[Path, Path | str]:
    """Return files to include when deploying scheduled commands.

    Called during schedule deployment to collect files that should be baked
    into the deployment image. Each plugin can contribute files needed for
    its operation in the remote environment.

    Plugins should respect the include_user_settings and include_project_settings
    flags to allow users to control which files are included. When
    include_user_settings is False, plugins should skip files from the user's
    home directory (paths starting with "~"). When include_project_settings is
    False, plugins should skip unversioned project-specific files.

    When resolving project-relative paths, implementations must use repo_root
    as the base directory rather than the current working directory. This
    ensures correct behavior regardless of where the deploy command is invoked.

    Return a dict mapping destination paths to sources (empty dict if none):
    - Keys are destination Paths on the remote machine. Paths starting
      with "~" are placed relative to the user's home directory
      (e.g. Path("~/.claude.json")). Relative paths (without "~" prefix)
      are placed relative to the project working directory (the Dockerfile
      WORKDIR). Absolute paths are not allowed.
    - Values are either a Path to a local file (whose contents will be
      copied) or a str containing the file contents directly.
    """
    return {}


@hookspec
def modify_env_vars_for_deploy(
    mngr_ctx: MngrContext,
    env_vars: dict[str, str],
) -> None:
    """Mutate the env vars dict for scheduled command deployment.

    Called during schedule deployment after the initial environment variables
    have been assembled from --pass-env and --env-file sources. Each plugin
    can add, update, or remove environment variables needed for its operation
    in the remote environment.

    Plugins mutate env_vars in place: set keys to add or update variables,
    delete keys (via pop/del) to remove them. Plugins are called in
    registration order, so later plugins see changes made by earlier ones.
    """


@hookspec
def agent_field_generators() -> tuple[str, dict[str, Callable[[AgentInterface, OnlineHostInterface], Any]]] | None:
    """[experimental] Return field generators for computing plugin-specific agent fields during listing.

    Each plugin returns (plugin_name, generators) where generators maps field names
    to callables that receive (agent, host) and return a field value (or None to omit).
    Fields are namespaced under plugin.<plugin_name> in AgentDetails.

    Return None to contribute nothing. Generators must be thread-safe and fast
    (they run per-agent in the listing hot path).
    """


@hookspec
def offline_agent_field_generators() -> tuple[str, dict[str, Callable[[DiscoveredAgent, HostDetails], Any]]] | None:
    """[experimental] Return field generators for offline (host-unreachable) agents during listing.

    This is the offline counterpart to ``agent_field_generators``. When an agent's
    host is offline or unreachable, no live agent/host objects exist, so the online
    generators (which receive ``(agent, host)``) cannot run. Instead, each plugin
    returns (plugin_name, generators) where generators maps field names to callables
    that receive the offline ``(discovered_agent, host_details)`` and return a field
    value (or None to omit). Fields are namespaced under plugin.<plugin_name> in
    AgentDetails, exactly like the online path.

    Generators read from ``discovered_agent.certified_data``. What that contains
    depends on how the offline agent was discovered:
    - For an agent on a still-reachable host (e.g. stopped agent, or a host that
      went offline mid-listing), it is the agent's persisted ``data.json``,
      including any ``plugin`` section written via ``agent.set_plugin_data``.
    - For a fully-unreachable host served from a persisted discovery snapshot, it
      is a reconstruction that carries forward the ``plugin`` fields that were on
      AgentDetails the last time the agent was listed online (see
      ``discovered_agent_from_agent_details``).

    Return None to contribute nothing. Generators must be thread-safe and fast
    (they run per-agent in the listing hot path).
    """


class OnBeforeCreateArgs(FrozenModel):
    """Arguments passed to and returned from the on_before_create hook.

    This bundles all the modifiable arguments to the create() API function.
    Plugins can return a modified copy of this object to change the create behavior.

    Note: source_host is not included because it represents the resolved source
    location which should not typically be modified by plugins. The source_path
    within the resolved location can still be modified if needed via the path field.
    """

    model_config = {"arbitrary_types_allowed": True}

    target_host: OnlineHostInterface | NewHostOptions = Field(
        description="The target host (or options to create one) for the agent"
    )
    agent_options: CreateAgentOptions = Field(description="Options for creating the agent")
    create_work_dir: bool = Field(description="Whether to create a work directory")


@hookspec
def on_before_create(args: OnBeforeCreateArgs, mngr_ctx: MngrContext) -> OnBeforeCreateArgs | None:
    """Called at the start of create(), before any work is done.

    This hook allows plugins to inspect and modify the arguments that will be
    used to create an agent. Plugins can modify agent_options, target_host,
    source_path, or create_work_dir by returning a modified OnBeforeCreateArgs.

    Hooks are called in a chain: each hook receives the args as modified by
    previous hooks. Return a modified OnBeforeCreateArgs to change values,
    or return None to pass through unchanged.

    Example plugin implementation::

        @hookimpl
        def on_before_create(args: OnBeforeCreateArgs, mngr_ctx: MngrContext) -> OnBeforeCreateArgs | None:
            if args.agent_options.agent_type == "claude":
                # Override agent name for claude agents
                new_options = args.agent_options.model_copy_update(
                    to_update(args.agent_options.field_ref().name, f"claude-{args.agent_options.name}"),
                )
                return args.model_copy_update(
                    to_update(args.field_ref().agent_options, new_options),
                )
            return None
    """


@hookspec
def on_post_install(plugin_name: str) -> None:
    """[future] Called after a plugin is installed or upgraded."""


@hookspec
def on_startup() -> None:
    """[experimental] Called when mngr starts up, before any command runs."""


@hookspec
def on_before_command(command_name: str, command_params: dict[str, Any]) -> None:
    """[experimental] Called before any command executes.

    Receives the command name and a dict of the resolved command parameters.
    Plugins can raise an exception to abort execution.
    """


@hookspec
def on_after_command(command_name: str, command_params: dict[str, Any]) -> None:
    """[experimental] Called after a command completes successfully."""


@hookspec
def on_error(command_name: str, command_params: dict[str, Any], error: BaseException) -> None:
    """[experimental] Called when a command raises an exception."""


@hookspec
def on_shutdown() -> None:
    """[experimental] Called when mngr is shutting down, after the command has completed."""


@hookspec
def register_hookspecs() -> Any | None:
    """Register additional hookspec modules with the plugin manager.

    Plugins that define their own hooks should implement this to return
    a module containing @hookspec-decorated functions. The module will be
    passed to pm.add_hookspecs() after all plugins are loaded.

    Return a module object, or None if not contributing any hookspecs.
    """
