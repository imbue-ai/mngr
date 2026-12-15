from imbue.mngr.errors import MngrError


class ModalMngrError(MngrError):
    """Base error for Modal provider operations."""


class NoSnapshotsModalMngrError(ModalMngrError):
    """Raised when a Modal host has no snapshots available."""


class ModalSandboxTimeoutMngrError(ModalMngrError):
    """Raised when a Modal sandbox fails to come online in time."""


class ModalSandboxDiedMngrError(ModalMngrError):
    """Raised when the Modal sandbox a command was running in is no longer alive."""


class ModalDeployedAppLimitMngrError(ModalMngrError):
    """Raised when the modal-workspace already holds its maximum number of deployed apps.

    The cap is per modal-workspace, so this says nothing about the host being
    created: every concurrent user of it hits the refusal at the same moment,
    and it stays hit until someone stops deployed apps or deletes environments.
    Named so that a burst of these is one greppable line rather than a generic
    deploy failure that has to be read to be understood.
    """

    user_help_text = (
        "The Modal account is out of deployed-app slots. Stop unused apps "
        "(`modal app stop <id> --env <env>`) or delete the environments holding them."
    )


class ModalDeployedFunctionNotFoundMngrError(ModalMngrError):
    """Raised when a function cannot be looked up after a deploy that reported publishing it.

    Why Modal does this is not established: the function may be published and
    Modal slow to say so, or the deploy may have reported a success it did not
    have. So the message carries what would tell the two apart -- what the
    deploy printed, and which apps hold the name.
    """


class ModalDeployRefusedForMissingFunctionMngrError(ModalMngrError):
    """Raised when Modal refuses a deploy into an app over the same missing function id as its last such refusal."""

    def __init__(self, function: str, app_name: str, environment_name: str, function_id: str, refusal: str) -> None:
        self.app_name = app_name
        self.environment_name = environment_name
        self.function_id = function_id
        super().__init__(
            f"Failed to deploy {function} function: Modal again refused a deploy into app {app_name!r} in "
            f"environment {environment_name!r} because it cannot find function {function_id}, which the app's "
            f"current deployment names. Every further deploy into the app reuses that id, so none was attempted. "
            f"Modal's last refusal: {refusal}"
        )


class ModalCliOutputError(ModalMngrError, ValueError):
    """Raised when a `modal ... list --json` payload does not carry the keys we read.

    Loud on purpose. These listings are read to find Modal resources to reap,
    so a key we cannot find yields an empty result that looks exactly like
    "nothing to clean up" and leaks apps, volumes and environments silently.
    """

    user_help_text = "The Modal CLI's JSON output shape may have changed; check `modal --version`."

    def __init__(self, command: str, reason: str) -> None:
        self.command = command
        super().__init__(f"Unexpected output from `{command} --json`: {reason}")


class ModalSnapshotEndpointTimeoutMngrError(ModalMngrError, TimeoutError):
    """Raised when a host's bring-up spends its whole budget waiting for the snapshot endpoint."""

    def __init__(self, app_name: str, timeout_seconds: float) -> None:
        self.app_name = app_name
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"Modal app {app_name!r} did not publish its snapshot_and_shutdown endpoint within "
            f"{timeout_seconds}s. The endpoint is deployed once per app, so concurrent creates "
            f"against the same app queue behind Modal's per-app deploy lock."
        )


class ModalConfigError(ModalMngrError, ValueError):
    """Raised when a ModalProviderConfig combines mutually-incompatible options."""


class ModalProfileNotFoundError(ModalConfigError):
    """The ``modal_profile`` a block names is not in this machine's ``~/.modal.toml`` (or holds no token)."""

    short_remediation: str

    def __init__(self, message: str, short_remediation: str) -> None:
        self.short_remediation = short_remediation
        super().__init__(message)


class ModalHostKeyMissingError(ModalMngrError):
    """Raised when no client key that opens a sandbox is on disk.

    Read paths never mint the client key: it is created once, at host
    creation, under the host's per-host key dir, and the only fallback is the
    operator-installed shared key under the instance key dir. A sandbox with
    neither on this machine cannot be reached from it, so the operation fails
    here instead of opening an SSH connection that would be rejected.
    """

    user_help_text = (
        "This sandbox was created on another device, or before per-host keys existed, so it has to be reached "
        "from the device that created it, or its record synced to this one."
    )
