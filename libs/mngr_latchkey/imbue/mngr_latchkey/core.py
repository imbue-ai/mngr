"""Single wrapper around all interactions with the latchkey CLI.

The ``Latchkey`` class consolidates four responsibilities that all
ultimately shell out to the same upstream binary:

1. Spawning and tracking the single shared ``latchkey gateway``
   subprocess (one for all minds-managed agents).
2. Deriving the gateway's shared password and minting per-agent
   permissions-override JWTs via ``latchkey gateway create-jwt``.
3. Probing credential status for a service via ``latchkey services info``.
4. Launching the interactive ``latchkey auth browser`` flow when the user
   needs to authenticate.

Keeping these in one class means there is exactly one place that knows
about the binary path, the shared ``LATCHKEY_DIRECTORY``, and the global
locking concerns, and exactly one place to mock or replace when something
needs to change.
"""

import errno
import hashlib
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from enum import auto
from functools import cached_property
from importlib import resources
from pathlib import Path
from typing import Final

from loguru import logger
from packaging.version import InvalidVersion
from packaging.version import Version
from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr
from pydantic import SecretStr
from pydantic import computed_field

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessSetupError
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.concurrency_group.local_process import RunningProcess
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.logging import log_span
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr_latchkey._spawn import spawn_latchkey_ensure_browser
from imbue.mngr_latchkey.additional_services import AdditionalServicesCatalogError
from imbue.mngr_latchkey.additional_services import additional_service_registration_entries
from imbue.mngr_latchkey.app_name_prefix import inject_app_name_prefix_into_env
from imbue.mngr_latchkey.custom_services import custom_service_catalog_payload
from imbue.mngr_latchkey.custom_services import is_mcp_login_registration
from imbue.mngr_latchkey.custom_services import readable_custom_service_entries
from imbue.mngr_latchkey.custom_services import without_custom_service_entries
from imbue.mngr_latchkey.devices import DesktopDeviceIdentity
from imbue.mngr_latchkey.devices import build_local_device_env
from imbue.mngr_latchkey.encryption_key import LATCHKEY_ENCRYPTION_KEY_ENV_VAR
from imbue.mngr_latchkey.encryption_key import LatchkeyEncryptionKeyPermissionError
from imbue.mngr_latchkey.encryption_key import inject_encryption_key_into_env
from imbue.mngr_latchkey.encryption_key import load_or_create_encryption_key
from imbue.mngr_latchkey.service_plugins import KNOWN_SERVICE_PLUGINS
from imbue.mngr_latchkey.service_plugins import plugins_dir
from imbue.mngr_latchkey.service_plugins import service_plugin_catalog_payload
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import default_permissions_path
from imbue.mngr_latchkey.store import ensure_admin_permissions_file
from imbue.mngr_latchkey.store import ensure_browser_log_path
from imbue.mngr_latchkey.store import forward_events_log_path
from imbue.mngr_latchkey.store import hosts_dir
from imbue.mngr_latchkey.store import plugin_data_dir as _plugin_data_dir
from imbue.mngr_latchkey.store import save_permissions

# Default value for :attr:`Latchkey.latchkey_binary` -- the bare
# command name, looked up on ``PATH`` by every spawn site via
# :func:`shutil.which` / direct ``execvp``. Callers that bundle their
# own copy of the upstream latchkey CLI (e.g. minds' Electron shell)
# pass the absolute path explicitly via ``Latchkey(latchkey_binary=...)``.
LATCHKEY_BINARY: Final[str] = "latchkey"

_DEFAULT_LISTEN_HOST: Final[str] = "127.0.0.1"

# Maximum time to wait after spawning the ``latchkey gateway`` subprocess
# for it to bind its listen port. Without this, ``_spawn_gateway`` could
# publish a fresh port to callers while the child was still in
# its startup window, and a second ``ensure_gateway_started`` caller's
# liveness probe would fail and trigger a spurious second spawn.
_GATEWAY_BIND_TIMEOUT_SECONDS: Final[float] = 10.0
_GATEWAY_BIND_POLL_INTERVAL_SECONDS: Final[float] = 0.05

# How much of a spawning gateway's own output a failed bind reports: the last
# lines it printed, each cut to a bounded length. Enough to hold a startup
# error and the frames just above it, small enough to stay one readable log
# record (and so one Sentry breadcrumb) per failed spawn.
_GATEWAY_OUTPUT_TAIL_MAX_LINES: Final[int] = 20
_GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS: Final[int] = 300

# Maximum request body size the gateway accepts, passed as ``--max-body-size``
# to every gateway spawn (here and in :mod:`imbue.mngr_latchkey.remote.provisioning`).
# The upstream default is 10 MiB, which is fine for API calls but not for git:
# the gateway natively proxies GitHub's git smart-HTTP endpoints
# (``/gateway/https://github.com/...``, ``github-git`` scope), and a push's
# packfile scales with repo history (the first push of a repository carries
# the whole of it).
# The gateway buffers each request body in memory, so this caps transient
# per-request memory; it costs nothing until a request is actually that large.
# The doorway of a remote host's machine is given a lower limit of its own
# (``libs/doorway/package/build.mjs``).
GATEWAY_MAX_BODY_SIZE_BYTES: Final[int] = 512 * 1024 * 1024

# Services-info / create-jwt are normally instant but can stall on slow keychains.
# The auth-browser flow waits on a real human and is intentionally untimed.
_SERVICES_INFO_TIMEOUT_SECONDS: Final[float] = 15.0
_CREATE_JWT_TIMEOUT_SECONDS: Final[float] = 15.0

# Empirically, reencryption takes around 0.1s.
_REENCRYPT_TIMEOUT_SECONDS: Final[float] = 5.0

# A run against another machine's store also migrates it when that machine's
# CLI is older than this one.
_FOREIGN_STORE_TIMEOUT_SECONDS: Final[float] = 15.0

# Storing user-supplied credentials writes the credential store and, for some
# services, validates the credentials over the network first. Unlike the browser
# flows it never waits on a human, so it must not run unbounded.
_AUTH_SET_TIMEOUT_SECONDS: Final[float] = 60.0

# ``auth import-chrome`` copies the Chrome profile's cookie and localStorage
# files and reads them back through a headless Chrome: tens of seconds as a
# rule, longer on a large profile or a slow disk, never interactive.
_IMPORT_CHROME_TIMEOUT_SECONDS: Final[float] = 300.0

# ``latchkey --version`` is normally a print-and-exit, but the upstream CLI
# runs its credential-store data-format migrations before printing anything --
# e.g. latchkey 3.0's migration to the multiple-accounts format makes
# per-service network calls on the first invocation after an upgrade. 15s
# covers Node-runtime startup on cold filesystems plus a typical inline
# migration.
_VERSION_CHECK_TIMEOUT_SECONDS: Final[float] = 15.0

# Filename of the stamp the *upstream* latchkey CLI keeps at the root of the
# latchkey directory to record its credential-store data format version.
UPSTREAM_DATA_FORMAT_VERSION_FILENAME: Final[str] = "data-format-version"

# Filename of the upstream CLI's encrypted credential store, directly under
# the latchkey directory.
CREDENTIALS_STORE_FILENAME: Final[str] = "credentials.json.enc"

# Filename of the upstream CLI's encrypted browser session state, directly
# under the latchkey directory. Encrypted with the *same* per-directory key as
# the credential store, so it can only be shared between two latchkey
# directories that also share their encryption key (see
# :mod:`imbue.mngr_latchkey.remote._mirror`).
BROWSER_STATE_FILENAME: Final[str] = "browser_state.json.enc"

# Filename of the stamp the upstream CLI keeps directly under the latchkey
# directory to rate-limit its usage ping: an ISO timestamp, rewritten (and the
# ping fired) whenever the CLI starts and finds it missing or older than a day.
# Shared between the desktop and every machine store, which is a latchkey
# directory of its own (see :mod:`imbue.mngr_latchkey.remote._mirror`).
DAILY_COUNT_STAMP_FILENAME: Final[str] = "last-daily-count"

# Upstream's own wording, matched rather than an exit code (every failure exits
# 1): how it refuses a store read under a key other than the one it was written
# with, and how ``auth re-encrypt`` refuses a store that holds no credentials.
_WRONG_ENCRYPTION_KEY_MESSAGE: Final[str] = "The encryption key may have changed."
_NOTHING_TO_REENCRYPT_MESSAGE: Final[str] = "No stored credentials found to re-encrypt."

# Filename the upstream CLI reads a latchkey directory's permissions policy
# from when no override JWT names another path. This plugin keeps the
# canonical per-host file under its own name (``latchkey_permissions.json``)
# and links this one at it.
PERMISSIONS_CONFIG_FILENAME: Final[str] = "permissions.json"

# Minimum version of the upstream ``latchkey`` CLI this package will operate
# against. :meth:`Latchkey._check_minimum_version` enforces it against the
# binary this process runs locally -- the copy bundled with the minds app, or
# a CLI-only user's own install -- so the floor must never exceed the version
# in ``apps/minds/package.json``, or the app rejects the very binary it ships.
# It moves in lockstep with the versions we install
# (:data:`imbue.mngr_latchkey.remote.provisioning.LATCHKEY_VERSION` and the
# in-workspace pin in default-workspace-template). The newest release with a
# hard dependency here is 3.31.0, the first whose ``auth browser`` takes a
# preparation for one sign-in (:data:`LATCHKEY_WITH_PREPARATION_FLAG`), a
# state payload in it, and the empty one; an older CLI refuses the option, and
# with it the sign-in. Nothing this package runs as a command needs
# 3.33.2: the floor is there because the doorway (``libs/doorway``) loads that
# release as a library, and one computer is not left running two releases of
# latchkey.
LATCHKEY_MIN_VERSION: Final[str] = "3.33.2"

# Fixed port at which every containerized/VM/VPS agent reaches the Latchkey
# gateway. A desktop-gateway agent sees it on its own 127.0.0.1 (a per-agent
# SSH reverse tunnel bridges this to the dynamic shared-gateway port on the
# desktop host); a VPS-gateway agent sees it on its outer host, at
# :data:`imbue.mngr.primitives.OUTER_HOST_HOSTNAME_IN_CONTAINER` (the VPS
# provider creates every container with the ``--add-host`` mapping that resolves
# it to the docker bridge address the VPS-resident gateway binds). Either way
# the ``LATCHKEY_GATEWAY`` env var injected at ``mngr create`` time is a
# constant URL. Matches the documented default of the upstream
# ``latchkey gateway`` CLI (``1989``).
AGENT_SIDE_LATCHKEY_PORT: Final[int] = 1989

# Fixed port at which a desktop-gateway agent's container reaches the signed
# listener of the gateway's doorway, on its own 127.0.0.1: a second per-agent
# SSH reverse tunnel bridges it to the port the doorway's signed listener binds
# on the desktop host. It is the port a machine's doorway binds its own signed
# listener on, so a workspace names one port wherever its doorway runs.
AGENT_SIDE_SIGNED_LISTENER_PORT: Final[int] = 1990

# Sentinel path passed to ``latchkey gateway create-jwt --no-validate`` when
# deriving the gateway's password. The path itself never exists and is
# never consulted by the gateway; only the encryption-key-derived signing
# key matters here. Hashing the resulting JWT yields a stable
# password-shaped string that is ultimately a function of the user's
# Latchkey encryption key, so it survives desktop-client restarts without
# us having to persist it in plaintext.
_GATEWAY_PASSWORD_SENTINEL_PATH: Final[str] = "/__minds_gateway_password__/sentinel"

# Env-var name read by the bundled permissions extension to clamp the
# set of files it will read or write. We pin it to the plugin data dir
# so the extension can edit per-host ``latchkey_permissions.json`` files
# under ``<plugin_data_dir>/hosts/<host_id>/`` and the admin permissions
# file at the data-dir root, but cannot reach anything else on disk.
_ENV_EXTENSION_PERMISSIONS_ROOT: Final[str] = "LATCHKEY_EXTENSION_PERMISSIONS_ROOT"

# The password every caller of the gateway presents, as the gateway reads it.
_ENV_GATEWAY_LISTEN_PASSWORD: Final[str] = "LATCHKEY_GATEWAY_LISTEN_PASSWORD"

# Subdirectory of ``LATCHKEY_DIRECTORY`` from which the upstream
# ``latchkey gateway`` (>= 2.9.0) loads ``.mjs`` extension files.
_GATEWAY_EXTENSIONS_SUBDIR: Final[str] = "extensions"

# The catalog the gateway extensions validate against. Named because it is the
# one bundled file that is not shipped verbatim: the pinned latchkey plugins'
# services and the custom services are overlaid onto it at materialization time
# (see ``overlaid_services_catalog_content``).
SERVICES_CATALOG_FILENAME: Final[str] = "services.json"

# Upstream latchkey's own JSON config file, directly under ``LATCHKEY_DIRECTORY``.
# Latchkey (>= 3.1.0) reads its ``settings`` block -- including
# ``hideBuiltinServices`` -- from here, and its ``registeredServices`` block,
# which is how any gateway learns about a custom (non-builtin) service.
# :func:`merge_minds_latchkey_config` writes this package's half of both;
# :func:`read_registered_services` reads the latter back. Every latchkey
# directory has one of its own: the desktop's, and each machine store's, whose
# copy carries the custom services registered on *that* machine (see
# :func:`build_config_with_custom_services`).
CONFIG_FILENAME: Final[str] = "config.json"

# The desktop and VPS gateways intentionally load disjoint extension sets. The
# desktop owns all stateful Imbue Studio endpoints; the VPS loads only the
# forwarder that sends those endpoint families back to the desktop gateway (and
# answers an agent's read of its own permissions from the policy the VPS enforces).
DESKTOP_GATEWAY_EXTENSION_FILENAMES: Final[tuple[str, ...]] = (
    "device_list.mjs",
    "minds_api_proxy.mjs",
    "permission_requests.mjs",
    "permissions.mjs",
    SERVICES_CATALOG_FILENAME,
    "workspace_permissions.json",
)
REMOTE_GATEWAY_EXTENSION_FILENAME: Final[str] = "desktop_gateway_proxy.mjs"

# Built-in latchkey services hidden from agents via
# ``settings.hideBuiltinServices``. ``notion`` is hidden because agents get
# confused when latchkey's built-in ``notion`` service appears alongside the
# separate ``notion-mcp`` integration. ``google-chat`` is hidden until it is
# offered.
HIDDEN_BUILTIN_SERVICES: Final[tuple[str, ...]] = ("notion", "google-chat")


class LatchkeyError(Exception):
    """Base exception for all latchkey wrapper failures."""


class LatchkeyAuthListError(LatchkeyError):
    """Raised when the stored accounts cannot be listed, which is not the same as there being none."""


class LatchkeyBinaryNotFoundError(LatchkeyError, FileNotFoundError):
    """Raised when the ``latchkey`` binary is not available on PATH."""


class LatchkeyNotInitializedError(LatchkeyError, RuntimeError):
    """Raised when ``Latchkey`` is used before ``initialize()`` has been called."""


class LatchkeyJwtMintError(LatchkeyError, RuntimeError):
    """Raised when ``latchkey gateway create-jwt`` fails to produce a JWT."""


class LatchkeyVersionError(LatchkeyError, RuntimeError):
    """Raised when the installed ``latchkey`` CLI is older than :data:`LATCHKEY_MIN_VERSION`."""


class CredentialStatus(UpperCaseStrEnum):
    """Latchkey-reported credential state for a service.

    Mirrors detent's ``ApiCredentialStatus`` enum (``missing``, ``valid``,
    ``invalid``, ``unknown``) but normalized to the project's enum convention.
    """

    MISSING = auto()
    VALID = auto()
    INVALID = auto()
    UNKNOWN = auto()


_CREDENTIAL_STATUS_BY_LATCHKEY_VALUE: Final[dict[str, CredentialStatus]] = {
    "missing": CredentialStatus.MISSING,
    "valid": CredentialStatus.VALID,
    "invalid": CredentialStatus.INVALID,
    "unknown": CredentialStatus.UNKNOWN,
}

# Latchkey's ``authOptions`` field lists the auth flows a service supports.
# The one we currently react to is ``browser`` (interactive sign-in). Every
# value is preserved verbatim so callers can do their own forward-compat
# checks without losing information.
LATCHKEY_AUTH_OPTION_BROWSER: Final[str] = "browser"

# Values latchkey reports as an account's ``credentialType`` (upstream's stored
# ``objectType``) for the two credential kinds whose access token expires and is
# renewed: ``oauth`` covers the services whose sign-in is an OAuth
# authorization, while Zoom's server-to-server credential carries no refresh
# token and mints a fresh access token from the app's client id and secret
# instead. Renewal is the business of the machine that holds the credential,
# so these name the kinds rather than gate anything here.
LATCHKEY_CREDENTIAL_TYPE_OAUTH: Final[str] = "oauth"
LATCHKEY_CREDENTIAL_TYPE_ZOOM_SERVER_TO_SERVER: Final[str] = "zoomServerToServer"

# Env var the upstream ``latchkey`` CLI (>= 3.0.0) reads to run browser auth
# flows without persisting or reusing any saved browser session state. We set
# it for the "Add account" flow of a service whose sign-in takes whichever
# account the browser is logged in to, so the user lands on a fresh sign-in
# screen and can log in to a brand-new account instead of being silently
# re-authenticated as the account whose session the browser happens to hold.
# Only the browser latchkey controls can start from a clean state, so latchkey
# refuses it together with ``--system`` (:data:`LATCHKEY_SYSTEM_BROWSER_FLAG`).
LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR: Final[str] = "LATCHKEY_EPHEMERAL_BROWSER"

# ``latchkey auth browser`` option (latchkey >= 3.23.0) that opens the sign-in
# in the user's own default browser instead of the one latchkey controls, so
# the user lands in the browser where they are already signed in. Latchkey only
# accepts it for a service whose ``services info`` reports the
# ``systemBrowserLogin`` capability (:attr:`LatchkeyServiceInfo.is_system_browser_login_supported`),
# and for ``github`` when the sign-in has a GitHub app to authorize, which
# that capability never shows.
LATCHKEY_SYSTEM_BROWSER_FLAG: Final[str] = "--system"

# ``latchkey auth browser`` option (latchkey >= 3.31.0) that takes, as JSON in
# the format ``latchkey auth prepare`` accepts, the preparation one sign-in
# runs with. It stands in for the preparation the directory's store holds,
# which is left as it is, and for everything the sign-in would take from the
# credential of an account it names. Nothing of it is stored as the service's
# preparation.
LATCHKEY_WITH_PREPARATION_FLAG: Final[str] = "--with-preparation"

# Key latchkey uses for a service's single unnamed "default" account in the
# ``credentials`` object of ``services info`` output (and everywhere else an
# account is addressed). Distinct from "no account at all": a service with the
# empty-string account has one stored credential set that was saved without an
# explicit account name.
DEFAULT_ACCOUNT: Final[str] = ""

# Google services that authenticate via the OAuth client Imbue Studio provides
# (the browser / consent-screen flow). ``google-directions`` is deliberately
# excluded: it authenticates with an API key (latchkey ``set`` auth), not
# OAuth, so it must never go through the Imbue Studio OAuth client. Keep this
# in sync with the ``google-*`` entries in the services catalog that advertise
# the ``browser`` auth option.
MINDS_GOOGLE_OAUTH_SERVICES: Final[frozenset[str]] = frozenset(
    {
        "google-gmail",
        "google-calendar",
        "google-drive",
        "google-docs",
        "google-sheets",
        "google-slides",
        "google-people",
        "google-analytics",
    }
)

# Services whose sign-in in the user's own browser asks which account to use,
# rather than taking the one logged in there: only Google's, for which latchkey
# (>= 3.26.0) requests the account chooser on every sign-in. Every other
# service's system-browser sign-in lands on whichever account the browser
# already holds.
ACCOUNT_CHOOSING_SYSTEM_BROWSER_SERVICES: Final[frozenset[str]] = MINDS_GOOGLE_OAUTH_SERVICES

# The Google OAuth client Imbue Studio provides, handed to every sign-in to a
# ``google-*`` service in its preparation (:func:`build_sign_in_preparation`)
# so the user signs in against the Imbue Studio consent screen instead of
# self-provisioning their own Google Cloud project. A single pair is reused
# for every google service. This is an installed/desktop-app OAuth client, so
# the "secret" is not truly confidential -- it ships inside the distributed
# client. Google lets such a client redirect to a loopback address alone.
MINDS_GOOGLE_OAUTH_CLIENT_ID: Final[str] = "991889009876-ms5ln5jnvqmsrgpmi2nipkv7atmoaks8.apps.googleusercontent.com"
MINDS_GOOGLE_OAUTH_CLIENT_SECRET: Final[str] = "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"

# The redirect page Imbue Studio hosts for an MCP server's OAuth sign-in
# (:func:`is_mcp_oauth_service`). Such a service registers its OAuth client
# dynamically at sign-in (no client of ours to hand over), and would send the
# user back through latchkey's loopback callback, a scary-looking localhost URL
# on the consent screen. The preparation such a sign-in runs with names the
# page (:func:`build_sign_in_preparation`); the page forwards the
# authorization result to the loopback port latchkey encodes in ``state``. It
# is updated from https://github.com/imbue-ai/oauth-callback. The GitHub app
# (:data:`STUDIO_GITHUB_APP_CLIENT_ID`) sends the user back through the same
# page, and so does every sign-in in the owner's own browser
# (:meth:`Latchkey.auth_browser_in_own_browser`), whose state payload tells
# the page which web client to forward to instead.
MINDS_OAUTH_REDIRECT_URI: Final[str] = "https://imbue-ai.github.io/oauth-callback/"

# Latchkey's name for its builtin GitHub service.
GITHUB_SERVICE_NAME: Final[str] = "github"

# The GitHub app a sign-in to ``github`` authorizes when it is asked to
# (:meth:`Latchkey.auth_browser_github_app`), so that sign-in is an OAuth
# authorization of that app instead of latchkey creating a personal access
# token in a browser it drives. Like the Google client above, the "secret"
# ships inside the distributed client, and GitHub asks for it even with PKCE.
STUDIO_GITHUB_APP_CLIENT_ID: Final[str] = "Iv23liTCdXq1tcVmVlSt"
STUDIO_GITHUB_APP_CLIENT_SECRET: Final[str] = "5667dea4ded54f1091976ff7cd2c68f75a1aac25"


class SignInMethod(UpperCaseStrEnum):
    """A way to sign in to a service through a browser, beside the service's own sign-in.

    A sign-in names one to :meth:`Latchkey.auth_browser_by_method`, and names
    none for the service's own sign-in (:meth:`Latchkey.auth_browser`).
    """

    # Authorize the app this package provides for the service, in place of a credential latchkey creates.
    APP = auto()


# The methods each service can be signed in to by, beside its own sign-in. A service that is not named has none.
SIGN_IN_METHODS_BY_SERVICE: Final[Mapping[str, frozenset[SignInMethod]]] = {
    GITHUB_SERVICE_NAME: frozenset({SignInMethod.APP}),
}

# How latchkey names its builtin services that are remote MCP servers, every
# one of which signs in through the same OAuth flow with dynamic client
# registration.
_BUILTIN_MCP_SERVICE_NAME_SUFFIX: Final[str] = "-mcp"

# Services whose sign-in in the system browser reads nothing from a
# preparation: latchkey refuses one for them, the empty one included. Ramp's
# sign-in uses a client and a loopback callback path of its own whatever it is
# given, so it has nothing a stored account could change either.
SERVICES_SIGNED_IN_WITHOUT_PREPARATION: Final[frozenset[str]] = frozenset({"ramp"})


class EncryptedCredentialStore(FrozenModel):
    """A latchkey credential store as it sits on disk, and the upstream format stamp that says how to read it."""

    content: bytes = Field(description="The ``credentials.json.enc`` bytes, still encrypted.")
    data_format_version: str = Field(
        description="The upstream ``data-format-version`` stamp the store was written in."
    )


class ServiceAccountCredential(FrozenModel):
    """One stored account's credential state for a service.

    latchkey (>= 3.0.0) stores credentials per account: ``services info`` now
    returns a ``credentials`` object keyed by account name, with the single
    unnamed "default" account keyed by the empty string (:data:`DEFAULT_ACCOUNT`).
    """

    account: str = Field(description='Account name (an e-mail, workspace handle, ...); ``""`` for the default.')
    credential_status: CredentialStatus = Field(description="Credential state latchkey reports for this account.")
    credential_type: str | None = Field(
        default=None,
        description=(
            "Credential kind latchkey reports for this account (e.g. "
            ":data:`LATCHKEY_CREDENTIAL_TYPE_OAUTH`); ``None`` when latchkey omits it. Left as a "
            "plain string rather than an enum so an unrecognized kind reads through unchanged."
        ),
    )


class LatchkeyServiceInfo(FrozenModel):
    """Parsed output of ``latchkey services info <service>``."""

    credential_status: CredentialStatus = Field(
        description=(
            "Aggregate credential state across every stored account (see "
            ":func:`_aggregate_credential_status`). ``MISSING`` when no account is stored at all."
        ),
    )
    accounts: tuple[ServiceAccountCredential, ...] = Field(
        default=(),
        description=(
            "Every stored account for the service, in latchkey's iteration order. Empty when the "
            "service has no stored credentials (``credentials == {}``)."
        ),
    )
    auth_options: frozenset[str] = Field(
        description=(
            "Authentication option keywords latchkey says the service supports "
            "(e.g. ``browser``, ``set``). Empty when latchkey did not report "
            "any options or its output could not be parsed."
        ),
    )
    set_credentials_example: str | None = Field(
        description=(
            "Example ``latchkey auth set`` invocation latchkey suggests for "
            "manual credential setup, or ``None`` if latchkey did not provide one."
        ),
    )
    is_system_browser_login_supported: bool = Field(
        description=(
            "Whether latchkey reports the ``systemBrowserLogin`` capability for the service, i.e. its "
            "``auth browser`` accepts :data:`LATCHKEY_SYSTEM_BROWSER_FLAG` and signs in through the user's "
            "own browser. ``False`` when latchkey (< 3.23.0) reports no capabilities at all."
        ),
    )

    @computed_field
    @cached_property
    def is_browser_auth_supported(self) -> bool:
        """True when ``latchkey auth browser`` is the way to establish credentials.

        Either latchkey explicitly advertises a browser flow, or it returned no
        ``auth_options`` at all and we don't actually know (legacy fallback:
        keep the old always-run-browser behaviour). A service without one --
        AWS, Coolify, ... -- can only be connected by supplying credentials.
        """
        return LATCHKEY_AUTH_OPTION_BROWSER in self.auth_options or not self.auth_options


def allocate_free_port(host: str) -> int:
    """Pick a free TCP port on ``host`` by binding to port 0 and reading it back.

    There is an inherent TOCTOU race: the chosen port could be claimed by
    another process between the time this function returns and the time
    the gateway it was chosen for binds it. In practice the window is tiny and
    the desktop client is the only interested party on 127.0.0.1.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def _is_port_listening(host: str, port: int, timeout: float) -> bool:
    """Return True if a TCP connection to ``host:port`` succeeds within ``timeout``."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
        except OSError:
            return False
    return True


def wait_for_port_listening(host: str, port: int, timeout: float) -> bool:
    """Poll until ``host:port`` accepts TCP connections, or ``timeout`` elapses.

    Whatever starts a gateway waits here before it hands the port out, so the
    first request after a start does not race the bind.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_port_listening(host, port, timeout=_GATEWAY_BIND_POLL_INTERVAL_SECONDS):
            return True
        # ``threading.Event().wait`` is the canonical interruptible
        # short sleep in this codebase (the project ratchets against
        # ``time.sleep`` as a polling primitive).
        threading.Event().wait(timeout=_GATEWAY_BIND_POLL_INTERVAL_SECONDS)
    # One last probe in case the port came up between the final sleep
    # and the deadline, so a slow CI host doesn't false-fail.
    return _is_port_listening(host, port, timeout=_GATEWAY_BIND_POLL_INTERVAL_SECONDS)


def _describe_port_bindability(host: str, port: int) -> str:
    """Report whether ``host:port`` could be bound right now: ``"free"``, or the errno name that refused it.

    Separates "the port is held by something else" (e.g. ``EADDRINUSE``) from
    "the port was free and the gateway still never listened". ``SO_REUSEADDR``
    is set as the gateway's own listener sets it, so a socket of the dead
    gateway lingering in ``TIME_WAIT`` does not read as a conflict the gateway
    itself would not hit. Any ``OSError`` is reported rather than raised, so
    the diagnosis never replaces the bind-timeout error it annotates.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError as e:
        if e.errno is None:
            return type(e).__name__
        return errno.errorcode.get(e.errno, str(e.errno))
    return "free"


def _parse_one_credential_status(raw_status: object, service_name: str) -> CredentialStatus:
    """Map a single account's ``credentialStatus`` string to the enum, UNKNOWN on any oddity."""
    if not isinstance(raw_status, str):
        logger.warning(
            "'latchkey services info {}' account entry did not include a credentialStatus string",
            service_name,
        )
        return CredentialStatus.UNKNOWN
    status = _CREDENTIAL_STATUS_BY_LATCHKEY_VALUE.get(raw_status)
    if status is None:
        logger.warning(
            "Unrecognized credentialStatus {!r} from 'latchkey services info {}'",
            raw_status,
            service_name,
        )
        return CredentialStatus.UNKNOWN
    return status


def _extract_json_object_value(json_object: object, key_name: str) -> object:
    """Pull one named value out of a decoded JSON object, or ``None``.

    Scans ``items()`` rather than indexing so the untyped JSON mapping (whose
    key/value types are unknown) is handled without an escape hatch.
    """
    if not isinstance(json_object, Mapping):
        return None
    for key, value in json_object.items():
        if key == key_name:
            return value
    return None


def _parse_credential_type(raw_type: object) -> str | None:
    """Map an account entry's ``credentialType`` to a string, or ``None`` when absent.

    Unrecognized kinds pass through verbatim: callers ask whether a credential
    is a specific kind, so a new latchkey credential type simply reads as "not
    that one" instead of needing this parser to know about it first.
    """
    return raw_type if isinstance(raw_type, str) else None


def _parse_account_map(raw_account_map: object, service_name: str) -> tuple[ServiceAccountCredential, ...]:
    """Parse an account-keyed credential object into :class:`ServiceAccountCredential`s.

    The object maps account name (the default account keyed by the empty string)
    to ``{credentialType, credentialStatus}``. It is the value of ``services
    info``'s ``credentials`` field and of each service entry in ``auth list``.
    ``None`` (absent) yields an empty tuple; a malformed (non-object) value is
    logged and also treated as "no accounts".
    """
    if raw_account_map is None:
        return ()
    if not isinstance(raw_account_map, Mapping):
        logger.warning(
            "'latchkey' account map for {} was not an object: {!r}",
            service_name,
            raw_account_map,
        )
        return ()
    accounts: list[ServiceAccountCredential] = []
    for account, entry in raw_account_map.items():
        raw_status = _extract_json_object_value(entry, "credentialStatus")
        raw_type = _extract_json_object_value(entry, "credentialType")
        accounts.append(
            ServiceAccountCredential(
                account=str(account),
                credential_status=_parse_one_credential_status(raw_status, service_name),
                credential_type=_parse_credential_type(raw_type),
            )
        )
    return tuple(accounts)


def _parse_accounts(payload: Mapping[str, object], service_name: str) -> tuple[ServiceAccountCredential, ...]:
    """Pull the per-account ``credentials`` object out of ``services info`` ``payload``.

    latchkey 3.0.0 replaced the single top-level ``credentialStatus`` field with
    a ``credentials`` object keyed by account name (the default account keyed by
    the empty string). A service with no stored credentials reports ``{}``. Any
    missing/malformed ``credentials`` value yields an empty tuple so callers see
    "no accounts" (which :func:`_aggregate_credential_status` maps to MISSING).
    """
    return _parse_account_map(payload.get("credentials"), service_name)


def _aggregate_credential_status(accounts: Sequence[ServiceAccountCredential]) -> CredentialStatus:
    """Reduce the per-account statuses to a single service-level status.

    The grant flow only asks one yes/no question of this value -- "must I set up
    credentials before granting?" (:func:`predefined._needs_credential_setup`
    treats MISSING / INVALID as "yes"). So the aggregate is optimistic about a
    usable credential existing:

    * no accounts at all -> ``MISSING`` (nothing stored; sign-in required);
    * any account ``VALID`` -> ``VALID``;
    * otherwise any ``UNKNOWN`` -> ``UNKNOWN`` (present but unverifiable, e.g. a
      ``rawCurl`` token -- do not force a re-sign-in);
    * otherwise ``INVALID`` (every stored account is known-broken).
    """
    if not accounts:
        return CredentialStatus.MISSING
    statuses = {account.credential_status for account in accounts}
    if CredentialStatus.VALID in statuses:
        return CredentialStatus.VALID
    if CredentialStatus.UNKNOWN in statuses:
        return CredentialStatus.UNKNOWN
    return CredentialStatus.INVALID


def _parse_auth_options(payload: Mapping[str, object], service_name: str) -> frozenset[str]:
    """Pull ``authOptions`` out of ``payload``; missing or malformed yields an empty set."""
    raw_options = payload.get("authOptions")
    if raw_options is None:
        return frozenset()
    if not isinstance(raw_options, list) or not all(isinstance(option, str) for option in raw_options):
        logger.warning(
            "'latchkey services info {}' authOptions was not a list of strings: {!r}",
            service_name,
            raw_options,
        )
        return frozenset()
    return frozenset(option for option in raw_options if isinstance(option, str))


def _parse_set_credentials_example(payload: Mapping[str, object], service_name: str) -> str | None:
    """Pull ``setCredentialsExample`` out of ``payload``; missing/non-string yields ``None``."""
    raw_example = payload.get("setCredentialsExample")
    if raw_example is None:
        return None
    if not isinstance(raw_example, str):
        logger.warning(
            "'latchkey services info {}' setCredentialsExample was not a string: {!r}",
            service_name,
            raw_example,
        )
        return None
    return raw_example


def _parse_is_system_browser_login_supported(payload: Mapping[str, object], service_name: str) -> bool:
    """Pull ``capabilities.systemBrowserLogin`` out of ``payload``; missing or malformed yields ``False``.

    ``False`` is the safe reading: without ``--system`` the sign-in runs in the
    browser latchkey controls, which every browser-capable service supports.
    """
    raw_capabilities = payload.get("capabilities")
    if raw_capabilities is None:
        return False
    if not isinstance(raw_capabilities, Mapping):
        logger.warning(
            "'latchkey services info {}' capabilities was not an object: {!r}",
            service_name,
            raw_capabilities,
        )
        return False
    raw_flag = _extract_json_object_value(raw_capabilities, "systemBrowserLogin")
    if raw_flag is None:
        return False
    if not isinstance(raw_flag, bool):
        logger.warning(
            "'latchkey services info {}' capabilities.systemBrowserLogin was not a boolean: {!r}",
            service_name,
            raw_flag,
        )
        return False
    return raw_flag


@pure
def is_account_chosen_in_system_browser_login(service_name: str) -> bool:
    """Whether a system-browser sign-in to the service asks which account to use, rather than taking the one logged in.

    That is what lets an account be added there (:meth:`Latchkey.add_account`).
    """
    return service_name in ACCOUNT_CHOOSING_SYSTEM_BROWSER_SERVICES


def _require_browser_modes_compatible(*, is_ephemeral: bool, is_system_browser: bool) -> None:
    """Refuse a sign-in asked to be both ephemeral and in the system browser, which latchkey cannot do."""
    if is_ephemeral and is_system_browser:
        raise LatchkeyError(
            "A browser sign-in cannot be both ephemeral and run in the system browser: "
            "only the browser latchkey controls can start from a clean session"
        )


def _build_local_latchkey_env(
    latchkey_directory: Path | None,
    *,
    encryption_key: SecretStr | None = None,
) -> dict[str, str]:
    """Build an env override for *local* ``latchkey`` invocations.

    ``LATCHKEY_GATEWAY`` is explicitly cleared so commands that refuse to
    run in gateway mode (e.g. ``gateway create-jwt``) work even if the
    user has the env var set in their shell. ``LATCHKEY_DIRECTORY`` is
    pinned to the same shared directory the rest of minds uses so the
    derived encryption key matches the one the gateway itself will use.
    """
    env = dict(os.environ)
    env.pop("LATCHKEY_GATEWAY", None)
    if latchkey_directory is not None:
        env["LATCHKEY_DIRECTORY"] = str(latchkey_directory)
    inject_encryption_key_into_env(env, encryption_key)
    inject_app_name_prefix_into_env(env)
    return env


def _build_env_with_latchkey_directory(
    latchkey_directory: Path | None,
    *,
    encryption_key: SecretStr | None = None,
) -> dict[str, str]:
    """Build an env override that pins ``LATCHKEY_DIRECTORY`` for a child process."""
    env = dict(os.environ)
    if latchkey_directory is not None:
        env["LATCHKEY_DIRECTORY"] = str(latchkey_directory)
    inject_encryption_key_into_env(env, encryption_key)
    inject_app_name_prefix_into_env(env)
    return env


def _build_foreign_store_env(store_directory: Path, encryption_key: SecretStr) -> dict[str, str]:
    """Build the env for a local ``latchkey`` run against another machine's store, under that store's key.

    The key is set outright rather than through
    :func:`inject_encryption_key_into_env`: an operator's global override names
    this computer's key, never another machine's. Usage counting is off because
    the scratch directory has no daily-count stamp, so every run would ping.
    """
    env = _build_local_latchkey_env(store_directory)
    env[LATCHKEY_ENCRYPTION_KEY_ENV_VAR] = encryption_key.get_secret_value()
    env["LATCHKEY_DISABLE_COUNTING"] = "1"
    return env


@contextmanager
def _foreign_store_directory(store: EncryptedCredentialStore, latchkey_directory: Path) -> Generator[Path, None, None]:
    """Lay ``store`` out as a private scratch latchkey directory, removed on exit.

    ``latchkey_directory``'s plugins, when it has any, are linked in as the
    scratch directory's, so latchkey can read the credentials whose type one of
    them defines.
    """
    with tempfile.TemporaryDirectory(prefix="mngr-latchkey-foreign-") as scratch:
        store_directory = Path(scratch)
        for filename, content in (
            (UPSTREAM_DATA_FORMAT_VERSION_FILENAME, store.data_format_version.encode("utf-8")),
            (CREDENTIALS_STORE_FILENAME, store.content),
        ):
            path = store_directory / filename
            path.write_bytes(content)
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        desktop_plugins = plugins_dir(latchkey_directory)
        if desktop_plugins.is_dir():
            # Resolved, since a link's relative target is read against the scratch directory.
            plugins_dir(store_directory).symlink_to(desktop_plugins.resolve(), target_is_directory=True)
        yield store_directory


def _read_reencrypted_store(destination: Path) -> EncryptedCredentialStore:
    """Read back the store ``auth re-encrypt`` wrote into ``destination``, with the stamp it wrote beside it.

    Raises:
        LatchkeyError: when either file is missing or unreadable.
    """
    try:
        return EncryptedCredentialStore(
            content=(destination / CREDENTIALS_STORE_FILENAME).read_bytes(),
            data_format_version=(destination / UPSTREAM_DATA_FORMAT_VERSION_FILENAME).read_text(),
        )
    except OSError as e:
        raise LatchkeyError(
            f"Failed to read the store 'latchkey auth re-encrypt' wrote into {destination}: {e}"
        ) from e


def _build_gateway_env(
    listen_host: str,
    listen_port: int,
    latchkey_directory: Path,
    permissions_config_path: Path,
    listen_password: str,
    extension_permissions_root: Path,
    # The desktop this gateway runs on, as its ``device_list.mjs`` extension
    # reports it on ``/devices``; ``None`` leaves that route unconfigured.
    local_device: DesktopDeviceIdentity | None,
    encryption_key: SecretStr | None = None,
) -> dict[str, str]:
    """Build the env dict for the ``latchkey gateway`` subprocess.

    The gateway reads its listen host/port + permissions config path + listen
    password from these env vars (the upstream ``latchkey`` CLI exposes them
    as the documented gateway-config surface). ``extension_permissions_root``
    is consumed by the bundled ``permissions.mjs`` extension to clamp the set
    of files it will read or write.
    """
    latchkey_directory.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["LATCHKEY_GATEWAY_LISTEN_HOST"] = listen_host
    env["LATCHKEY_GATEWAY_LISTEN_PORT"] = str(listen_port)
    env["LATCHKEY_DIRECTORY"] = str(latchkey_directory)
    env["LATCHKEY_PERMISSIONS_CONFIG"] = str(permissions_config_path)
    env[_ENV_GATEWAY_LISTEN_PASSWORD] = listen_password
    env[_ENV_EXTENSION_PERMISSIONS_ROOT] = str(extension_permissions_root)
    # A remote machine's gateway sends the requests it routes through this
    # computer with its own credentials already injected, and asks this gateway
    # to add none. Latchkey refuses that unless uninjected forwarding is on.
    # The permission check still runs, and denies whatever no rule allows.
    env["LATCHKEY_PASSTHROUGH_UNKNOWN"] = "1"
    if local_device is not None:
        env.update(build_local_device_env(local_device))
    inject_encryption_key_into_env(env, encryption_key)
    inject_app_name_prefix_into_env(env)
    return env


@pure
def secrets_in_gateway_environment(env: Mapping[str, str]) -> tuple[str, ...]:
    """The secrets a gateway is started with, which are kept out of whatever is reported of its output."""
    return tuple(
        env[name] for name in (_ENV_GATEWAY_LISTEN_PASSWORD, LATCHKEY_ENCRYPTION_KEY_ENV_VAR) if env.get(name)
    )


def bundled_gateway_extension_content(filename: str) -> str:
    """Read one explicitly selected bundled gateway extension file."""
    resource = resources.files("imbue.mngr_latchkey.extensions").joinpath(filename)
    return resource.read_text(encoding="utf-8")


@pure
def gateway_extensions_directory(latchkey_directory: Path) -> Path:
    """Where the gateway extensions, and the data files they read, are written under a latchkey directory."""
    return latchkey_directory / _GATEWAY_EXTENSIONS_SUBDIR


def materialize_bundled_extensions(latchkey_directory: Path) -> Path:
    """Copy this package's bundled gateway extensions into ``LATCHKEY_DIRECTORY/extensions/``.

    The upstream ``latchkey gateway`` (>= 2.9.0) auto-loads every
    ``.mjs`` file in this directory at startup. We also ship sibling
    ``.json`` data files (e.g. ``services.json``) that the ``.mjs``
    extensions read at request time; those are copied next to the
    ``.mjs`` files so the extensions can locate them via
    ``import.meta.url``. We rewrite the bundled files unconditionally
    on every spawn so a package upgrade always wins over a stale
    on-disk copy, and again whenever a custom service is registered or
    deregistered anywhere this computer manages, so the catalog the
    extensions validate against names what the desktop serves. The
    directory is created with ``mode=0o700`` because it shares the same
    trust boundary as the rest of ``LATCHKEY_DIRECTORY``.
    """
    extensions_dir = gateway_extensions_directory(latchkey_directory)
    extensions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Never let the desktop load the VPS-only forwarder: it would proxy these
    # routes back to itself. Remove a stale copy left by a partial/older install.
    (extensions_dir / REMOTE_GATEWAY_EXTENSION_FILENAME).unlink(missing_ok=True)
    for filename in DESKTOP_GATEWAY_EXTENSION_FILENAMES:
        destination = extensions_dir / filename
        if filename == SERVICES_CATALOG_FILENAME:
            content = overlaid_services_catalog_content(latchkey_directory)
        else:
            content = bundled_gateway_extension_content(filename)
        destination.write_text(content, encoding="utf-8")
    return extensions_dir


def registered_services_from_config_text(config_json: str, source_description: str) -> dict[str, JsonValue]:
    """Return the ``registeredServices`` block of a latchkey ``config.json``'s text.

    Returns an empty mapping when the text is not JSON, not an object, or has
    no such block, logging why against ``source_description`` (which file, or
    which machine, the text came from). The degradation is deliberate: see
    :func:`read_registered_services`.
    """
    try:
        parsed = json.loads(config_json)
    except json.JSONDecodeError as e:
        logger.warning("Latchkey config of {} is not valid JSON, so no custom services: {}", source_description, e)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Latchkey config of {} is not a JSON object, so no custom services", source_description)
        return {}
    registered = parsed.get("registeredServices")
    if not isinstance(registered, dict):
        return {}
    return registered


def read_registered_services(latchkey_directory: Path) -> dict[str, JsonValue]:
    """Return the ``registeredServices`` block of the ``config.json`` in ``latchkey_directory``.

    The directory is the desktop's own, or a machine store's, whose config
    carries the custom services registered on that machine. Returns an empty
    mapping when the file is absent, unreadable, not JSON, or structurally
    surprising. This is read on the path that renders the permission dialog
    and the Connectors page, and the desktop's file is shared with upstream
    latchkey (which rewrites it when it discovers a browser), so a transient
    or hand-inflicted problem here must degrade to "no custom services" rather
    than taking those surfaces down. A custom service that silently fails to
    appear is recoverable by the agent asking again; a permissions page that
    will not load is not.
    """
    config_path = latchkey_directory / CONFIG_FILENAME
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as e:
        logger.debug("No latchkey config to read custom services from at {}: {}", config_path, e)
        return {}
    return registered_services_from_config_text(raw, str(config_path))


def is_mcp_oauth_service(service_name: str, registered_services: Mapping[str, JsonValue]) -> bool:
    """Whether ``service_name`` signs in through an MCP server's OAuth flow, registering its client at sign-in.

    ``registered_services`` is the ``registeredServices`` block of the latchkey
    directory the sign-in runs against. A service registered there (a custom
    one included) is decided by the login flow its entry names; any other
    service is a builtin, decided by how latchkey names its remote MCP servers.
    """
    registration = registered_services.get(service_name)
    if isinstance(registration, dict):
        return is_mcp_login_registration(registration)
    return service_name.endswith(_BUILTIN_MCP_SERVICE_NAME_SUFFIX)


def build_sign_in_preparation(
    service_name: str, *, is_mcp_oauth: bool, own_browser_state_payload: str | None
) -> dict[str, str]:
    """The preparation one browser sign-in to ``service_name`` runs with (:data:`LATCHKEY_WITH_PREPARATION_FLAG`).

    A sign-in handed a preparation takes nothing from the directory's store:
    neither the service's stored preparation nor the credential of an account
    it names. That is the point. An account stored by a sign-in in the owner's
    own browser carries the relay page and a state payload that sends the
    callback to a web client, and a later sign-in that reused them would
    return to the wrong place.

    ``is_mcp_oauth`` is :func:`is_mcp_oauth_service` for the directory the
    sign-in runs against. ``own_browser_state_payload`` is the payload of a
    sign-in in the owner's own browser
    (:meth:`Latchkey.auth_browser_in_own_browser`), and None for every other
    sign-in.

    The result is empty for a sign-in that needs none of its members: latchkey
    then runs it as a first sign-in to a service that needs no preparation,
    registering a client with the provider where the service has one to
    register.

    Raises:
        LatchkeyError: for a sign-in in the owner's own browser to a Google
            service, which needs an OAuth client Google lets redirect to the
            relay page. Such a client's secret cannot be a constant here, and
            this package is handed none yet.
    """
    preparation: dict[str, str] = {}
    if service_name in MINDS_GOOGLE_OAUTH_SERVICES:
        if own_browser_state_payload is not None:
            # CLEANUP: hand such a sign-in a Google web client in place of this refusal once it can be given one
            # whose secret is kept out of this repository (P-D7 of specs/web-own-browser-sign-in/spec.md), and
            # take the Google services off the front end's exclusion list
            # (apps/minds/frontend/src/machine/signInBrowser.ts) and out of the set
            # apps/minds/imbue/minds/test_own_browser_sign_in_alignment.py holds that list to.
            raise LatchkeyError(
                f"The service '{service_name}' cannot be signed in to in the owner's own browser: "
                "its OAuth client redirects to a loopback address alone"
            )
        preparation["clientId"] = MINDS_GOOGLE_OAUTH_CLIENT_ID
        preparation["clientSecret"] = MINDS_GOOGLE_OAUTH_CLIENT_SECRET
    if is_mcp_oauth or own_browser_state_payload is not None:
        preparation["redirectUri"] = MINDS_OAUTH_REDIRECT_URI
    if own_browser_state_payload is not None:
        preparation["statePayload"] = own_browser_state_payload
    return preparation


def custom_service_registration_entries(latchkey_directory: Path) -> dict[str, JsonValue]:
    """Return the custom services registered in ``latchkey_directory`` as a ``registeredServices`` block.

    Only the entries :mod:`imbue.mngr_latchkey.custom_services` recognizes --
    ``custom_``-prefixed, with a readable ``baseApiUrl`` -- so an unusable entry
    is never propagated onward. For the desktop's directory these are the
    services registered on this computer's own machine; for a machine store,
    the ones registered on that machine.
    """
    return readable_custom_service_entries(read_registered_services(latchkey_directory))


def custom_service_registration_entries_of_every_machine(latchkey_directory: Path) -> dict[str, JsonValue]:
    """Return every custom service this computer knows a gateway for, as one ``registeredServices`` block.

    The desktop's own registrations, plus those of every machine store under
    its plugin data directory (the remote machines this computer manages).
    Two machines registering the same origin derive the same name and the
    same scope, so the union is well-defined; where their entries differ (a
    header one machine's token is sent as) the desktop's own wins, and among
    the machine stores the one later in directory order, which no reader of
    the union depends on: the union serves the surfaces that name a service
    as a whole -- the desktop gateway's catalog, which validates the requests
    remote machines forward to it, and the dialogs' display names -- never
    anything that stores a credential.
    """
    entries: dict[str, JsonValue] = {}
    machine_stores = hosts_dir(_plugin_data_dir(latchkey_directory))
    if machine_stores.is_dir():
        for store_dir in sorted(machine_stores.iterdir()):
            if (store_dir / CONFIG_FILENAME).is_file():
                entries.update(custom_service_registration_entries(store_dir))
    entries.update(custom_service_registration_entries(latchkey_directory))
    return entries


def overlaid_services_catalog_content(latchkey_directory: Path) -> str:
    """Return ``services.json`` with the pinned plugins' services and every custom service this computer knows overlaid.

    The desktop gateway's extensions validate a permission request against
    this file -- including the requests a remote machine's gateway forwards
    here, which may name a service registered only on that machine -- so the
    overlay is the union of every machine's registrations
    (:func:`custom_service_registration_entries_of_every_machine`). The
    desktop renders its dialogs from the same union via
    :class:`~imbue.mngr_latchkey.services_catalog.ServicesCatalog`, so the two
    agree about which services exist by construction: this is the one place
    the overlay is applied for the gateway, and the catalog applies the same
    projection for Python. Neither gateway extension knows custom services or
    plugins exist -- they keep reading one file in one shape.

    A materialized file therefore always differs from the package resource of
    the same name: it also names the plugins' services, and whatever custom
    services the install has. That is the point, but it is worth knowing when
    comparing the two by hand.
    """
    shipped = json.loads(bundled_gateway_extension_content(SERVICES_CATALOG_FILENAME))
    shipped.update(service_plugin_catalog_payload(frozenset(shipped), KNOWN_SERVICE_PLUGINS))
    overlay = custom_service_catalog_payload(
        custom_service_registration_entries_of_every_machine(latchkey_directory), frozenset(shipped)
    )
    shipped.update(overlay)
    return json.dumps(shipped, indent=2) + "\n"


def build_config_with_custom_services(
    base_config_json: str | None, custom_service_entries: Mapping[str, JsonValue]
) -> str:
    """Return ``base_config_json`` with its custom services replaced by ``custom_service_entries``, and this package's half merged in.

    Everything else in the base config -- latchkey's own settings, the browser
    it discovered, a service the user registered by hand -- is kept, and the
    hidden built-in services and bundled registrations are brought up to date
    (:func:`merge_minds_latchkey_config`). Two files are built this way:

    * a machine store's ``config.json``, from the desktop's: the desktop's
      settings with the custom services registered on the mirrored machine in
      place of the ones on this computer's own (a machine store is a usable
      ``LATCHKEY_DIRECTORY``, so its config has to carry what the upstream CLI
      reads there, and the machine's registrations are what make its custom
      services readable and signable-in through the store);
    * the snapshot a push installs on a machine, from the config the machine
      was just read to hold: the machine's own file with its custom-service set
      edited to what the push means it to be.

    Raises :class:`LatchkeyError` if the base config is not a JSON object.
    """
    config = _parse_config_object(base_config_json)
    registered_value = config.get("registeredServices")
    config["registeredServices"] = without_custom_service_entries(
        registered_value if isinstance(registered_value, dict) else {}
    )
    return merge_minds_latchkey_config(json.dumps(config), custom_service_entries)


def write_custom_service_registration(
    latchkey_directory: Path, service_name: str, registration: Mapping[str, JsonValue]
) -> None:
    """Register a custom service in the ``config.json`` of ``latchkey_directory``.

    Read-merge-write, so latchkey's own settings and every other registration
    survive, and idempotent, so a retry after a failed sign-in re-registers
    harmlessly. The directory is the desktop's own (registering the service on
    this computer's machine) or a machine store's (registering it on the
    machine the store mirrors, ahead of the push that carries it there).

    Raises :class:`LatchkeyError` if the config cannot be read or written.
    """
    config_path = latchkey_directory / CONFIG_FILENAME
    try:
        existing = config_path.read_text(encoding="utf-8") if config_path.is_file() else None
        content = merge_minds_latchkey_config(existing, {service_name: dict(registration)})
        atomic_write(config_path, content)
    except (OSError, LatchkeyError) as e:
        raise LatchkeyError(f"Failed to register {service_name} in {config_path}: {e}") from e
    logger.info("Registered custom latchkey service {} in {}", service_name, latchkey_directory)


def remove_custom_service_registration(latchkey_directory: Path, service_name: str) -> None:
    """Deregister a custom service from the ``config.json`` of ``latchkey_directory``.

    The inverse of :func:`write_custom_service_registration`: the one entry is
    dropped and everything else in the file is kept as it is. A service the
    file does not name is already deregistered, so that is not an error.

    Raises :class:`LatchkeyError` if the config cannot be read or written.
    """
    config_path = latchkey_directory / CONFIG_FILENAME
    if not config_path.is_file():
        return
    try:
        config = _parse_config_object(config_path.read_text(encoding="utf-8"))
        registered_value = config.get("registeredServices")
        if not isinstance(registered_value, dict) or service_name not in registered_value:
            return
        config["registeredServices"] = {
            name: value for name, value in registered_value.items() if name != service_name
        }
        atomic_write(config_path, json.dumps(config, indent=2))
    except (OSError, LatchkeyError) as e:
        raise LatchkeyError(f"Failed to deregister {service_name} from {config_path}: {e}") from e
    logger.info("Deregistered custom latchkey service {} from {}", service_name, latchkey_directory)


def _parse_config_object(config_json: str | None) -> dict[str, JsonValue]:
    """The parsed object of a latchkey ``config.json``'s text; an empty one for no text.

    Raises :class:`LatchkeyError` when the text is not a JSON object, rather
    than silently discarding whatever it was.
    """
    if not config_json:
        return {}
    try:
        loaded = json.loads(config_json)
    except json.JSONDecodeError as e:
        raise LatchkeyError(f"config is not valid JSON: {e}") from e
    if not isinstance(loaded, dict):
        raise LatchkeyError(f"config must be a JSON object, got {type(loaded).__name__}")
    return loaded


# Maximum length of a condensed latchkey failure detail. Long enough for a real
# error sentence (Playwright messages name both URLs), short enough that a
# surface showing it verbatim stays readable.
_FAILURE_SUMMARY_MAX_CHARS: Final[int] = 300

# Line shapes that are Node.js crash scaffolding rather than the error itself.
# A latchkey CLI crash prints the uncaught-exception preamble, the message, a
# Playwright "Call log:", then the stack -- only the message line is meaningful
# to a user.
_FAILURE_NOISE_PREFIXES: Final[tuple[str, ...]] = (
    "node:",
    "at ",
    "- ",
    "{",
    "}",
    "^",
    "call log:",
    "node.js v",
    "throw ",
    "triggeruncaughtexception",
)


def summarize_latchkey_failure(raw_output: str, fallback: str) -> str:
    """Condense a failed latchkey CLI's output to the single meaningful line.

    The raw output of a crashed ``latchkey`` invocation is a Node.js uncaught
    -exception dump -- internal frames, a ``Call log:``, the stack -- with the
    actual error message buried in the middle. Surfaces show the returned
    detail verbatim, so this keeps only the first line that reads as an error
    message: preferring an explicit ``Error: ...`` line, then the first line
    that is not recognizable crash scaffolding, then ``fallback``. The result
    is capped at a sentence-ish length; callers that need the full output log
    it before summarizing.
    """
    lines = [line.strip() for line in raw_output.splitlines() if line.strip()]
    meaningful = [line for line in lines if not line.lower().startswith(_FAILURE_NOISE_PREFIXES)]
    explicit_errors = [line for line in meaningful if line.lower().startswith("error")]
    summary = explicit_errors[0] if explicit_errors else meaningful[0] if meaningful else fallback
    if len(summary) > _FAILURE_SUMMARY_MAX_CHARS:
        summary = summary[: _FAILURE_SUMMARY_MAX_CHARS - 1] + "…"
    return summary


# How ``latchkey auth import-chrome`` words the two failures that mean there is
# nothing on this computer to import: its ``ChromeNotFoundError`` and
# ``ChromeProfileNotFoundError``.
_CHROME_PROFILE_MISSING_MARKERS: Final[tuple[str, ...]] = (
    "Google Chrome is not installed",
    "No default Google Chrome profile found",
)


def is_chrome_profile_missing_failure(detail: str) -> bool:
    """Whether a failed Chrome import's detail says this computer has no Chrome profile to import from."""
    return any(marker in detail for marker in _CHROME_PROFILE_MISSING_MARKERS)


class LatchkeyErrorCode(UpperCaseStrEnum):
    """The machine-readable failure codes latchkey (>= 3.19) prints for the failures a surface can act on.

    A coded failure reaches stderr as one JSON line,
    ``{"errorCode": ..., "errorMessage": ...}``, instead of the crash dump
    :func:`summarize_latchkey_failure` condenses. Values are the codes as
    latchkey spells them.
    """

    # ``auth import-chrome``: the Chrome profile is there but its files could
    # not be read. On macOS (27 and later) that is the OS denying every
    # application without Full Disk Access a look at Chrome's data; the user
    # has to grant it by hand in System Settings, and no API can ask for it.
    CHROME_PROFILE_NOT_READABLE = auto()


class CodedLatchkeyFailure(FrozenModel):
    """A failure latchkey reported with a code, as parsed off its stderr."""

    code: str = Field(description="The code as latchkey printed it, known to LatchkeyErrorCode or not")
    message: str = Field(description="Latchkey's own sentence about the failure")

    @property
    def known_code(self) -> LatchkeyErrorCode | None:
        """The code as a member, or None for a code newer than this package."""
        if self.code in {member.value for member in LatchkeyErrorCode}:
            return LatchkeyErrorCode(self.code)
        return None


# The key latchkey's ``formatCodedErrorAsJson`` writes first, which is what
# places the object in the output; a crash dump never names it.
_CODED_FAILURE_KEY: Final[str] = '"errorCode"'


def parse_coded_latchkey_failure(raw_output: str) -> CodedLatchkeyFailure | None:
    """The coded failure in a failed latchkey CLI's output, or None when it printed none.

    The object is decoded from wherever it opens rather than from a line of
    its own: Node writes its own warnings to stderr ahead of it, and nothing
    here depends on latchkey keeping it on one line.
    """
    key_index = raw_output.find(_CODED_FAILURE_KEY)
    if key_index == -1:
        return None
    start = raw_output.rfind("{", 0, key_index)
    if start == -1:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(raw_output, start)
    except json.JSONDecodeError as e:
        logger.warning(
            "Ignoring latchkey output that names an error code but is not a JSON object: {} ({})",
            raw_output[start:],
            e,
        )
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("errorCode")
    message = payload.get("errorMessage")
    if isinstance(code, str) and isinstance(message, str):
        return CodedLatchkeyFailure(code=code, message=message)
    return None


class ChromeImportOutcome(FrozenModel):
    """What one ``latchkey auth import-chrome`` run came to."""

    is_success: bool = Field(description="Whether the import completed")
    detail: str = Field(description="Why the import did not happen; empty on success")
    error_code: LatchkeyErrorCode | None = Field(
        default=None,
        description="The failure's code when latchkey gave one this package knows, so a surface can act on it",
    )


def merge_minds_latchkey_config(
    existing_config_json: str | None,
    custom_service_entries: Mapping[str, JsonValue] | None = None,
) -> str:
    """Merge minds' own state into a latchkey ``config.json``.

    Two things minds owns live in the upstream CLI's config file, and both must
    hold for *every* gateway that serves minds agents -- the desktop one and the
    VPS-resident one alike:

    * ``settings.hideBuiltinServices`` lists :data:`HIDDEN_BUILTIN_SERVICES`, so
      agents never see the built-in services that would confuse them.
    * ``registeredServices`` carries minds' additional (custom) services (see
      :func:`imbue.mngr_latchkey.additional_services.additional_service_registration_entries`),
      which is what lets the gateway resolve a request to one of them and inject
      its credentials. A gateway that holds the credentials but not the
      registration cannot use them at all, so the registration travels with them.

    ``custom_service_entries`` are the user-created services (see
    :mod:`imbue.mngr_latchkey.custom_services`) to merge in as well: the one
    being registered, or the set a machine store's config is rebuilt with. A
    caller with none to add passes nothing, and the custom services already in
    the file are preserved by the read-merge below.

    Returns the serialized config text, preserving any other content the input
    config holds: the ``settings`` and ``registeredServices`` blocks are
    read-merged, not clobbered, and unrelated top-level keys (e.g. latchkey's
    discovered ``browser``) are kept verbatim. **Preserving `registeredServices`
    entries this package does not own is load-bearing, not incidental**: a custom
    service lives only there, so clobbering the block instead of updating it
    would delete every one of them on the next gateway spawn. ``existing_config_json`` is the
    current config text, or ``None`` when there is no config yet (a fresh config
    starts from an empty object). Existing hidden entries are kept in order and
    only the missing ones are appended, so the result is stable across repeated
    applications. minds' own registrations are rewritten each time rather than
    only filled in when absent, so a definition that changes in a later release
    (a new base URL, a newly-added browser sign-in) reaches installs that already
    carry the old one; minds owns those service names.

    Raises :class:`LatchkeyError` if the input is not a valid JSON object, rather
    than silently discarding it; callers that read from a file add the file's
    path to the surfaced error.
    """
    config = _parse_config_object(existing_config_json)
    settings_value = config.get("settings")
    settings = settings_value if isinstance(settings_value, dict) else {}
    hidden_value = settings.get("hideBuiltinServices")
    hidden = list(hidden_value) if isinstance(hidden_value, list) else []
    for service in HIDDEN_BUILTIN_SERVICES:
        if service not in hidden:
            hidden.append(service)
    settings["hideBuiltinServices"] = hidden
    config["settings"] = settings
    registered_value = config.get("registeredServices")
    registered = registered_value if isinstance(registered_value, dict) else {}
    try:
        registered.update(additional_service_registration_entries())
    except AdditionalServicesCatalogError as e:
        raise LatchkeyError(f"Could not read the bundled additional services: {e}") from e
    if custom_service_entries:
        registered.update(custom_service_entries)
    config["registeredServices"] = registered
    return json.dumps(config, indent=2)


def _ensure_minds_latchkey_config(latchkey_directory: Path) -> None:
    """Ensure ``LATCHKEY_DIRECTORY/config.json`` carries minds' hidden services + registrations.

    Read-merge-write (via :func:`merge_minds_latchkey_config`) so latchkey's own
    settings survive. Called at ``initialize`` (so the registrations are in place
    for every local ``latchkey`` invocation, e.g. the connectors page's
    ``services info``) and again before each gateway spawn, so a package upgrade
    keeps both blocks current even for a directory latchkey created without them.
    The write is atomic: latchkey rewrites this same file when it discovers a
    browser, and a half-written config is unparseable to it.
    """
    config_path = latchkey_directory / CONFIG_FILENAME
    existing = config_path.read_text(encoding="utf-8") if config_path.is_file() else None
    try:
        content = merge_minds_latchkey_config(existing)
    except LatchkeyError as e:
        raise LatchkeyError(f"Failed to update latchkey config at {config_path}: {e}") from e
    atomic_write(config_path, content)


def _log_gateway_output_line(line: str, is_stdout: bool) -> None:
    """Forward one line of ``latchkey gateway`` output to the supervisor's structured log.

    :class:`ConcurrencyGroup` always pipes a child's stdout/stderr through a
    per-line callback; :meth:`GatewayOutputTail.on_output` (that callback for
    the gateway) hands each line here. The gateway is a
    subprocess whose output is unstructured text we cannot emit as native JSONL
    events ourselves, so instead of teeing it into a separate, unrotated file we
    route each line through loguru at DEBUG. That folds it into the supervisor's
    own rotating, timestamped JSONL log -- the same ``make_jsonl_file_sink``
    every other mngr/minds log uses -- so gateway output is timestamped and
    size-rotated like the rest of the logs. ``mngr latchkey forward`` points
    that log at ``<plugin_data_dir>/events.jsonl`` so the gateway's
    (potentially chatty) output stays in one dedicated, rotated file.
    """
    del is_stdout
    logger.debug("[latchkey gateway] {}", line.rstrip("\n"))


class GatewayOutputTail(MutableModel):
    """Rolling record of the last few output lines of one start of a gateway.

    The gateway's output otherwise only reaches the local JSONL log at DEBUG (see
    :func:`_log_gateway_output_line`), so a gateway that fails at startup leaves
    nothing in the error a remote reader sees. :meth:`on_output` keeps that DEBUG
    routing and also remembers the newest lines, so a failed bind can report what
    the gateway said before it died. Holds at most
    :data:`_GATEWAY_OUTPUT_TAIL_MAX_LINES` lines however long the gateway runs.
    """

    log_line: Callable[[str, bool], None] = Field(
        default=_log_gateway_output_line,
        frozen=True,
        description=(
            "Where each line goes as it arrives, with whether it came from stdout: the log of whatever "
            "started the gateway. An embedder that starts the doorway in the gateway's place names its own."
        ),
    )

    # Appended from the process's output reader thread, read from the spawning thread.
    _lines: deque[str] = PrivateAttr(default_factory=lambda: deque(maxlen=_GATEWAY_OUTPUT_TAIL_MAX_LINES))
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def on_output(self, line: str, is_stdout: bool) -> None:
        """``on_output`` callback for the gateway subprocess: route the line to the log and remember it."""
        self.log_line(line, is_stdout)
        with self._lock:
            self._lines.append(line.rstrip("\n"))

    def render(self, redacted_values: Collection[str]) -> str:
        """Return the remembered lines, newest last, with every ``redacted_values`` occurrence replaced.

        The gateway's environment carries its listen password and the
        credential-store encryption key; replacing those exact values keeps
        them out of the log even if the gateway ever echoed its configuration.
        Each line is cut to :data:`_GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS`.
        """
        with self._lock:
            lines = list(self._lines)
        rendered: list[str] = []
        for line in lines:
            for value in redacted_values:
                if value:
                    line = line.replace(value, "<redacted>")
            if len(line) > _GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS:
                line = line[:_GATEWAY_OUTPUT_TAIL_MAX_LINE_CHARS] + "...<truncated>"
            rendered.append(line)
        return "\n".join(rendered)


def _terminate_and_diagnose_unbound_gateway(
    process: RunningProcess,
    output_tail: GatewayOutputTail,
    host: str,
    port: int,
    is_reused_port: bool,
    redacted_values: Collection[str],
    events_log_path: Path,
) -> LatchkeyError:
    """Terminate a gateway that never bound ``host:port`` and return the error that says why.

    Logs the gateway's redacted output tail at WARNING, then builds an error
    naming whether the gateway had exited (and with which code) or was still
    starting, whether the port is bindable once the gateway is gone, and
    whether the attempt reused the previous gateway's port.
    """
    # Read before ``terminate()`` so it reflects the gateway itself: an exit
    # code means it died on its own (a port conflict or a startup fault),
    # ``None`` that it was still starting. The output is logged here too, so
    # it is recorded even if ``terminate()`` raises.
    exit_code_at_deadline = process.poll()
    logger.warning(
        "Latchkey gateway output before it failed to bind {}:{}:\n{}",
        host,
        port,
        output_tail.render(redacted_values) or "<no output>",
    )
    try:
        process.terminate()
    except (OSError, RuntimeError) as e:
        logger.warning("Failed to terminate half-started latchkey gateway: {}", e)
    # After cleanup, so the probe sees whatever holds the port other than this spawn.
    port_bindability = _describe_port_bindability(host, port)
    gateway_state = "still running" if exit_code_at_deadline is None else f"exited with code {exit_code_at_deadline}"
    return LatchkeyError(
        "Spawned latchkey gateway did not bind {}:{} within {:.1f}s "
        "(gateway {} at the deadline; port {} after cleanup; {}); see {} for details".format(
            host,
            port,
            _GATEWAY_BIND_TIMEOUT_SECONDS,
            gateway_state,
            port_bindability,
            "reused the previous gateway's port" if is_reused_port else "fresh port",
            events_log_path,
        )
    )


class _RunningGateway(FrozenModel):
    """In-memory record of the live gateway subprocess for one :class:`Latchkey`.

    A single ``Latchkey`` only ever owns at most one running gateway,
    so this is stored as a private ``_running_gateway: _RunningGateway | None``
    field. ``None`` means "not running"; non-``None`` carries both the
    bound listen port (cached so idempotent :meth:`Latchkey.start_gateway`
    calls can return the port without re-deriving it from the spawned
    subprocess) and the :class:`RunningProcess` so :meth:`stop_gateway`
    can terminate the child.
    """

    port: int = Field(description="TCP port the spawned ``latchkey gateway`` subprocess bound to.")
    process: RunningProcess = Field(
        description="Owning :class:`RunningProcess` returned by the spawning :class:`ConcurrencyGroup`.",
    )

    # ``RunningProcess`` is not pydantic-native; tolerate it through
    # the model so we can keep the field properly typed without
    # falling back to ``Any``.
    model_config = {"arbitrary_types_allowed": True, "frozen": True, "extra": "forbid"}


class Latchkey(MutableModel):
    """Wraps every interaction with the upstream ``latchkey`` CLI.

    Spawns and tracks the single shared ``latchkey gateway`` subprocess;
    derives the gateway's shared password and mints per-agent
    permissions-override JWTs via ``latchkey gateway create-jwt``;
    exposes ``services_info`` to query credential state and supported auth
    options; and ``auth_browser`` to launch the interactive sign-in flow.
    The gateway is a child of whichever process calls ``start_gateway`` (it
    runs in the concurrency group passed in; in practice the ``mngr latchkey
    forward`` that owns the directory), so it ends with that process. Nothing
    adopts a gateway an earlier process left behind: ``initialize()`` does no
    cross-process gateway-record reconciliation (see its docstring).
    """

    latchkey_binary: str = Field(default=LATCHKEY_BINARY, frozen=True, description="Path to Latchkey binary")
    device: DesktopDeviceIdentity | None = Field(
        default=None,
        frozen=True,
        description=(
            "The desktop this computer is to the machines it connects to, which the shared gateway's "
            "``device_list.mjs`` extension reports on ``/devices``. Only a ``Latchkey`` that spawns the gateway "
            "needs one; ``None`` leaves that route answering that no device is configured."
        ),
    )
    listen_host: str = Field(
        default=_DEFAULT_LISTEN_HOST,
        frozen=True,
        description="Host to bind the shared gateway to",
    )
    latchkey_directory: Path = Field(
        frozen=True,
        description=(
            "Root directory for everything latchkey-related. Passed through to spawned "
            "subprocesses as ``LATCHKEY_DIRECTORY`` so the upstream ``latchkey`` CLI's "
            "credential / config files live here, and also used as the parent of the "
            "plugin's own metadata subdirectory (``mngr_latchkey/``, accessible via "
            ":attr:`plugin_data_dir`). The per-directory encryption key is also rooted "
            "here -- see :func:`load_or_create_encryption_key` and "
            ":meth:`_load_encryption_key`. Required."
        ),
    )

    external_gateway_port: int | None = Field(
        default=None,
        frozen=True,
        description=(
            "The port of a gateway over this directory that this object's creator runs, or has run for it, "
            "in place of the ``latchkey gateway`` this class would spawn: the doorway, which an embedder "
            "starts itself. When set, ``start_gateway`` answers this port and spawns nothing, and whoever "
            "runs that gateway prepares the directory for it (:meth:`prepare_gateway_directory`)."
        ),
    )

    shutdown_event: ShutdownEvent | None = Field(
        default=None,
        frozen=True,
        description=(
            "Ends the ``latchkey auth`` commands this object runs when it is set, which is how an embedder ends a "
            "browser sign-in its user abandoned: a latchkey command waits on the user for as long as latchkey "
            "does. None lets every command run to its own end."
        ),
    )

    # ``_running_gateway`` is the single source of truth for the
    # gateway's lifecycle: ``None`` means "not running"; non-``None``
    # carries both the bound listen port (for return-value caching
    # across idempotent :meth:`start_gateway` calls) and the
    # :class:`RunningProcess` so :meth:`stop_gateway` can SIGTERM the
    # child.
    _running_gateway: _RunningGateway | None = PrivateAttr(default=None)
    _gateway_password: str | None = PrivateAttr(default=None)
    _admin_jwt: str | None = PrivateAttr(default=None)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Held *only* across the slow spawn path so two concurrent
    # ``start_gateway`` callers cannot both decide to spawn a fresh
    # gateway and leak the loser's subprocess. Kept separate from
    # ``_lock`` (which is held only for short state-mutation critical
    # sections) so the slow spawn path doesn't block fast-path readers.
    _spawn_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    # Spawn attempts that have failed since the last successful one. Read and
    # written only while holding ``_spawn_lock``. Logged with every respawn so a
    # gateway that keeps failing to come back reads as one counted streak.
    _consecutive_failed_spawns: int = PrivateAttr(default=0)
    _is_initialized: bool = PrivateAttr(default=False)
    _has_ensured_browser: bool = PrivateAttr(default=False)

    # Gateway lifecycle

    @property
    def plugin_data_dir(self) -> Path:
        """Return the directory the plugin owns under :attr:`latchkey_directory`.

        Always ``<latchkey_directory>/mngr_latchkey/``. The plugin writes
        all of its own files (default permissions, per-agent permissions,
        opaque handles, log files, forward-supervisor record) here so
        they cannot collide with anything the upstream ``latchkey``
        CLI chooses to put in :attr:`latchkey_directory`.
        """
        return _plugin_data_dir(self.latchkey_directory)

    def initialize(self) -> None:
        """Validate the latchkey binary.

        Runs ``latchkey --version`` and refuses to continue if the
        installed CLI is older than :data:`LATCHKEY_MIN_VERSION`. The
        check happens at ``initialize`` time (rather than at the first
        ``ensure_gateway_started`` call) so misconfiguration surfaces
        immediately, before any agent has had a chance to be told to
        use the gateway.

        Also writes this plugin's state into latchkey's own ``config.json`` -- the hidden
        built-in services and the registrations of minds' additional (custom)
        services (see :func:`merge_minds_latchkey_config`), so the gateway can
        resolve their requests and inject their credentials. This happens before
        the gateway is spawned so the running gateway picks the registrations up.

        There is intentionally **no** cross-process gateway-record
        reconciliation: the new ``mngr latchkey forward`` /
        :class:`LatchkeyForwardSupervisor` design guarantees at most
        one process per latchkey directory ever spawns a gateway, so
        adopting a peer's running gateway from disk would only matter
        in the abnormal-exit case where the previous forward crashed
        and left an orphan. Orphans are accepted as a rare leak (no
        reverse tunnel still points at them once the previous forward
        died, so they sit idle until ``pkill latchkey`` runs).

        Raises:
            LatchkeyBinaryNotFoundError: when the configured binary is
                not on ``PATH`` / does not exist.
            LatchkeyVersionError: when the installed binary is older
                than :data:`LATCHKEY_MIN_VERSION`.
            LatchkeyError: for other ``latchkey --version`` failures
                (non-zero exit, unparseable output, spawn error).
        """
        self._check_minimum_version()
        _ensure_minds_latchkey_config(self.latchkey_directory)
        with self._lock:
            self._is_initialized = True

    def register_custom_service(
        self, store_directory: Path, service_name: str, registration: Mapping[str, JsonValue]
    ) -> None:
        """Register a user-created custom service on one machine: in the ``config.json`` of its store.

        The registration *is* the service: everything else about a custom one --
        its label, its Detent scope, the domain that scope pins -- is derived
        from this entry, so there is no second place to write (see
        :mod:`imbue.mngr_latchkey.custom_services`). ``store_directory`` is
        this computer's own latchkey directory for a service on this computer's
        machine, or a machine store for one on the remote machine it mirrors
        (see :func:`write_custom_service_registration`).

        The desktop gateway's extension catalog is re-materialized afterwards
        so its view of which services exist, on any machine, matches the
        desktop's immediately rather than at the next gateway spawn.

        Raises :class:`LatchkeyError` if the config cannot be read or written.
        """
        write_custom_service_registration(store_directory, service_name, registration)
        materialize_bundled_extensions(self.latchkey_directory)

    def deregister_custom_service(self, store_directory: Path, service_name: str) -> None:
        """Deregister a custom service from one machine: the inverse of :meth:`register_custom_service`.

        What signing out of a custom service's last account comes to, so that
        the next request for its origin registers what that request asks for
        rather than silently reusing what an earlier one did. The gateway's
        catalog is re-materialized the same way.

        Raises :class:`LatchkeyError` if the config cannot be read or written.
        """
        remove_custom_service_registration(store_directory, service_name)
        materialize_bundled_extensions(self.latchkey_directory)

    def start_gateway(self, concurrency_group: ConcurrencyGroup) -> int:
        """Start the shared gateway and return its bound listen port.

        ``concurrency_group`` owns the gateway subprocess: when it exits
        (e.g. on ``mngr latchkey forward`` shutdown), the gateway is
        terminated as part of the group's normal cleanup. There is no
        cross-process adoption -- the only caller that ever spawns a
        gateway is ``mngr latchkey forward``, and the supervisor wrapper
        makes sure at most one such process runs per latchkey directory.

        In-process idempotent: subsequent calls observe the cached
        :class:`_RunningGateway` and return the already-bound port
        without re-spawning. Thread-safe within a single process via
        ``_spawn_lock``.

        Pair the returned port with :attr:`listen_host` to build the
        gateway URL (``http://<listen_host>:<port>``).

        With :attr:`external_gateway_port` set, the gateway is somebody
        else's to run: its port is answered and nothing is spawned.
        """
        # Fast path: already running and its subprocess is still alive.
        with self._lock:
            self._require_initialized_locked()
            running = self._running_gateway
        if self.external_gateway_port is not None:
            return self.external_gateway_port
        if running is not None and running.process.poll() is None:
            return running.port
        plugin_dir = self.plugin_data_dir
        # Slow path: serialize spawning. Double-check after acquiring the spawn
        # lock so a concurrent caller that already (re)spawned is observed before
        # we duplicate the work. A dead cached gateway (its subprocess exited --
        # e.g. it crashed mid-session) is respawned here rather than returning its
        # stale port; its previously-bound port is reused so agent reverse tunnels
        # and the published ``gateway_port`` stay valid across the restart.
        with self._spawn_lock:
            with self._lock:
                running = self._running_gateway
            if running is not None and running.process.poll() is None:
                return running.port
            preferred_port = running.port if running is not None else None
            failed_spawns_before = self._consecutive_failed_spawns
            # ``running`` is the last gateway that came up: a failed spawn is
            # never recorded, so after a failure streak this is still the gateway
            # whose death began the streak, and the exit code logged is its own.
            if running is not None:
                logger.info(
                    "Respawning shared Latchkey gateway on its previous port {}:{} "
                    "(last running gateway exit code {}; {} consecutive failed spawn(s) before this attempt)",
                    self.listen_host,
                    preferred_port,
                    running.process.poll(),
                    failed_spawns_before,
                )
            # Counted as failed until it returns, so every way out of
            # ``_spawn_gateway`` other than success extends the streak.
            self._consecutive_failed_spawns = failed_spawns_before + 1
            port, process = self._spawn_gateway(concurrency_group, plugin_dir, preferred_port=preferred_port)
            self._consecutive_failed_spawns = 0
            if failed_spawns_before > 0:
                logger.info(
                    "Shared Latchkey gateway came up on {}:{} after {} consecutive failed spawn(s)",
                    self.listen_host,
                    port,
                    failed_spawns_before,
                )
            with self._lock:
                self._running_gateway = _RunningGateway(port=port, process=process)
        return port

    def stop_gateway(self) -> None:
        """Terminate the gateway tracked by this :class:`Latchkey` instance.

        SIGTERMs the underlying subprocess via the tracked
        :class:`RunningProcess` and clears the in-memory state. The
        ``ConcurrencyGroup`` that owns the subprocess would also
        terminate it on its own ``__exit__``; calling ``stop_gateway``
        explicitly is the way ``mngr latchkey forward``'s signal
        handler tears the gateway down *before* the CG exits, so the
        user sees a clean log line + a deterministic order.

        Per-agent ``latchkey_permissions.json`` files are intentionally
        *not* deleted: minds does not delete other per-agent state on
        destruction either, and keeping them around means previously
        granted permissions survive desktop-client restarts and
        reboots.
        """
        with self._lock:
            running = self._running_gateway
            self._running_gateway = None
        if running is not None:
            logger.info(
                "Stopping shared Latchkey gateway ({}:{})",
                self.listen_host,
                running.port,
            )
            try:
                running.process.terminate()
            except (OSError, RuntimeError) as e:
                logger.warning("Failed to terminate Latchkey gateway cleanly: {}", e)

    @property
    def is_gateway_running(self) -> bool:
        """Whether this :class:`Latchkey` has a spawned gateway whose subprocess is still alive.

        Checks actual subprocess liveness (via ``poll()``), not merely the presence
        of a tracked record, so a gateway that exited unexpectedly reads as
        not-running and the supervisor's gateway health check can respawn it.
        """
        if self.external_gateway_port is not None:
            # Whoever runs that gateway watches it.
            return True
        with self._lock:
            running = self._running_gateway
        return running is not None and running.process.poll() is None

    def prepare_gateway_directory(self) -> Path:
        """Put in place what a gateway over this directory reads when it starts, and return the default permissions file.

        Whatever starts the gateway calls this first: this class before it
        spawns ``latchkey gateway``, and an embedder before it starts the
        doorway. It writes the deny-all default permissions file when there is
        none, the bundled extensions and their data files, and this plugin's
        part of ``config.json``, and starts ``latchkey ensure-browser`` once.
        """
        plugin_dir = self.plugin_data_dir
        # Fire off ``latchkey ensure-browser`` in parallel the first time a
        # gateway is about to start in this session. It runs in the background
        # and is not waited for.
        self._ensure_browser_once(plugin_dir)

        # Latchkey treats a missing permissions file as ``allow all``, so an
        # empty-rules default file is always materialized before a gateway
        # starts. This guarantees that any request that fails to attach a
        # valid permissions-override JWT is denied for every service rather
        # than implicitly granted. A pre-existing file is left alone in case
        # the user inspected it.
        default_perms = default_permissions_path(plugin_dir)
        if not default_perms.is_file():
            save_permissions(default_perms, LatchkeyPermissionsConfig())

        # Drop the bundled gateway extensions into LATCHKEY_DIRECTORY so
        # ``latchkey gateway`` picks them up at startup, and the doorway finds
        # the two data files there. Always rewrites so a package upgrade
        # overrides any stale on-disk copy.
        materialize_bundled_extensions(self.latchkey_directory)

        # Re-merge minds' state into ``config.json`` before the gateway reads it:
        # the built-in services that would confuse agents stay hidden, and the
        # additional (custom) services stay registered, so this gateway can
        # inject their credentials.
        _ensure_minds_latchkey_config(self.latchkey_directory)
        return default_perms

    def build_gateway_environment(self, listen_port: int) -> dict[str, str]:
        """The environment a gateway over this directory is started with, listening on ``listen_port``.

        What ``latchkey gateway`` reads its configuration from, and what the
        doorway reads the same values from when it runs in that gateway's
        place. Call :meth:`prepare_gateway_directory` first: the environment
        names the default permissions file that writes.

        Raises :class:`LatchkeyError` if the gateway's password cannot be derived.
        """
        try:
            password = self.derive_gateway_password()
        except LatchkeyJwtMintError as e:
            raise LatchkeyError(f"Failed to derive gateway password: {e}") from e
        return _build_gateway_env(
            listen_host=self.listen_host,
            listen_port=listen_port,
            latchkey_directory=self.latchkey_directory,
            permissions_config_path=default_permissions_path(self.plugin_data_dir),
            listen_password=password,
            extension_permissions_root=self.plugin_data_dir,
            local_device=self.device,
            encryption_key=self._load_encryption_key(),
        )

    # Password / JWT derivation

    def derive_gateway_password(self) -> str:
        """Return a stable password for this computer's own shared gateway.

        Derived by minting a permissions-override JWT for a hard-coded
        sentinel path (which is never validated, never reached, and
        never consulted by the gateway itself) and SHA-256-hashing the
        result. The derivation is purely a function of the user's
        Latchkey encryption key, so the password is stable across
        desktop-client restarts without minds having to persist it in
        plaintext anywhere.

        The same value is set as ``LATCHKEY_GATEWAY_LISTEN_PASSWORD`` on
        the spawned gateway and as ``LATCHKEY_GATEWAY_PASSWORD`` on every
        agent so the gateway accepts agent traffic.

        A remote workspace's gateway runs on its own machine and has a listen
        password of its own, which this value only *seeds*: it is what the
        workspaces this computer creates are given, so a machine being
        provisioned for the first time takes it, and every later pass -- from
        here or from another of the user's computers -- adopts whatever the
        machine ended up with (see
        :func:`~imbue.mngr_latchkey.remote.provisioning._resolve_machine_gateway_password`).
        This value is still what such a machine's forwarding extension presents
        on the hop back to this computer's gateway.

        Cached after the first successful invocation. Raises
        ``LatchkeyJwtMintError`` if ``latchkey gateway create-jwt``
        fails (e.g. no encryption key configured).
        """
        with self._lock:
            cached = self._gateway_password
        if cached is not None:
            return cached
        sentinel_jwt = self._run_create_jwt(_GATEWAY_PASSWORD_SENTINEL_PATH)
        password = hashlib.sha256(sentinel_jwt.encode("utf-8")).hexdigest()
        with self._lock:
            self._gateway_password = password
        return password

    def create_admin_permissions_jwt(self) -> str:
        """Mint (and cache) the JWT for the admin permissions file.

        Materializes the admin permissions file at
        :func:`admin_permissions_path` if it does not already exist
        (idempotent) and returns a JWT pointing at it. The returned
        token is what callers send in the
        ``X-Latchkey-Gateway-Permissions-Override`` header when they
        want to reach the gateway's bundled ``permissions`` /
        ``permission-requests`` extensions with admin-level
        permissions.

        Cached on the :class:`Latchkey` instance after the first
        successful mint -- subsequent calls return the same string
        without shelling out again.

        Raises:
            LatchkeyJwtMintError: if ``latchkey gateway create-jwt``
                fails (e.g. no encryption key configured).
            LatchkeyStoreError: if the admin permissions file cannot be
                materialized on disk.
        """
        with self._lock:
            cached = self._admin_jwt
        if cached is not None:
            return cached
        admin_path = ensure_admin_permissions_file(self.plugin_data_dir)
        jwt = self.create_permissions_override_jwt(admin_path)
        with self._lock:
            self._admin_jwt = jwt
        return jwt

    def create_permissions_override_jwt(self, permissions_path: Path) -> str:
        """Mint an HS256 JWT that points the gateway at ``permissions_path``.

        Wraps ``latchkey gateway create-jwt --no-validate <path>``. The
        ``--no-validate`` flag is used because the file may not exist on
        the desktop-client filesystem at JWT-mint time (it lives wherever
        the gateway can read it; for now that is the same machine, but
        the JWT itself does not depend on existence). The returned JWT
        is the value to send in ``LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE``
        / the ``X-Latchkey-Gateway-Permissions-Override`` header.

        Raises ``LatchkeyJwtMintError`` if minting fails.
        """
        return self._run_create_jwt(str(permissions_path))

    def _run_create_jwt(self, permissions_config_path: str) -> str:
        """Run ``latchkey gateway create-jwt --no-validate <path>`` and return the JWT.

        Skips the existence check (``--no-validate``) so callers can
        mint JWTs for paths the desktop-client process cannot see (and
        so we can use the password-derivation sentinel path which is
        intentionally bogus). ``LATCHKEY_GATEWAY`` is explicitly
        cleared from the child env: the upstream CLI refuses to run
        ``gateway create-jwt`` in gateway-client mode, and the user
        might have it set in their shell.
        """
        env = _build_local_latchkey_env(self.latchkey_directory, encryption_key=self._load_encryption_key())
        cg = ConcurrencyGroup(name="latchkey-create-jwt")
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=[
                        self.latchkey_binary,
                        "gateway",
                        "create-jwt",
                        "--no-validate",
                        permissions_config_path,
                    ],
                    timeout=_CREATE_JWT_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=env,
                )
        except ConcurrencyExceptionGroup as group:
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            raise LatchkeyJwtMintError(f"Failed to launch 'latchkey gateway create-jwt': {group}") from group
        if result.returncode != 0:
            raise LatchkeyJwtMintError(
                "'latchkey gateway create-jwt' exited {} for {!r}: {}".format(
                    result.returncode,
                    permissions_config_path,
                    result.stderr.strip() or result.stdout.strip(),
                )
            )
        jwt = result.stdout.strip()
        if not jwt:
            raise LatchkeyJwtMintError(
                f"'latchkey gateway create-jwt' produced empty output for {permissions_config_path!r}"
            )
        return jwt

    # Credential export

    def export_credentials_subset(
        self,
        destination: Path,
        service_names: Collection[str],
        *,
        destination_key: SecretStr | None = None,
        account: str | None = None,
    ) -> None:
        """Write a re-encrypted copy of the credential store, filtered to ``service_names``.

        Shells out to ``latchkey auth re-encrypt <destination> --services <service> ...``.
        ``account`` narrows the copy further, to one account of the selected
        services (``--account``): the export fails when no selected service
        stores that account, so a bundle can never quietly be empty.
        ``destination`` is an output *directory* (which must already exist): the
        source store (this :class:`Latchkey`'s ``LATCHKEY_DIRECTORY``) is
        decrypted with the current per-directory encryption key and a
        re-encrypted copy containing *only* the listed services' credentials is
        written into it as ``credentials.json.enc``.

        ``destination_key`` is the key the copy is encrypted with, handed to the
        child on stdin so it never appears in ``argv``. This is what moves
        credentials across a key boundary -- to a machine that keeps its own
        encryption key, or back from one. Omitting it passes an empty stdin, which
        makes ``re-encrypt`` reuse the source key, keeping the copy readable by the
        same gateway -- and the same derived password / permissions-override JWTs
        -- as the canonical store.

        ``service_names`` must be non-empty: ``--services`` requires at
        least one service, and an empty bundle is meaningless. The caller
        resolves the host's granted services (and drops the ones with no
        stored credentials) first, and handles the "nothing to ship" case
        itself rather than calling this with an empty set. The only
        credentials that ever reach a host are the ones its permissions
        allow and that are actually stored.

        Raises:
            LatchkeyError: if ``service_names`` is empty, the binary
                cannot be launched, or the ``re-encrypt`` command exits
                non-zero.
        """
        if not service_names:
            raise LatchkeyError("export_credentials_subset requires at least one service; got an empty set")
        env = _build_local_latchkey_env(self.latchkey_directory, encryption_key=self._load_encryption_key())
        # Sorted for a deterministic command line (stable logs / tests);
        # the set of services is order-independent.
        command = [self.latchkey_binary, "auth", "re-encrypt", str(destination), "--services", *sorted(service_names)]
        if account is not None:
            command.extend(["--account", account])
        # An empty stdin is not the same as no stdin here: ``re-encrypt`` blocks
        # reading it, so the child must always see EOF.
        stdin_bytes = b"" if destination_key is None else destination_key.get_secret_value().encode("utf-8")
        cg = ConcurrencyGroup(name="latchkey-reencrypt")
        start_time = time.monotonic()
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=command,
                    timeout=_REENCRYPT_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=env,
                    stdin_bytes=stdin_bytes,
                )
        except ConcurrencyExceptionGroup as group:
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            raise LatchkeyError(f"Failed to launch 'latchkey auth re-encrypt': {group}") from group
        elapsed_seconds = time.monotonic() - start_time
        if result.returncode != 0:
            # A signal exit (e.g. -15) reads the same whether our own timeout
            # killed the child or something outside this process did, so the
            # message carries what tells them apart: whether the timeout had
            # passed and how long the run took.
            raise LatchkeyError(
                "'latchkey auth re-encrypt' exited {} writing {} (timed_out={}, "
                "elapsed={:.2f}s of {:.0f}s timeout, services={}, has_destination_key={}, has_account={}): {}".format(
                    result.returncode,
                    destination,
                    result.is_timed_out,
                    elapsed_seconds,
                    _REENCRYPT_TIMEOUT_SECONDS,
                    len(service_names),
                    destination_key is not None,
                    account is not None,
                    result.stderr.strip() or result.stdout.strip(),
                )
            )

    # Another machine's store

    def reencrypt_foreign_store(
        self, store: EncryptedCredentialStore, store_key: SecretStr, destination_key: SecretStr
    ) -> EncryptedCredentialStore | None:
        """Return another machine's ``store`` re-encrypted under ``destination_key``, or ``None`` when it holds nothing.

        The store is read under ``store_key``, the key its machine keeps it
        under, from a scratch copy: this :class:`Latchkey`'s own directory and
        key play no part. The copy comes back in the format this computer's CLI
        writes, since the run migrates an older store first.

        Every credential in the store is read, so a credential whose type a
        latchkey plugin defines is readable only with that plugin installed
        here; the scratch directory shares this directory's plugins for that.

        Raises:
            LatchkeyError: when the CLI cannot be launched, or refuses the store
                for any reason other than it holding no credentials (a
                ``store_key`` that does not open it included).
        """
        with (
            _foreign_store_directory(store, self.latchkey_directory) as store_directory,
            tempfile.TemporaryDirectory(prefix="mngr-latchkey-reencrypted-") as destination,
        ):
            result = self._run_against_foreign_store(
                store_directory,
                store_key,
                ["auth", "re-encrypt", destination],
                stdin_bytes=destination_key.get_secret_value().encode("utf-8"),
            )
            if result.returncode != 0:
                if _NOTHING_TO_REENCRYPT_MESSAGE in result.stderr:
                    return None
                raise LatchkeyError(
                    "'latchkey auth re-encrypt' of another machine's store exited {}: {}".format(
                        result.returncode, result.stderr.strip() or result.stdout.strip()
                    )
                )
            return _read_reencrypted_store(Path(destination))

    def does_key_open_foreign_store(self, store: EncryptedCredentialStore, candidate_key: SecretStr) -> bool:
        """Whether another machine's ``store`` decrypts under ``candidate_key``.

        Asked of an offline ``auth list`` against a scratch copy. Only
        upstream's own wrong-key refusal counts as a no: a caller gives up on a
        store no key it holds opens, so any other failure (a store in a format
        newer than this CLI reads, say) is raised rather than read as one.

        Raises:
            LatchkeyError: when the CLI cannot be launched, or fails for any
                reason other than the key.
        """
        with _foreign_store_directory(store, self.latchkey_directory) as store_directory:
            result = self._run_against_foreign_store(
                store_directory, candidate_key, ["auth", "list", "--offline"], stdin_bytes=b""
            )
        if result.returncode == 0:
            return True
        elif _WRONG_ENCRYPTION_KEY_MESSAGE in result.stderr:
            return False
        else:
            raise LatchkeyError(
                "'latchkey auth list' of another machine's store exited {}: {}".format(
                    result.returncode, result.stderr.strip() or result.stdout.strip()
                )
            )

    def _run_against_foreign_store(
        self, store_directory: Path, store_key: SecretStr, argv: Sequence[str], stdin_bytes: bytes
    ) -> FinishedProcess:
        """Run ``latchkey <argv>`` against the store in ``store_directory``, under ``store_key``.

        Raises:
            LatchkeyError: when the CLI cannot be launched.
        """
        cg = ConcurrencyGroup(name="latchkey-foreign-store")
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=[self.latchkey_binary, *argv],
                    timeout=_FOREIGN_STORE_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=_build_foreign_store_env(store_directory, store_key),
                    stdin_bytes=stdin_bytes,
                )
        except ConcurrencyExceptionGroup as group:
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            raise LatchkeyError(f"Failed to launch 'latchkey {' '.join(argv[:2])}': {group}") from group
        return result

    # Service introspection

    def services_info(self, service_name: str, *, is_offline: bool = False) -> LatchkeyServiceInfo | None:
        """Run ``latchkey services info <service>`` and return the parsed output.

        Latchkey emits pretty-printed JSON to stdout; we parse it and pull
        out the per-account ``credentials`` object, ``authOptions``, and
        ``setCredentialsExample``. The per-account statuses are reduced to an
        aggregate ``credential_status`` (see :func:`_aggregate_credential_status`)
        and the individual accounts are exposed on ``accounts``. A probe that
        fails outright (process error, malformed output) returns ``None``
        rather than raising, so every caller decides for itself what to do
        when latchkey has no answer instead of receiving a plausible-looking
        guess.

        When ``is_offline`` is set, ``--offline`` is passed so latchkey
        reports the *stored* credential state without any network
        validation -- enough to tell ``MISSING`` (nothing stored) from a
        present credential, which is all the credential-export filter
        needs and avoids a per-service network round-trip.
        """
        env = _build_env_with_latchkey_directory(self.latchkey_directory, encryption_key=self._load_encryption_key())
        command = [self.latchkey_binary, "services", "info", service_name]
        if is_offline:
            command.append("--offline")
        cg = ConcurrencyGroup(name="latchkey-services-info")
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=command,
                    timeout=_SERVICES_INFO_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=env,
                )
        except ConcurrencyExceptionGroup as group:
            # ``ConcurrencyGroup`` wraps the underlying error (e.g. a
            # ``ProcessSetupError`` when the latchkey binary is missing /
            # unexecutable) in an exception group on context-manager exit.
            # The docstring promises any process error degrades to ``None``
            # rather than raising, so callers (e.g. the request dialog
            # renderer) can fall back to legacy behaviour instead of
            # crashing. Anything that isn't a process-setup failure is
            # re-raised so genuinely unexpected bugs still surface.
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            logger.warning("latchkey services info {} failed to start: {}", service_name, group)
            return None
        if result.returncode != 0:
            logger.warning(
                "latchkey services info {} exited {}: {}",
                service_name,
                result.returncode,
                result.stderr.strip(),
            )
            return None

        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            logger.warning("Could not parse 'latchkey services info {}' output as JSON: {}", service_name, e)
            return None

        if not isinstance(payload, dict):
            logger.warning("'latchkey services info {}' returned non-object JSON", service_name)
            return None

        accounts = _parse_accounts(payload, service_name)
        return LatchkeyServiceInfo(
            credential_status=_aggregate_credential_status(accounts),
            accounts=accounts,
            auth_options=_parse_auth_options(payload, service_name),
            set_credentials_example=_parse_set_credentials_example(payload, service_name),
            is_system_browser_login_supported=_parse_is_system_browser_login_supported(payload, service_name),
        )

    def auth_list(self, *, is_offline: bool = False) -> dict[str, tuple[ServiceAccountCredential, ...]]:
        """Run ``latchkey auth list`` and return the stored accounts keyed by service.

        latchkey emits a JSON object ``{service: {account: {credentialType,
        credentialStatus}}}`` (the default account keyed by the empty string).
        We parse it into ``{service_name: (ServiceAccountCredential, ...)}`` --
        one call that reports every service's accounts at once, so the settings
        page does not have to shell out per service.

        When ``is_offline`` is set, ``--offline`` is passed so latchkey reports
        the *stored* accounts without any per-account network validation (their
        status is then only ``missing`` or ``unknown``), which is all the
        connectors page needs.

        Any failure (process error, malformed output) degrades to an empty
        mapping rather than raising, mirroring :meth:`services_info`, so a
        transient latchkey problem renders as "no accounts" instead of crashing
        the page. A caller for which that would be destructive calls
        :meth:`read_auth_list`, or reads the store itself (see the per-account
        permissions migration).
        """
        try:
            return self.read_auth_list(is_offline=is_offline)
        except LatchkeyAuthListError as e:
            logger.warning("{}", e)
            return {}

    def read_auth_list(self, *, is_offline: bool = False) -> dict[str, tuple[ServiceAccountCredential, ...]]:
        """:meth:`auth_list`, for a caller that must tell an empty store from one that could not be listed.

        Raises:
            LatchkeyAuthListError: when the list cannot be run or read.
        """
        env = _build_env_with_latchkey_directory(self.latchkey_directory, encryption_key=self._load_encryption_key())
        command = [self.latchkey_binary, "auth", "list"]
        if is_offline:
            command.append("--offline")
        cg = ConcurrencyGroup(name="latchkey-auth-list")
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=command,
                    timeout=_SERVICES_INFO_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=env,
                )
        except ConcurrencyExceptionGroup as group:
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            raise LatchkeyAuthListError(f"latchkey auth list failed to start: {group}") from group
        if result.returncode != 0:
            raise LatchkeyAuthListError(f"latchkey auth list exited {result.returncode}: {result.stderr.strip()}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            raise LatchkeyAuthListError(f"Could not parse 'latchkey auth list' output as JSON: {e}") from e
        if not isinstance(payload, dict):
            raise LatchkeyAuthListError("'latchkey auth list' returned non-object JSON")
        return {
            str(service_name): _parse_account_map(account_map, str(service_name))
            for service_name, account_map in payload.items()
        }

    # Interactive auth

    def add_account(self, service_name: str, *, is_system_browser: bool = False) -> tuple[bool, str]:
        """Sign in to a *new* account for ``service_name``, one the service does not have yet.

        The sign-in has to let the user pick an account other than the one
        their browser is logged in to. By default it runs like an Approve
        (:meth:`auth_browser`) but with the ephemeral-browser mode enabled
        (:data:`LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR`): the browser latchkey
        controls starts with no saved session, so the user lands on a fresh
        sign-in screen.

        ``is_system_browser`` runs it in the user's own browser instead, which
        cannot start from a clean session. Callers pass it only for a service
        that reports the system-browser capability and whose sign-in there
        asks which account to use
        (:func:`is_account_chosen_in_system_browser_login`); any other would be
        silently signed in as the account already logged in, so it is refused.

        Either way the new account is never bound to a client an existing
        account left behind: the sign-in is handed a preparation of its own,
        or has the service's renewed first (see :meth:`auth_browser`). Returns
        ``(is_success, detail)``.
        """
        if not is_system_browser:
            return self.auth_browser(service_name, is_ephemeral=True)
        if not is_account_chosen_in_system_browser_login(service_name):
            raise LatchkeyError(
                f"An account cannot be added to '{service_name}' in the system browser: "
                "its sign-in there takes the account already logged in."
            )
        return self.auth_browser(service_name, is_system_browser=True)

    def auth_browser(
        self,
        service_name: str,
        *,
        is_ephemeral: bool = False,
        account: str | None = None,
        is_system_browser: bool = False,
    ) -> tuple[bool, str]:
        """Run ``latchkey auth browser <service>`` and report success or failure.

        ``is_system_browser`` opens the sign-in in the user's own default
        browser (:data:`LATCHKEY_SYSTEM_BROWSER_FLAG`) instead of the one
        latchkey controls, so they land where they are already signed in.
        Callers pass it only for a service whose ``services info`` reports
        :attr:`LatchkeyServiceInfo.is_system_browser_login_supported`; latchkey
        refuses the flag for any other. It cannot be combined with
        ``is_ephemeral``: the system browser's state is the user's own, so it
        cannot start from a clean session, and latchkey refuses the two
        together. A sign-in that needs the clean session (adding an account
        to a service whose sign-in takes the one logged in, :meth:`add_account`)
        therefore stays in the browser latchkey controls.
        Latchkey cannot tell when the system browser is closed, so an
        abandoned sign-in only fails once latchkey times it out (after 15
        minutes) rather than as soon as the window goes.

        ``account`` targets one already-stored account of the service (the
        unnamed default account is :data:`DEFAULT_ACCOUNT`), which is what a
        re-sign-in of a specific account needs. Latchkey still stores the
        result under whichever account the user actually logs in as, so
        callers must read the account back rather than assume it. Passing an
        account latchkey does not know about makes the call fail, so callers
        only pass one they have just seen in :meth:`services_info`.

        Returns ``(True, "")`` on a clean exit. Any non-zero exit -- whether
        from a cancelled browser flow, network failure, or something else --
        returns ``(False, message)`` where ``message`` carries the latchkey
        stderr (or stdout, or a generic fallback).

        A sign-in that could take its OAuth client, its redirect URI or its
        state payload from the directory's store is handed a preparation of
        its own instead (:func:`build_sign_in_preparation`), and runs as one
        ``latchkey auth browser``:

        * A sign-in to an Imbue Studio Google OAuth service
          (:data:`MINDS_GOOGLE_OAUTH_SERVICES`) runs against the client Imbue
          Studio provides, so the user signs in against the Imbue Studio
          consent screen instead of self-provisioning their own Google Cloud
          project. A failure there (the user closing the consent screen, say)
          is reported as-is. An account that was stored with another client
          moves to this one when it is signed in to again.

        * A sign-in to an MCP server (:func:`is_mcp_oauth_service`: a builtin
          MCP service, or a custom service registered with the ``mcp`` login
          flow) returns through the redirect page Imbue Studio hosts
          (:data:`MINDS_OAUTH_REDIRECT_URI`), whether or not it names an
          account. It registers a client with the server each time, a stored
          account's included.

        * A sign-in to any other service in the system browser is handed the
          empty preparation, unless latchkey takes none for the service
          (:data:`SERVICES_SIGNED_IN_WITHOUT_PREPARATION`).

        Any other service in the browser latchkey controls is signed in to
        bare, against whatever its store holds. Such a service may need a
        pre-registered OAuth client, has none until one is prepared, and until
        then the bare sign-in fails asking the caller to run ``latchkey auth
        browser-prepare <service>`` first. That error is the signal that
        nothing is registered yet: the self-setup ``auth browser-prepare`` step
        is run and the sign-in retried once. In ephemeral mode (adding a *new*
        account) the bare sign-in is skipped and the prepare step runs
        unconditionally, so a fresh account is never bound to the
        client/session an existing account already left behind.

        GitHub (:data:`GITHUB_SERVICE_NAME`) is signed in to here as latchkey
        signs in to it by itself, with a personal access token it creates in
        the browser it drives. ``account`` is not named to latchkey for it: an
        account that holds a GitHub app's tokens
        (:meth:`auth_browser_github_app`) carries the app, and latchkey would
        authorize the app again for it in place of creating a token.
        """
        _require_browser_modes_compatible(is_ephemeral=is_ephemeral, is_system_browser=is_system_browser)
        named_account = None if service_name == GITHUB_SERVICE_NAME else account
        is_mcp_oauth = is_mcp_oauth_service(service_name, read_registered_services(self.latchkey_directory))
        is_prepared_here = (
            service_name in MINDS_GOOGLE_OAUTH_SERVICES
            or is_mcp_oauth
            or (is_system_browser and service_name not in SERVICES_SIGNED_IN_WITHOUT_PREPARATION)
        )
        if is_prepared_here:
            return self.auth_browser_login(
                service_name,
                is_ephemeral=is_ephemeral,
                account=named_account,
                is_system_browser=is_system_browser,
                preparation=build_sign_in_preparation(
                    service_name, is_mcp_oauth=is_mcp_oauth, own_browser_state_payload=None
                ),
            )
        if not is_ephemeral:
            is_success, detail = self.auth_browser_login(
                service_name, account=named_account, is_system_browser=is_system_browser
            )
            if is_success:
                return True, ""
            if "latchkey auth browser-prepare" not in detail.lower():
                return False, detail
        # No client is registered yet (that is exactly what the browser-prepare
        # hint means) or we're in the ephemeral mode (typically a new account).
        logger.info(
            "latchkey auth browser {} reports preparation required; running 'auth browser-prepare' and retrying",
            service_name,
        )
        is_prepared, prepare_detail = self._run_latchkey_auth_command(
            log_label="auth browser-prepare",
            argv=["auth", "browser-prepare", service_name],
            service_name=service_name,
            is_ephemeral=is_ephemeral,
        )
        if not is_prepared:
            return False, prepare_detail
        return self.auth_browser_login(
            service_name, is_ephemeral=is_ephemeral, account=named_account, is_system_browser=is_system_browser
        )

    def auth_browser_in_own_browser(
        self, service_name: str, *, state_payload: str, account: str | None = None
    ) -> tuple[bool, str]:
        """Sign in to ``service_name`` in a browser this machine does not run, and report success or failure.

        The sign-in of a web client's owner in their own browser: latchkey
        builds the authorization address and hands it to the system's opener
        (:data:`LATCHKEY_SYSTEM_BROWSER_FLAG`), where the caller has put
        something that carries the address to that browser. The provider
        redirects to the page Imbue Studio hosts
        (:data:`MINDS_OAUTH_REDIRECT_URI`), which reads ``state_payload`` out of
        ``state`` to learn which web client to forward the callback to, and the
        caller hands the callback to latchkey's loopback server, whose port is
        the last dot-separated part of the ``state`` of the address.

        Runs one ``latchkey auth browser``, with ``--account`` when one is
        given, and has no fallback: a login that fails is the sign-in's
        failure. Returns ``(is_success, detail)``.

        Raises:
            LatchkeyError: for a service this cannot sign in to
                (:func:`build_sign_in_preparation`, and a service latchkey
                takes no preparation for, whose callback cannot be made to
                return through the page).
        """
        if service_name in SERVICES_SIGNED_IN_WITHOUT_PREPARATION:
            raise LatchkeyError(
                f"The service '{service_name}' cannot be signed in to in the owner's own browser: "
                "its sign-in takes no redirect URI"
            )
        is_mcp_oauth = is_mcp_oauth_service(service_name, read_registered_services(self.latchkey_directory))
        return self.auth_browser_login(
            service_name,
            account=account,
            is_system_browser=True,
            preparation=build_sign_in_preparation(
                service_name, is_mcp_oauth=is_mcp_oauth, own_browser_state_payload=state_payload
            ),
        )

    def auth_browser_by_method(
        self, service_name: str, method: SignInMethod, *, is_ephemeral: bool, is_system_browser: bool
    ) -> tuple[bool, str]:
        """Sign in to ``service_name`` by ``method``, in the browser asked for, in place of its own sign-in.

        Returns ``(is_success, detail)``.

        Raises:
            LatchkeyError: when the service has no such method (:data:`SIGN_IN_METHODS_BY_SERVICE`).
        """
        if (service_name, method) == (GITHUB_SERVICE_NAME, SignInMethod.APP):
            return self.auth_browser_github_app(is_ephemeral=is_ephemeral, is_system_browser=is_system_browser)
        raise LatchkeyError(f"The service '{service_name}' is not signed in to by the method {method}")

    def auth_browser_github_app(self, *, is_ephemeral: bool, is_system_browser: bool) -> tuple[bool, str]:
        """Sign in to GitHub by authorizing the GitHub app of :data:`STUDIO_GITHUB_APP_CLIENT_ID`.

        The other way to sign in to GitHub than :meth:`auth_browser`'s: the
        account stored holds the app's tokens (its credential type is
        :data:`LATCHKEY_CREDENTIAL_TYPE_OAUTH`), which reach only what the app
        is installed on, in place of a personal access token with broad scopes.

        The app is handed to this one sign-in
        (:data:`LATCHKEY_WITH_PREPARATION_FLAG`) and never registered with
        ``latchkey auth prepare``: a registered app stays in the directory's
        store, where every later GitHub sign-in would authorize it,
        :meth:`auth_browser`'s included. No account is named to latchkey:
        whichever one the user authorizes as is the one stored.

        Authorizing an app is a plain redirect, so it runs in either browser.
        Latchkey takes the system browser for GitHub only with an app to
        authorize, which is why its ``services info`` never advertises the
        capability. Returns ``(is_success, detail)``.
        """
        return self.auth_browser_login(
            GITHUB_SERVICE_NAME,
            is_ephemeral=is_ephemeral,
            is_system_browser=is_system_browser,
            preparation={
                "clientId": STUDIO_GITHUB_APP_CLIENT_ID,
                "clientSecret": STUDIO_GITHUB_APP_CLIENT_SECRET,
                "redirectUri": MINDS_OAUTH_REDIRECT_URI,
            },
        )

    def auth_browser_login(
        self,
        service_name: str,
        *,
        is_ephemeral: bool = False,
        account: str | None = None,
        is_system_browser: bool = False,
        preparation: Mapping[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Run a single ``latchkey auth browser <service> --strict`` with no preparation fallback.

        ``account`` is passed through to latchkey's global ``--account`` option
        and ``is_system_browser`` adds :data:`LATCHKEY_SYSTEM_BROWSER_FLAG`, which
        cannot be combined with ``is_ephemeral`` (see :meth:`auth_browser`).
        ``preparation`` is handed to this one sign-in
        (:data:`LATCHKEY_WITH_PREPARATION_FLAG`), the empty one too; None
        leaves the sign-in to whatever the directory's store holds.

        ``--strict`` (latchkey >= 3.17.0) makes the sign-in fail, instead of
        storing a partial credential, when the user grants fewer permissions
        than the service asked for -- a Google consent screen left with some
        checkboxes unticked. Only services that can tell what was granted
        enforce it (of the built-in ones, just Google); for the rest the flag
        is a no-op, so it is passed unconditionally.

        Unlike :meth:`auth_browser`, this never auto-runs ``auth
        browser-prepare`` on failure. Returns ``(True, "")`` on a clean exit,
        otherwise ``(False, detail)``.
        """
        _require_browser_modes_compatible(is_ephemeral=is_ephemeral, is_system_browser=is_system_browser)
        argv = ["auth", "browser", service_name, "--strict"]
        if account is not None:
            argv.extend(["--account", account])
        if preparation is not None:
            argv.extend([LATCHKEY_WITH_PREPARATION_FLAG, json.dumps(preparation)])
        if is_system_browser:
            argv.append(LATCHKEY_SYSTEM_BROWSER_FLAG)
        return self._run_latchkey_auth_command(
            log_label="auth browser",
            argv=argv,
            service_name=service_name,
            is_ephemeral=is_ephemeral,
        )

    def auth_clear(
        self,
        service_name: str,
        *,
        account: str | None = None,
        is_all: bool = False,
    ) -> tuple[bool, str]:
        """Clear stored credentials for a service, one account or all of them.

        latchkey 3.0.0 made ``auth clear`` account-aware:

        * ``is_all=True`` runs ``latchkey auth clear -y <service> --all``, wiping
          every account's credentials *and* the service's prepared OAuth client
          (plain ``auth clear`` no longer touches the preparation).
        * ``account`` (with ``is_all=False``) runs
          ``latchkey auth clear -y <service> --account <account>``, clearing just
          that one account. The default (unnamed) account is addressed with
          :data:`DEFAULT_ACCOUNT` (the empty string). Required when the service
          has more than one stored account, since latchkey refuses an ambiguous
          clear.
        * neither: runs the bare ``latchkey auth clear -y <service>``, which
          clears the single stored account (erroring if the service is
          ambiguous).

        ``is_all`` and ``account`` are mutually exclusive; ``is_all`` wins if
        both are somehow passed. Clearing an already-empty service is a harmless
        no-op (exit 0). Returns ``(is_success, detail)``.
        """
        argv = ["auth", "clear", "-y", service_name]
        if is_all:
            argv.append("--all")
        elif account is not None:
            argv.extend(["--account", account])
        else:
            # Bare clear: latchkey resolves the single stored account itself
            # (and errors if the service has more than one).
            pass
        return self._run_latchkey_auth_command(
            log_label="auth clear",
            argv=argv,
            service_name=service_name,
        )

    def auth_set_credentials(self, service_name: str, argv: Sequence[str]) -> tuple[bool, str]:
        """Run a ``latchkey auth set``-family command that stores credentials the user typed in.

        ``argv`` (everything after the binary) is built by
        :func:`imbue.mngr_latchkey.credential_commands.build_credential_command_argv`
        from the service's own ``setCredentialsExample``, so it already carries
        the ``--account`` option and the filled-in values. It is passed through
        verbatim and never logged, since it contains the user's secrets.
        Returns ``(is_success, detail)``.
        """
        return self._run_latchkey_auth_command(
            log_label="auth set",
            argv=list(argv),
            service_name=service_name,
            timeout_seconds=_AUTH_SET_TIMEOUT_SECONDS,
        )

    def import_chrome_browser_state(self) -> ChromeImportOutcome:
        """Run ``latchkey auth import-chrome`` (latchkey >= 3.16) and report the outcome.

        Imports the cookies of the user's default Google Chrome profile, and the
        localStorage of the login pages of the services latchkey knows, into
        this directory's encrypted browser state, so the browser latchkey opens
        for a sign-in starts out logged in wherever Chrome is. The browser state
        is one of the files every machine store shares with the desktop's (see
        ``remote/_mirror.py``), so one import serves every machine's sign-ins.

        Latchkey copies the profile and reads it through a headless Chrome, so
        the call takes tens of seconds; it is bounded by
        :data:`_IMPORT_CHROME_TIMEOUT_SECONDS`. A clean exit is a success --
        the exit status is the whole contract; what latchkey prints about the
        import only reaches the log. A failure carries the reason (no Chrome
        installed, no default profile, ...) and, when latchkey (>= 3.19)
        reported it with a code this package knows, that code, so a surface
        can say what to do about it rather than quote the sentence.
        """
        result = self._run_latchkey_subprocess(
            log_label="auth import-chrome",
            argv=["auth", "import-chrome"],
            name="latchkey auth import-chrome",
            timeout_seconds=_IMPORT_CHROME_TIMEOUT_SECONDS,
        )
        if result.returncode == 0:
            logger.info("latchkey auth import-chrome succeeded: {}", result.stdout.strip())
            return ChromeImportOutcome(is_success=True, detail="")
        if result.is_timed_out:
            logger.warning("latchkey auth import-chrome timed out after {}s", _IMPORT_CHROME_TIMEOUT_SECONDS)
            return ChromeImportOutcome(
                is_success=False,
                detail=f"Importing from Chrome did not finish within {_IMPORT_CHROME_TIMEOUT_SECONDS:.0f} seconds.",
            )
        raw_message = result.stderr.strip() or result.stdout.strip() or "latchkey auth import-chrome failed"
        logger.warning("latchkey auth import-chrome exited {}: {}", result.returncode, raw_message)
        coded_failure = parse_coded_latchkey_failure(raw_message)
        if coded_failure is not None:
            return ChromeImportOutcome(
                is_success=False, detail=coded_failure.message, error_code=coded_failure.known_code
            )
        return ChromeImportOutcome(
            is_success=False,
            detail=summarize_latchkey_failure(raw_message, fallback="latchkey auth import-chrome failed"),
        )

    def _run_latchkey_auth_command(
        self,
        log_label: str,
        argv: list[str],
        service_name: str,
        is_ephemeral: bool = False,
        timeout_seconds: float | None = None,
    ) -> tuple[bool, str]:
        """Run a single ``latchkey auth ...`` subcommand and translate its exit into ``(is_success, detail)``.

        ``log_label`` is the human-readable name of the subcommand
        (e.g. ``"auth browser"``, ``"auth browser-prepare"``) used in
        log lines, as the log-safe process name (the argv may carry
        credentials, so it must never be logged), and as the generic
        failure-message fallback.

        ``timeout_seconds`` bounds the child; leave it ``None`` for the
        interactive flows that wait on a human.

        The failure ``detail`` is user-facing (the settings page and the
        permission dialogs show it verbatim), so it is condensed to the
        meaningful line via :func:`summarize_latchkey_failure`; the full
        raw output still lands in the log.

        When ``is_ephemeral`` is set, :data:`LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR`
        is exported to the child so any browser flow starts from a clean session
        (used by :meth:`add_account`).
        """
        result = self._run_latchkey_subprocess(
            log_label=log_label,
            argv=argv,
            name=f"latchkey {log_label} {service_name}",
            is_ephemeral=is_ephemeral,
            timeout_seconds=timeout_seconds,
        )
        if result.returncode == 0:
            logger.info("latchkey {} {} succeeded", log_label, service_name)
            return True, ""
        raw_message = result.stderr.strip() or result.stdout.strip() or f"latchkey {log_label} failed"
        logger.warning(
            "latchkey {} {} exited {}: {}",
            log_label,
            service_name,
            result.returncode,
            raw_message,
        )
        return False, summarize_latchkey_failure(raw_message, fallback=f"latchkey {log_label} failed")

    def _run_latchkey_subprocess(
        self,
        log_label: str,
        argv: list[str],
        *,
        name: str,
        is_ephemeral: bool = False,
        timeout_seconds: float | None = None,
    ) -> FinishedProcess:
        """Run one ``latchkey`` subcommand against this directory and return the finished process.

        ``name`` is the log-safe process label (the argv may carry credentials,
        so it must never be logged). ``timeout_seconds`` bounds the child; leave
        it ``None`` for the interactive flows that wait on a human. When
        ``is_ephemeral`` is set, :data:`LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR` is
        exported so any browser flow starts from a clean session.
        """
        env = _build_env_with_latchkey_directory(self.latchkey_directory, encryption_key=self._load_encryption_key())
        if is_ephemeral:
            env[LATCHKEY_EPHEMERAL_BROWSER_ENV_VAR] = "1"
        group_name = f"latchkey-{log_label.replace(' ', '-')}"
        cg = (
            ConcurrencyGroup(name=group_name)
            if self.shutdown_event is None
            else ConcurrencyGroup(name=group_name, shutdown_event=ShutdownEvent.from_parent(self.shutdown_event))
        )
        with cg:
            # Without an explicit timeout the child is unbounded, which is what
            # ``auth browser`` needs: it waits on a real human completing the
            # browser sign-in flow, which can take arbitrarily long. ``auth
            # browser-prepare`` is typically non-interactive but may still hit
            # the network, so it keeps the same untimed treatment.
            return cg.run_process_to_completion(
                command=[self.latchkey_binary, *argv],
                timeout=timeout_seconds,
                is_checked_after=False,
                env=env,
                name=name,
            )

    # Internals

    def _require_initialized_locked(self) -> None:
        if not self._is_initialized:
            raise LatchkeyNotInitializedError(
                "Latchkey.initialize() must be called before use",
            )

    def _load_encryption_key(self) -> SecretStr:
        """Load (or, on first call against this directory, mint) the per-directory encryption key.

        Re-reads the on-disk key on every subprocess-spawn call rather
        than caching it on ``self`` so the secret only lives in
        parent-process memory for the duration of a single
        env-builder + process-spawn call frame. The on-disk file (and
        the spawned child's own copy of the env var) are the only
        steady-state holders.

        Re-raises :class:`LatchkeyEncryptionKeyPermissionError` as a
        :class:`LatchkeyError` so callers catching the latter (e.g.
        the ``mngr latchkey`` CLI's ``ClickException`` translator)
        get the friendly path.
        """
        try:
            return load_or_create_encryption_key(self.latchkey_directory)
        except LatchkeyEncryptionKeyPermissionError as e:
            raise LatchkeyError(str(e)) from e

    def _check_minimum_version(self) -> None:
        """Refuse to initialize if the installed latchkey CLI is too old.

        Runs ``latchkey --version`` and parses the (single-line, possibly
        ``v``-prefixed) version string with :class:`packaging.version.Version`.
        See :data:`LATCHKEY_MIN_VERSION` for the required version.
        """
        if shutil.which(self.latchkey_binary) is None and not Path(self.latchkey_binary).is_file():
            raise LatchkeyBinaryNotFoundError(f"Latchkey binary not found: {self.latchkey_binary}")

        env = _build_local_latchkey_env(self.latchkey_directory, encryption_key=self._load_encryption_key())
        cg = ConcurrencyGroup(name="latchkey-version")
        try:
            with cg:
                result = cg.run_process_to_completion(
                    command=[self.latchkey_binary, "--version"],
                    timeout=_VERSION_CHECK_TIMEOUT_SECONDS,
                    is_checked_after=False,
                    env=env,
                )
        except ConcurrencyExceptionGroup as group:
            if not group.only_exception_is_instance_of(ProcessSetupError):
                raise
            raise LatchkeyError(f"Failed to launch 'latchkey --version': {group}") from group
        if result.returncode != 0:
            raise LatchkeyError(
                "'latchkey --version' exited {} : {}".format(
                    result.returncode,
                    result.stderr.strip() or result.stdout.strip(),
                )
            )
        raw = result.stdout.strip()
        # Tolerate an optional leading ``v`` (some CLIs print ``v2.9.0``);
        # otherwise the string must be a valid PEP 440 version.
        cleaned = raw.removeprefix("v")
        try:
            installed = Version(cleaned)
        except InvalidVersion as e:
            raise LatchkeyError(f"Could not parse 'latchkey --version' output {raw!r}: {e}") from e
        minimum = Version(LATCHKEY_MIN_VERSION)
        if installed < minimum:
            raise LatchkeyVersionError(
                f"Installed latchkey version {installed} is older than the required minimum {minimum}; "
                f"upgrade the binary at {self.latchkey_binary}."
            )

    def _spawn_gateway(
        self,
        concurrency_group: ConcurrencyGroup,
        plugin_dir: Path,
        # When set, bind the gateway to this exact port instead of allocating a
        # fresh one -- used when respawning a crashed gateway so its port (and
        # thus every agent reverse tunnel plus the published ``gateway_port``) is
        # preserved across the restart.
        preferred_port: int | None,
    ) -> tuple[int, RunningProcess]:
        """Spawn a fresh ``latchkey gateway`` and return its listen port + :class:`RunningProcess`.

        Materializes the deny-all default permissions file, derives the
        gateway password (so the agent-side password matches), and only
        then spawns. Does not mutate ``_info`` or persist the info -- the
        caller is responsible for committing both under the lock.
        """
        if shutil.which(self.latchkey_binary) is None and not Path(self.latchkey_binary).is_file():
            raise LatchkeyBinaryNotFoundError(f"Latchkey binary not found: {self.latchkey_binary}")

        self.prepare_gateway_directory()

        # Reuse the previously-bound port when respawning a dead gateway; otherwise
        # allocate a fresh free port for the first spawn.
        port = preferred_port if preferred_port is not None else allocate_free_port(self.listen_host)
        env = self.build_gateway_environment(port)
        output_tail = GatewayOutputTail()

        with log_span(
            "Starting shared Latchkey gateway on {}:{}",
            self.listen_host,
            port,
        ):
            try:
                process = concurrency_group.run_process_in_background(
                    command=[self.latchkey_binary, "gateway", "--max-body-size", str(GATEWAY_MAX_BODY_SIZE_BYTES)],
                    env=env,
                    on_output=output_tail.on_output,
                    # The supervisor's own gateway health check owns respawning a dead
                    # gateway, so this is not a group-checked strand: were it checked, a
                    # mid-session crash (non-zero exit) would make every subsequent
                    # concurrency-group call -- including the ``run_process_in_background``
                    # of the respawn itself -- raise on the failed strand, blocking the
                    # very restart we want.
                    is_checked_by_group=False,
                )
            except (ConcurrencyExceptionGroup, OSError) as e:
                raise LatchkeyError(f"Failed to spawn shared Latchkey gateway: {e}") from e
            spawned_at = time.monotonic()

            # Block until the freshly-spawned subprocess actually binds
            # its port. Returning earlier would let a caller use the
            # gateway's URL before the gateway is actually accepting
            # connections. If the gateway never comes up we terminate
            # it so the caller doesn't end up with a half-started
            # subprocess they don't know about.
            if not wait_for_port_listening(self.listen_host, port, timeout=_GATEWAY_BIND_TIMEOUT_SECONDS):
                raise _terminate_and_diagnose_unbound_gateway(
                    process=process,
                    output_tail=output_tail,
                    host=self.listen_host,
                    port=port,
                    is_reused_port=preferred_port is not None,
                    redacted_values=secrets_in_gateway_environment(env),
                    events_log_path=forward_events_log_path(plugin_dir),
                )
            logger.info(
                "Latchkey gateway bound {}:{} {:.2f}s after spawning",
                self.listen_host,
                port,
                time.monotonic() - spawned_at,
            )

        return port, process

    def _ensure_browser_once(self, plugin_dir: Path) -> None:
        """Spawn ``latchkey ensure-browser`` the first time we're asked to, per Latchkey lifetime.

        ``ensure-browser`` discovers or downloads a Playwright-compatible
        browser into the shared latchkey directory. It only needs to succeed
        once per machine, but re-running it is a cheap no-op. We call it
        once per minds session at the point we know latchkey is actually
        being used (i.e. right before spawning the gateway), fire and
        forget. Failures here are logged but must not prevent gateway spawn.
        """
        with self._lock:
            if self._has_ensured_browser:
                return
            self._has_ensured_browser = True
        log_path = ensure_browser_log_path(plugin_dir)
        try:
            pid = spawn_latchkey_ensure_browser(
                latchkey_binary=self.latchkey_binary,
                log_path=log_path,
                latchkey_directory=self.latchkey_directory,
                encryption_key=self._load_encryption_key(),
            )
        except OSError as e:
            logger.warning("Failed to spawn ``latchkey ensure-browser``: {}", e)
            return
        logger.info("Spawned ``latchkey ensure-browser`` (pid={}, log={})", pid, log_path)
