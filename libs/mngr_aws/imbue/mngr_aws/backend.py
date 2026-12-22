import os
from collections.abc import Mapping
from collections.abc import Sequence
from functools import cached_property
from types import MappingProxyType
from typing import Any
from typing import Final

from botocore.exceptions import BotoCoreError
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.logging import log_span
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import ProviderInstanceConfig
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import ProviderCredentialSourceMissingError
from imbue.mngr.errors import ProviderNotAuthorizedError
from imbue.mngr.interfaces.provider_backend import ProviderBackendInterface
from imbue.mngr.interfaces.provider_instance import ProviderInstanceInterface
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import ProviderBackendName
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr_aws.client import AwsVpsClient
from imbue.mngr_aws.config import AwsConfigError
from imbue.mngr_aws.config import AwsProfileNotFoundError
from imbue.mngr_aws.config import AwsProfileSsoLoginError
from imbue.mngr_aws.config import AwsProviderConfig
from imbue.mngr_aws.plugin import AWS_BACKEND_NAME
from imbue.mngr_aws.plugin import AWS_BUILD_ARGS_HELP
from imbue.mngr_aws.plugin import AWS_START_ARGS_HELP
from imbue.mngr_aws.state_bucket import S3StateBucket
from imbue.mngr_vps.build_args import ParsedVpsBuildOptions
from imbue.mngr_vps.build_args import extract_git_depth
from imbue.mngr_vps.build_args import extract_presence_flag
from imbue.mngr_vps.build_args import extract_root_disk_gb
from imbue.mngr_vps.build_args import extract_single_value_arg
from imbue.mngr_vps.build_args import raise_if_unknown_provider_arg
from imbue.mngr_vps.build_args import raise_if_vps_migration_arg
from imbue.mngr_vps.host_state_store import HostDirBackend
from imbue.mngr_vps.host_state_store import HostStateStore
from imbue.mngr_vps.host_store import VpsHostRecord
from imbue.mngr_vps.instance_offline import OfflineCapableVpsProvider
from imbue.mngr_vps.primitives import VpsDiskGb
from imbue.mngr_vps.primitives import VpsInstanceId
from imbue.mngr_vps.primitives import VpsMemoryMib
from imbue.mngr_vps.primitives import VpsVcpuCount
from imbue.mngr_vps.sizing import VpsInstanceShape
from imbue.mngr_vps.sizing import legacy_shape_with_root_disk

# EC2 states in which the host OS is down (so the SSH-based sweep can't see the
# host) but the instance still exists and must be reconstructed offline.
# ``stopping`` is included so a host doesn't vanish from discovery during the
# (seconds-long) stop transition before it reaches the terminal ``stopped``.
_HOST_DOWN_STATES: Final[frozenset[str]] = frozenset({"stopping", "stopped"})
# The host name is mirrored into the EC2 ``Name`` tag (as ``mngr-<host_name>``).
_HOST_NAME_TAG_KEY: Final[str] = "Name"
# How long a forced stop may take to reach ``stopped``: EC2 gives the guest its
# graceful shutdown before powering it off, which took about four minutes for a
# VM that had run out of memory.
_FORCED_STOP_TIMEOUT_SECONDS: Final[float] = 600.0

# The self-stopping idle watcher (in-container sentinel + host-side systemd
# ``.path``/``.service``) is shared by the base ``OfflineCapableVpsProvider``.
# The AWS oneshot ``.service`` powers the instance off (``shutdown -P now``); EC2
# then applies the instance's ``InstanceInitiatedShutdownBehavior`` -- ``stop``
# (resumable idle-pause, the default) or ``terminate`` -- so no IAM role or awscli
# is needed on the box. See the README "Implementation details".


class ParsedAwsBuildOptions(ParsedVpsBuildOptions):
    """``ParsedVpsBuildOptions`` extended with AWS-specific knobs.

    Returned by ``AwsProvider._parse_build_args`` and consumed by
    ``AwsProvider._create_vps_instance`` so the AWS-only ``--aws-ami=``
    override flows through to ``AwsVpsClient.create_instance`` without
    touching the shared ``VpsClientInterface``.
    """

    ami_id_override: str | None = Field(
        default=None,
        description=(
            "Per-host AMI override from ``--aws-ami=<ami-id>``. When set, "
            "``AwsVpsClient.create_instance`` launches this AMI. When unset, "
            "``AwsProvider._create_vps_instance`` uses the provider config's "
            "``default_ami_id``, or, if that is unset too, the newest Debian 13 "
            "AMI in the region for the instance type's architecture (amd64 or "
            "arm64), resolved from EC2 at create time."
        ),
    )
    spot: bool = Field(
        default=False,
        description=(
            "Per-host opt-in for EC2 spot capacity, from the presence-only "
            "``--aws-spot`` build arg. When True, ``AwsVpsClient.create_instance`` "
            "passes ``InstanceMarketOptions={'MarketType': 'spot'}`` to RunInstances "
            "so the host is billed at the spot price. AWS may reclaim spot instances "
            "with ~2 minutes' interruption notice; the host is terminated, not "
            "stopped, on reclaim. Opt-in only -- safe for ephemeral / experimental "
            "agents, risky for long-lived ones."
        ),
    )


# CLEANUP: drop this table, and the provider's ``_legacy_shape_for_plan``, once
# no host record predates shape recording (the shape is recorded at create).
# The plans in use before shapes were recorded: the provider default plus the
# sizes the Imbue Studio create form offers.
_LEGACY_AWS_INSTANCE_TYPE_SHAPES: Final[Mapping[str, VpsInstanceShape]] = MappingProxyType(
    {
        "t3.small": VpsInstanceShape(vcpu_count=VpsVcpuCount(2), memory_mib=VpsMemoryMib(2048), root_disk_gb=None),
        "t3.medium": VpsInstanceShape(vcpu_count=VpsVcpuCount(2), memory_mib=VpsMemoryMib(4096), root_disk_gb=None),
        "t3.large": VpsInstanceShape(vcpu_count=VpsVcpuCount(2), memory_mib=VpsMemoryMib(8192), root_disk_gb=None),
        "t3a.large": VpsInstanceShape(vcpu_count=VpsVcpuCount(2), memory_mib=VpsMemoryMib(8192), root_disk_gb=None),
        "m6i.large": VpsInstanceShape(vcpu_count=VpsVcpuCount(2), memory_mib=VpsMemoryMib(8192), root_disk_gb=None),
        "t3.xlarge": VpsInstanceShape(vcpu_count=VpsVcpuCount(4), memory_mib=VpsMemoryMib(16384), root_disk_gb=None),
        "m6i.xlarge": VpsInstanceShape(vcpu_count=VpsVcpuCount(4), memory_mib=VpsMemoryMib(16384), root_disk_gb=None),
        "t3.2xlarge": VpsInstanceShape(vcpu_count=VpsVcpuCount(8), memory_mib=VpsMemoryMib(32768), root_disk_gb=None),
    }
)


class AwsProvider(OfflineCapableVpsProvider):
    """AWS-specific provider that discovers hosts via the EC2 DescribeInstances API."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    aws_client: AwsVpsClient = Field(frozen=True, description="EC2 API client")
    aws_config: AwsProviderConfig = Field(frozen=True, description="AWS-specific configuration")

    @cached_property
    def _state_bucket(self) -> S3StateBucket | None:
        """Return the S3 state bucket when it actually exists, else None.

        The bucket is the sole source of truth for agent records and the offline
        host record. None means the bucket does not exist yet (no name
        configured/derivable, or one whose name resolves but ``mngr aws prepare``
        was never run); ``_state_store`` then raises an actionable error. A storage
        error while probing existence propagates rather than masquerading as
        "absent". The existence probe runs at most once per provider lifetime
        (cached).
        """
        return self._resolve_existing_state_bucket()

    def _resolve_existing_state_bucket(self) -> S3StateBucket | None:
        """Build the configured/derived bucket and return it only if it exists.

        Returns None only when the bucket genuinely does not exist (or its name is
        unresolvable). A ``bucket_exists`` storage error propagates -- the bucket
        is required, so an inability to check is an operational failure, not a
        silent "no bucket".
        """
        bucket = self.aws_config.build_state_bucket(self.aws_client.session)
        if bucket is None:
            return None
        if not bucket.bucket_exists():
            logger.debug(
                "S3 state bucket {} does not exist; offline host state is unavailable "
                "(run `mngr aws prepare` to create it)",
                bucket.bucket_name,
            )
            return None
        return bucket

    @cached_property
    def _state_store(self) -> HostStateStore:
        """The external host/agent-record mirror: the S3 bucket, or raise when it is absent.

        Delegates to the shared ``_select_bucket_store``, supplying only the resolved
        S3 bucket, its label, and the ``mngr aws prepare`` remediation command. The
        bucket is required: when it does not exist, the helper raises an actionable
        error pointing at ``mngr aws prepare``. Offline ``host_dir`` reads are a
        separate, bucket-only feature keyed off ``_state_bucket``.
        """
        return self._select_bucket_store(
            self._state_bucket, store_label="S3 state bucket", prepare_command="mngr aws prepare"
        )

    @cached_property
    def _host_dir_backend(self) -> HostDirBackend:
        """Select the offline host_dir backend once: bucket-backed when enabled + present, else no-op.

        Delegates to the shared ``_select_bucket_host_dir_backend``, supplying the
        resolved S3 bucket and the config's ``is_offline_host_dir_enabled`` flag.
        """
        return self._select_bucket_host_dir_backend(
            self._state_bucket, enabled=self.aws_config.is_offline_host_dir_enabled
        )

    def _fetch_provider_instances(self) -> list[dict[str, Any]]:
        """List EC2 instances tagged with this provider's name."""
        return self.aws_client.list_instances(provider_tag=str(self.name))

    def _validate_provider_args_for_create(self) -> None:
        """Refuse to create an EC2 instance under pytest without auto_shutdown_seconds set.

        Mirrors the Modal pattern in ``mngr_modal.backend._create_environment``:
        when ``PYTEST_CURRENT_TEST`` is set, the test harness is responsible
        for configuring the safety net that bounds leaked cost if pytest
        itself is killed. For AWS, that net is cloud-init ``shutdown -P +N``
        (the ``auto_shutdown_seconds`` time cap). Its effect depends on
        ``terminate_on_shutdown``: with the release-test default of ``True``
        the instance self-terminates at the cap (self-cleaning); with ``False``
        (resumable idle-stop) it self-stops, and the conftest session-end
        scanner reaps it. Either way ``auto_shutdown_seconds`` must be set, so
        fail closed here rather than risk an unbounded leak.
        """
        if "PYTEST_CURRENT_TEST" not in os.environ:
            return
        seconds = self._get_effective_auto_shutdown_seconds()
        if not (seconds and seconds > 0):
            raise MngrError(
                "Refusing to create EC2 instance during pytest without "
                "auto_shutdown_seconds set on the AWS provider config. "
                "Set [providers.<instance>] auto_shutdown_seconds = <N> in "
                "the project settings.toml so cloud-init schedules "
                "'shutdown -P +N' and the instance is bounded (terminated or "
                "stopped per terminate_on_shutdown) even if pytest is killed."
            )

    def _legacy_shape_for_plan(self, plan: str) -> VpsInstanceShape | None:
        return legacy_shape_with_root_disk(
            _LEGACY_AWS_INSTANCE_TYPE_SHAPES, plan, VpsDiskGb(self.aws_config.root_disk_size_gb)
        )

    def _parse_build_args(self, build_args: Sequence[str] | None) -> ParsedAwsBuildOptions:
        """Parse AWS-prefixed build args.

        Accepts ``--aws-region=REGION``, ``--aws-instance-type=TYPE``,
        ``--aws-ami=AMI-ID``, ``--aws-root-disk-gb=N`` (the root EBS volume's
        size for this host, overriding the config's ``root_disk_size_gb``),
        ``--aws-spot`` (presence-only), and the shared
        ``--git-depth=N``. ``--aws-ami=`` is the per-host AMI override (when
        omitted, the provider config's ``default_ami_id`` applies, or, if that
        is unset too, the newest Debian 13 AMI for the instance type's
        architecture, resolved from EC2 at create time); ``--aws-spot`` opts
        the host into EC2 spot capacity.

        Composed from the shared low-level helpers rather than the convenience
        ``parse_vps_build_args`` because AWS has knobs beyond region + plan.
        """
        args = list(build_args or ())
        region, args = extract_single_value_arg(args, "--aws-region=")
        instance_type, args = extract_single_value_arg(args, "--aws-instance-type=")
        ami_override, args = extract_single_value_arg(args, "--aws-ami=")
        root_disk_gb, args = extract_root_disk_gb(args, "--aws-root-disk-gb=")
        spot, args = extract_presence_flag(args, "--aws-spot")
        git_depth, args = extract_git_depth(args)
        # FIXME: this allowlist only covers the per-host knobs wired up so far.
        # Other AwsProviderConfig fields could plausibly be exposed as per-host
        # build args but are not yet (today they are settings.toml-only):
        #   --aws-subnet=            (subnet_id)
        #   --aws-vpc=               (vpc_id)
        #   --aws-security-group=    (security_group; existing id or auto-create name)
        #   --aws-ssh-cidr=          (allowed_ssh_cidrs; repeatable)
        #   --aws-iam-profile=       (iam_instance_profile)
        #   --aws-root-volume-type=  (root_volume_type)
        #   --aws-associate-public-ip / --aws-no-associate-public-ip (associate_public_ip)
        #   --aws-eip                (planned, when the destroy-path lifecycle work lands)
        # Add the corresponding extract_* parse and this allowlist entry together.
        valid_args = (
            "--aws-region=",
            "--aws-instance-type=",
            "--aws-ami=",
            "--aws-root-disk-gb=",
            "--aws-spot",
            "--git-depth=",
        )
        docker_build_args: list[str] = []
        for arg in args:
            raise_if_vps_migration_arg(arg)
            raise_if_unknown_provider_arg(arg, "aws", valid_args)
            docker_build_args.append(arg)
        return ParsedAwsBuildOptions(
            region=region or self.aws_config.default_region,
            plan=instance_type or self.aws_config.default_instance_type,
            ami_id_override=ami_override,
            spot=spot,
            git_depth=git_depth,
            root_disk_gb=root_disk_gb,
            docker_build_args=tuple(docker_build_args),
        )

    def _create_vps_instance(
        self,
        parsed: ParsedVpsBuildOptions,
        label: str,
        user_data: str,
        ssh_key_ids: Sequence[str],
        tags: Mapping[str, str],
    ) -> VpsInstanceId:
        """AWS override: thread the per-host AMI override into ``AwsVpsClient.create_instance``.

        Calls through ``self.aws_client`` (the concrete typed AWS client) rather
        than the shared ``self.vps_client`` interface so the AWS-only
        ``ami_id_override`` kwarg is statically visible. ``ami_id_override``
        comes from ``--aws-ami=<ami-id>``; when None, the config's
        ``default_ami_id`` is used, and when that is unset too the newest
        Debian 13 AMI in the region for the instance type's architecture is
        resolved from EC2 just in time. Resolving
        the AMI here (the only create-path call site) rather than in
        ``build_provider_instance`` keeps AMI selection a create-only concern
        so an unresolvable AMI does not hide already-running instances from
        ``mngr list`` / ``connect`` / ``gc``. The create path's ``create_host``
        except handler reverses any SSH key upload that may have happened
        before this raise, so a failed resolution leaves no leaked state.
        """
        aws_parsed = self._require_parsed(parsed, ParsedAwsBuildOptions)
        ami_id_override = aws_parsed.ami_id_override
        spot = aws_parsed.spot
        if ami_id_override:
            effective_ami_id = ami_id_override
        elif self.aws_config.default_ami_id:
            effective_ami_id = self.aws_config.default_ami_id
        else:
            effective_ami_id = self.aws_client.resolve_default_ami_id(parsed.plan)
        return self.aws_client.create_instance(
            label=label,
            region=parsed.region,
            plan=parsed.plan,
            user_data=user_data,
            ssh_key_ids=ssh_key_ids,
            tags=tags,
            ami_id_override=effective_ami_id,
            spot=spot,
            root_disk_gb=parsed.root_disk_gb,
        )

    # The shared ``OfflineCapableVpsProvider._list_provider_vps_entries``
    # (cached listing -> non-empty main_ip) covers AWS unchanged: a stopped EC2
    # instance loses its ephemeral IP and is excluded by the non-empty IP check.

    # Native EC2 stop/start (idle-pause + resume) -- the base
    # OfflineCapableVpsProvider owns the orchestration; here we supply only the
    # EC2-specific cloud-API hooks.

    def _pause_cloud_instance(self, instance_id: VpsInstanceId) -> None:
        with log_span("Stopping EC2 instance"):
            self.aws_client.stop_instance(instance_id)

    def _force_pause_cloud_instance(self, instance_id: VpsInstanceId) -> None:
        with log_span("Force-stopping EC2 instance"):
            self.aws_client.stop_instance(instance_id, timeout_seconds=_FORCED_STOP_TIMEOUT_SECONDS, is_forced=True)

    def _resume_cloud_instance(self, instance_id: VpsInstanceId) -> str:
        with log_span("Starting EC2 instance"):
            return self.aws_client.start_instance(instance_id)

    # Self-stopping idle watcher (in-container sentinel + host-side systemd)

    @property
    def _supports_bare_isolation(self) -> bool:
        # EC2 supports stop/start, and the bare idle path self-stops the instance
        # via InstanceInitiatedShutdownBehavior, so bare placement is supported.
        return True

    def _provider_instance_kind(self) -> str:
        return "EC2 instance"

    # The base ``OfflineCapableVpsProvider`` owns the idle-watcher install (the
    # in-container sentinel ``shutdown.sh``, the host-side systemd ``.path``/
    # ``.service`` pair, and the bare poweroff). AWS's ``.service`` body is the
    # default ``shutdown -P now`` (EC2 then applies its
    # ``InstanceInitiatedShutdownBehavior``), so AWS overrides none of those hooks.

    # Offline discovery (so STOPPED hosts list + resolve by name from the bucket)

    def _host_name_tag_key(self) -> str:
        # The host name is mirrored into the EC2 ``Name`` tag (as ``mngr-<host_name>``);
        # the shared ``_offline_discovered_host_from_instance`` reads it through here.
        return _HOST_NAME_TAG_KEY

    def _remirror_host_name(self, host_record: VpsHostRecord, name: HostName) -> None:
        """Re-stamp the EC2 ``Name`` tag (read by offline discovery) after a rename."""
        if host_record.config is None:
            return
        self.aws_client.set_instance_tags(
            host_record.config.vps_instance_id, {self._host_name_tag_key(): f"mngr-{name}"}
        )

    def _is_instance_offline(self, instance: Mapping[str, Any]) -> bool:
        """Whether the EC2 instance's OS is down (stopping or stopped).

        EC2 power state rides along for free in the ``DescribeInstances`` listing,
        so this needs no extra call. Gate on state, not ``main_ip`` -- a
        ``stopping`` instance can still report a public IP while its OS is already
        off, and gating on the IP would make the host vanish for the (seconds-long)
        stop transition.
        """
        return instance.get("state") in _HOST_DOWN_STATES


# The fix for a provider whose ambient credential chain resolves nothing.
_AMBIENT_CREDENTIALS_REMEDIATION: Final[str] = (
    "run `aws configure` (or set AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, or AWS_PROFILE)"
)


def _aws_credential_source_missing_error(
    name: ProviderInstanceName, error: AwsConfigError, short_reason: str
) -> ProviderCredentialSourceMissingError:
    """The error for a block whose profile login this machine lacks (no such profile, or no current SSO login).

    Both resolve outside mngr (``aws configure``, ``aws sso login``) and restart
    nothing, so discovery keeps re-checking the provider rather than ending its poller.
    """
    return ProviderCredentialSourceMissingError(
        name,
        reason=str(error),
        short_remediation=error.short_remediation,
        short_reason=short_reason,
        user_help_text=f"{error}\nSet it up on this machine, or edit the connection to use another credential.",
    )


def _aws_not_authorized_error(
    name: ProviderInstanceName, reason: str, short_remediation: str
) -> ProviderNotAuthorizedError:
    """Build a ``ProviderNotAuthorizedError`` with AWS-specific, actionable help text.

    The generic unavailable help text tells the user to "start Docker", which is wrong
    advice for an AWS credential failure -- so we curate the guidance toward resolving
    the boto3 credential chain. ``ProviderNotAuthorizedError`` is a
    ``ProviderUnavailableError`` subclass, so read paths (``mngr list`` / ``gc`` /
    discovery) still treat the provider as unavailable rather than silently empty.
    """
    help_text = (
        "AWS could not be reached. Check, in order:\n"
        "  - credentials: run `aws configure` (or set AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, "
        "or AWS_PROFILE);\n"
        "  - one-time setup: run `mngr aws prepare` if you have not yet.\n"
        f"Or disable the provider: mngr config set --scope user providers.{name}.is_enabled false"
    )
    return ProviderNotAuthorizedError(
        name, reason=reason, short_remediation=short_remediation, user_help_text=help_text
    )


class AwsProviderBackend(ProviderBackendInterface):
    """Backend for creating AWS EC2 VPS Docker provider instances."""

    @staticmethod
    def get_name() -> ProviderBackendName:
        return AWS_BACKEND_NAME

    @staticmethod
    def get_description() -> str:
        return "Runs agents in Docker containers on AWS EC2 instances"

    @staticmethod
    def get_config_class() -> type[ProviderInstanceConfig]:
        return AwsProviderConfig

    @staticmethod
    def get_build_args_help() -> str:
        return AWS_BUILD_ARGS_HELP

    @staticmethod
    def get_start_args_help() -> str:
        return AWS_START_ARGS_HELP

    @staticmethod
    def build_provider_instance(
        name: ProviderInstanceName,
        config: ProviderInstanceConfig,
        mngr_ctx: MngrContext,
    ) -> ProviderInstanceInterface:
        if not isinstance(config, AwsProviderConfig):
            raise MngrError(f"Expected AwsProviderConfig, got {type(config).__name__}")

        # A missing/unresolvable AWS session means EC2 was never reached: the
        # state is *unknown* (agents may still exist on a configured account we
        # transiently couldn't auth to). That is ProviderNotAuthorizedError (a
        # ProviderUnavailableError), NOT ProviderEmptyError -- read paths (mngr
        # list / gc) treat it as an unavailable provider that stays visible
        # rather than silently vanishing from the listing. Host-creation paths
        # surface this same error directly (no override -- create just calls
        # build_provider_instance first), so we use a single exit shape for
        # both read and create paths, matching the Azure pattern. AMI selection
        # is a create-only concern and is deliberately NOT validated here --
        # see AwsProvider._create_vps_instance for the just-in-time resolution
        # and the rationale.
        try:
            session = config.get_session()
        except AwsProfileNotFoundError as e:
            raise _aws_credential_source_missing_error(
                name, e, short_reason=f"AWS profile {config.aws_profile!r} is not set up on this machine"
            ) from e
        except AwsProfileSsoLoginError as e:
            raise _aws_credential_source_missing_error(
                name,
                e,
                short_reason=f"AWS profile {config.aws_profile!r} has no current single-sign-on login on this machine",
            ) from e
        except AwsConfigError as e:
            # The config error already says what is wrong with the block or the profile
            # (refused mfa_serial, half a key pair, a refused assume-role); it names its own
            # fix when it has a more specific one than the ambient-chain setup.
            raise _aws_not_authorized_error(
                name, reason=str(e), short_remediation=e.short_remediation or _AMBIENT_CREDENTIALS_REMEDIATION
            ) from e
        except (ValueError, BotoCoreError) as e:
            raise _aws_not_authorized_error(
                name, reason="AWS credentials not configured", short_remediation=_AMBIENT_CREDENTIALS_REMEDIATION
            ) from e

        aws_client = AwsVpsClient(
            session=session,
            region=config.default_region,
            security_group=config.security_group,
            subnet_id=config.subnet_id,
            vpc_id=config.vpc_id,
            allowed_ssh_cidrs=config.allowed_ssh_cidrs,
            published_ports=config.firewall_published_port_declarations(),
            associate_public_ip=config.associate_public_ip,
            root_volume_size_gb=config.root_disk_size_gb,
            root_volume_type=config.root_volume_type,
            iam_instance_profile=config.iam_instance_profile,
            terminate_on_shutdown=config.terminate_on_shutdown,
            container_ssh_port=config.container_ssh_port,
        )

        return AwsProvider(
            name=name,
            host_dir=config.host_dir,
            mngr_ctx=mngr_ctx,
            config=config,
            vps_client=aws_client,
            aws_client=aws_client,
            aws_config=config,
        )
