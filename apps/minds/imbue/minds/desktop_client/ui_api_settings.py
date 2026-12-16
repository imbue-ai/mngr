"""/ui/api routes owned by tranche T2 (Settings / Accounts / AI keys).

JSON twins of the data that used to be server-rendered into the Settings,
Accounts, and AI-keys pages, plus the settings writes the SPA performs
directly. Mutating flows the legacy POST routes already implement (permission
revokes, connector add/disconnect, trim, logout) are reused by the SPA as-is
and stay in ``app.py``. An account's master password has routes of its own
(``ui_api_master_password``).

The account-keyed settings (quiet hours, the auto-update toggle and its
one-time offer's answer, the master notifications toggle) are edited through
one route pair, ``GET``/``PUT /ui/api/settings/<account_id>`` (spec section
7.3). Each account id reads and writes its own replica of the synced
``settings`` document (phase 3A of ``specs/user-profile-state/spec.md``);
the PUT marks the replica dirty and kicks the sync scheduler, whose next
pass pushes it. The overview takes the window's account as a query
parameter, so the page and the per-account record can never disagree.

The error-reporting and notification-style writes are consent-adjacent
records, so each carries the optimistic-concurrency contract:
``GET /ui/api/settings`` returns a per-record ``version`` derived from that
record's stored values, and the write requires that version in ``If-Match``
(412 on mismatch, 428 when absent) so a stale window can never silently
clobber a newer change. The account-keyed PUT is partial and unguarded, like
the plain-preference writes it replaces: each field is independent, so the
last write to a field is simply the newest choice.
"""

import hashlib
import json
import sys
from typing import Callable
from typing import Final
from typing import TypeVar

from flask import Blueprint
from flask import Flask
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.account_settings_store import SETTINGS_UNREADABLE_SENTENCE
from imbue.minds.desktop_client.ai_keys import resolve_workspace_account
from imbue.minds.desktop_client.backup_trim import BackupTrimStatus
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.minds_config import AutoUpdatePromptDecision
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import NotificationStyle
from imbue.minds.desktop_client.notification import NotificationRequest
from imbue.minds.desktop_client.settings.resolve import SettingsResolutionContext
from imbue.minds.desktop_client.settings.resolve import resolve_allow_agent_command_execution
from imbue.minds.desktop_client.settings.resolve import resolve_auto_update_prompt_decision
from imbue.minds.desktop_client.settings.resolve import resolve_auto_update_workspaces
from imbue.minds.desktop_client.settings.resolve import resolve_notification_style
from imbue.minds.desktop_client.settings.resolve import resolve_notifications_enabled
from imbue.minds.desktop_client.settings.resolve import resolve_report_unexpected_errors
from imbue.minds.desktop_client.settings.resolve import resolve_sign_in_browser
from imbue.minds.desktop_client.settings.resolve import resolve_update_window
from imbue.minds.desktop_client.settings.storage import load_settings_context
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_account_scope import is_valid_account_id
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import UiAccountSettings
from imbue.minds.desktop_client.ui_models import UiAccountSettingsWrite
from imbue.minds.desktop_client.update_status import EMPTY_UPDATE_WINDOW_MESSAGE
from imbue.minds.errors import MindsConfigError
from imbue.minds.errors import SettingValueError
from imbue.minds.errors import SettingsRecordTooNewError
from imbue.minds.utils.sentry.core import latchkey_forward_sentry_consent_path
from imbue.minds.utils.sentry.core import resolve_anonymous_user_id
from imbue.minds.utils.sentry.core import write_latchkey_forward_sentry_consent
from imbue.minds.utils.sentry.frontend import resolve_frontend_sentry_config
from imbue.mngr_latchkey.core import BROWSER_STATE_FILENAME
from imbue.mngr_latchkey.core import LatchkeyErrorCode
from imbue.mngr_latchkey.core import is_chrome_profile_missing_failure

_WriteT = TypeVar("_WriteT", bound=FrozenModel)


class UiNotificationPrefs(FrozenModel):
    """The notification-prefs record on the settings overview.

    ``is_enabled`` is the account-keyed master toggle, written through the
    account-settings PUT; it rides here so one read serves the panel. The
    ``version`` guards only the install-keyed style write.
    """

    is_enabled: bool = Field(description="Master notifications toggle (gates every OS nudge the app sends)")
    style: NotificationStyle = Field(description="Delivery style for every feed entry")
    version: str = Field(description="If-Match version for the notification-style write")


class UiNotificationStyleWrite(FrozenModel):
    """Body of the notification-style write; the master toggle goes through the account-settings PUT."""

    style: NotificationStyle = Field(description="New delivery style")


class UiTestNotificationResult(FrozenModel):
    """Answer to the test-notification push."""

    is_electron: bool = Field(
        description="Whether the app is running inside the desktop shell, the only place a banner can reach the OS"
    )


class UiSignInBrowserOption(FrozenModel):
    """One browser provider sign-ins can open in."""

    browser_id: str = Field(description="The id the setting stores")
    label: str = Field(description="The browser's name")


class UiSettingsOverview(FrozenModel):
    """Everything the SPA settings page renders, in one response.

    Deliberately carries no permissions. Credentials and grants belong to one
    machine each, so they are shown and managed on that machine's Permissions
    tab; an app-level view of them would have to speak for every machine at
    once, which stopped being a true thing to say when each machine started
    keeping its own.
    """

    report_unexpected_errors: bool = Field(description="The per-machine error-reporting opt-out state")
    version: str = Field(description="If-Match version for the error-reporting write")
    notification_prefs: UiNotificationPrefs = Field(
        description="Notification preferences, carrying their own If-Match version"
    )
    update_window_start_hour: int = Field(description="Local hour scheduled machine updates may start running at")
    update_window_end_hour: int = Field(description="Local hour scheduled machine updates stop running at")
    is_auto_update_enabled: bool = Field(
        default=False,
        description="Whether Imbue Studio arms the update of every behind workspace without its own setting",
    )
    auto_update_prompt_decision: AutoUpdatePromptDecision | None = Field(
        default=None, description="How the one-time auto-update offer was answered; None while it never was"
    )
    sign_in_browsers: tuple[UiSignInBrowserOption, ...] = Field(
        default=(), description="The installed browsers provider sign-ins can open in"
    )
    sign_in_browser_id: str | None = Field(
        default=None, description="The browser provider sign-ins open in; None for the default browser"
    )
    allow_agent_command_execution: bool = Field(
        default=False,
        description="Whether an approved workspace's agents may run commands on this device (the master switch)",
    )
    remote_execution_version: str = Field(
        default="", description="If-Match version for the remote-execution switch write"
    )


class UiBrowserImportStatus(FrozenModel):
    """Where the one-time Chrome sign-in import offer stands."""

    is_offered: bool = Field(description="Whether the permission dialog has already made the one-time offer")
    is_available: bool = Field(description="Whether this desktop has a latchkey to import into at all")


class UiBrowserImportResult(FrozenModel):
    """Outcome of one ``latchkey auth import-chrome`` run."""

    is_success: bool = Field(description="Whether the import completed")
    message: str = Field(default="", description="What the user is told about a failed import; empty on success")
    detail: str = Field(description="Why the import did not happen, in latchkey's words; empty on success")
    error_code: LatchkeyErrorCode | None = Field(
        default=None,
        description="Latchkey's code for the failure when it gave one this package knows; None otherwise",
    )
    is_full_disk_access_needed: bool = Field(
        default=False,
        description=(
            "Whether the fix is granting the app Full Disk Access: the Chrome profile could not be read "
            "and this desktop is a Mac, where that is what denies every application a look at Chrome's data"
        ),
    )
    is_chrome_missing: bool = Field(
        default=False,
        description=(
            "Whether the import failed because this computer has no Chrome profile to import from "
            "(Chrome is not installed, or has no default profile), so running it again cannot help"
        ),
    )


def is_full_disk_access_needed(error_code: LatchkeyErrorCode | None, platform: str) -> bool:
    """Whether a failed import is the macOS Full Disk Access case.

    Latchkey reports an unreadable Chrome profile with the same code on every
    platform (a plain file-permission problem gets it on Linux), but only on
    macOS is the remedy the Full Disk Access list. ``platform`` is
    ``sys.platform`` of this desktop, the one latchkey ran on.
    """
    return error_code is LatchkeyErrorCode.CHROME_PROFILE_NOT_READABLE and platform == "darwin"


class UiErrorReportingWrite(FrozenModel):
    """Body of the error-reporting opt-out write."""

    report_unexpected_errors: bool = Field(description="New value for the per-machine flag")


class UiRemoteExecutionWrite(FrozenModel):
    """Body of the remote-execution switch write."""

    allow_agent_command_execution: bool = Field(
        description="Whether an approved workspace's agents may run commands on this device"
    )


class UiSignInBrowserWrite(FrozenModel):
    """Body of the sign-in browser write."""

    browser_id: str | None = Field(description="An installed browser's id, or None for the default browser")


class UiTrimStatus(FrozenModel):
    """Backup-trim progress for one account."""

    is_running: bool = Field(description="Whether the trim is still going")
    detail: str = Field(description="Human-readable progress / outcome line")
    error_detail: str = Field(description="What went wrong, for See details, when the trim could not finish")


class UiAccountPlanContext(FrozenModel):
    """What this computer adds to an account's plan section, which the page builds from the connector's answers."""

    trim_status: UiTrimStatus | None = Field(description="Trim progress when a trim ran or is running")
    privacy_policy_url: str = Field(
        description="The tier's privacy-policy page (for the plan selector's Learn-more link); '' when unknown"
    )


class UiAccountIdentity(FrozenModel):
    """An account's name and picture as its session holds them once an identity refresh is done."""

    display_name: str = Field(description="The account's display name; empty when it has none")
    profile_picture_url: str = Field(description="Public URL of the account's profile picture; empty when it has none")


class UiAiKeysContext(FrozenModel):
    """Context for the workspace AI-key mint page."""

    workspace_id: str = Field(description="The workspace coordinate the mint page was opened with")
    workspace_display_name: str = Field(description="Display name of the workspace")
    account_id: str = Field(description="The billed account's user id, which the key is created under; '' when none")
    account_email: str = Field(description="The billed account's email")
    error_message: str = Field(description="Non-empty when minting is impossible; explains why")


def _json_response(payload: FrozenModel, status_code: int = 200) -> Response:
    return Response(payload.model_dump_json(), status=status_code, mimetype="application/json")


_CHROME_NOT_FOUND_SENTENCE: Final[str] = "Imbue Studio couldn't find Google Chrome's cookies on this computer."
_CHROME_IMPORT_FAILED_SENTENCE: Final[str] = (
    "Imbue Studio couldn't import your Chrome cookies. Try again. If this persists, report a bug."
)


def _error_response(message: str, status_code: int) -> Response:
    return Response(json.dumps({"error": message}), status=status_code, mimetype="application/json")


def _refusal_response(message: str, reason: str, status_code: int = 400, detail: str = "") -> Response:
    """A refusal whose sentence is fit to show as it is; ``reason`` tells the settings page which one it is."""
    payload = {"error": message, "reason": reason}
    if detail:
        payload["detail"] = detail
    return Response(json.dumps(payload), status=status_code, mimetype="application/json")


def _unauthenticated_response() -> Response:
    return _error_response("Not authenticated", 401)


def _compute_one_value_version(key: str, value: bool | str) -> str:
    """The If-Match version of a one-value record: a hash of its stored value under its key."""
    canonical = json.dumps({key: value}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def compute_error_reporting_version(report_unexpected_errors: bool) -> str:
    """The If-Match version of the error-reporting record: a hash of its stored value.

    A write started from state A only succeeds while the stored state still
    equals A -- exactly the staleness contract optimistic concurrency needs
    for a record this small.
    """
    return _compute_one_value_version("report_unexpected_errors", report_unexpected_errors)


def compute_remote_execution_version(allow_agent_command_execution: bool) -> str:
    """The If-Match version of the remote-execution switch: a hash of its stored value.

    Its own record, like the other two, so a write to it never 412s a page
    that only touched error reporting or notifications.
    """
    return _compute_one_value_version("allow_agent_command_execution", allow_agent_command_execution)


def compute_notification_style_version(style: str) -> str:
    """The If-Match version of the notification-style record: a hash of its stored value.

    A per-record version (rather than folding the style into the
    error-reporting version) keeps each record's writes from 412-ing pages
    that only touched the other record.
    """
    return _compute_one_value_version("style", style)


def _current_notification_prefs(context: SettingsResolutionContext) -> UiNotificationPrefs:
    """The notification-prefs record (defaults when no MindsConfig is wired)."""
    style = resolve_notification_style(context)
    return UiNotificationPrefs(
        is_enabled=resolve_notifications_enabled(context),
        style=style,
        version=compute_notification_style_version(style),
    )


def _handle_settings_overview() -> Response:
    """GET /ui/api/settings?account=<id>: the app-level settings page's full data payload.

    Every declared setting's value comes through the resolution path, with the
    account-keyed ones resolved for the window's account (the ``account``
    query parameter; the device's when absent), so this page and the
    per-account record can never disagree.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    account_id = request.args.get("account", LOCAL_PROFILE_USER_ID)
    if not is_valid_account_id(account_id):
        return _error_response("The account parameter must name an account id", 400)
    context = load_settings_context(get_state().minds_config, get_state().account_settings_store, account_id)
    report_unexpected_errors = resolve_report_unexpected_errors(context)
    update_window = resolve_update_window(context)
    browsers = get_state().sign_in_browsers.list_browsers()
    stored_browser_id = resolve_sign_in_browser(context)
    allow_agent_command_execution = resolve_allow_agent_command_execution(context)
    overview = UiSettingsOverview(
        report_unexpected_errors=report_unexpected_errors,
        version=compute_error_reporting_version(report_unexpected_errors),
        notification_prefs=_current_notification_prefs(context),
        update_window_start_hour=update_window[0],
        update_window_end_hour=update_window[1],
        is_auto_update_enabled=resolve_auto_update_workspaces(context),
        auto_update_prompt_decision=resolve_auto_update_prompt_decision(context),
        sign_in_browsers=tuple(
            UiSignInBrowserOption(browser_id=browser.browser_id, label=browser.label) for browser in browsers
        ),
        # A chosen browser that has since been removed reads as the default, which is what opens.
        sign_in_browser_id=(
            stored_browser_id if any(browser.browser_id == stored_browser_id for browser in browsers) else None
        ),
        allow_agent_command_execution=allow_agent_command_execution,
        remote_execution_version=compute_remote_execution_version(allow_agent_command_execution),
    )
    return _json_response(overview)


def _handle_if_match_write(
    minds_config: MindsConfig,
    write_model_type: type[_WriteT],
    apply_versioned_write: Callable[[MindsConfig, _WriteT, str], str | None],
) -> Response:
    """Shared If-Match-guarded settings write: parse the body, compare-and-swap, respond.

    ``apply_versioned_write`` performs the version check AND the persistence (plus any
    side effects) atomically -- under one MindsConfig lock hold, not two separate calls --
    and returns the record's new version, or None on a version mismatch. Shared across
    every settings record Imbue Studio owns so each one doesn't reimplement the same
    parse/validate/If-Match/compare-and-swap skeleton.
    """
    write = _read_json_write(write_model_type)
    if isinstance(write, Response):
        return write
    provided_version = request.headers.get("If-Match")
    if provided_version is None:
        return _error_response("If-Match header is required for this write", 428)
    new_version = apply_versioned_write(minds_config, write, provided_version)
    if new_version is None:
        return _error_response("The setting changed since this page loaded", 412)
    return Response(json.dumps({"version": new_version}), mimetype="application/json")


def _apply_error_reporting_write(
    minds_config: MindsConfig, write: UiErrorReportingWrite, expected_version: str
) -> str | None:
    # Compare-and-swap under one MindsConfig lock hold: checking the version and applying
    # the write as two separate locked calls would let a concurrent writer starting from
    # the same version slip in between them and silently clobber this write with no
    # conflict reported to either side.
    new_version = minds_config.set_report_unexpected_errors_if_version_matches(
        expected_version=expected_version,
        compute_version=compute_error_reporting_version,
        enabled=write.report_unexpected_errors,
    )
    if new_version is None:
        return None
    # Mirror the change into the ``mngr latchkey forward`` child's
    # live consent file (read per event) so the opt-out takes effect without
    # an app restart, exactly as the legacy /_chrome/error-reporting write did.
    write_latchkey_forward_sentry_consent(
        latchkey_forward_sentry_consent_path(minds_config.data_dir),
        is_error_reporting_enabled=write.report_unexpected_errors,
    )
    return new_version


def _handle_error_reporting_read() -> Response:
    """GET /ui/api/error-reporting: whether the page may report an error now, and where its reports go.

    The page asks before each report it makes, so a change of the setting
    holds in every open window at that window's next report.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    config = resolve_frontend_sentry_config(
        is_error_reporting_enabled=minds_config.get_report_unexpected_errors(),
        anonymous_user_id=resolve_anonymous_user_id(minds_config.data_dir),
    )
    response = _json_response(config)
    response.headers["Cache-Control"] = "no-store"
    return response


def _handle_error_reporting_write() -> Response:
    """POST /ui/api/settings/error-reporting: If-Match-guarded opt-out write."""
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    return _handle_if_match_write(
        minds_config=minds_config,
        write_model_type=UiErrorReportingWrite,
        apply_versioned_write=_apply_error_reporting_write,
    )


def _apply_remote_execution_write(
    minds_config: MindsConfig, write: UiRemoteExecutionWrite, expected_version: str
) -> str | None:
    new_version = minds_config.set_allow_agent_command_execution_if_version_matches(
        expected_version=expected_version,
        compute_version=compute_remote_execution_version,
        enabled=write.allow_agent_command_execution,
    )
    if new_version is not None:
        logger.info(
            "Agents may {} run commands on this device",
            "now" if write.allow_agent_command_execution else "no longer",
        )
    return new_version


def _handle_remote_execution_write() -> Response:
    """POST /ui/api/settings/remote-execution: If-Match-guarded write of the master switch."""
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    return _handle_if_match_write(
        minds_config=minds_config,
        write_model_type=UiRemoteExecutionWrite,
        apply_versioned_write=_apply_remote_execution_write,
    )


def _apply_notification_style_write(
    minds_config: MindsConfig, write: UiNotificationStyleWrite, expected_version: str
) -> str | None:
    # Compare-and-swap under one MindsConfig lock hold, same rationale as
    # _apply_error_reporting_write above: the version check and the write must not be two
    # separate locked calls, or a concurrent writer starting from the same version could
    # slip in between them and silently clobber this write.
    return minds_config.set_notification_style_if_version_matches(
        expected_version=expected_version,
        compute_version=compute_notification_style_version,
        style=write.style,
    )


def _handle_notification_style_write() -> Response:
    """POST /ui/api/settings/notifications: If-Match-guarded notification-style write.

    The master toggle is account-keyed and goes through the account-settings
    PUT; this writes the install-keyed delivery style alone.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    return _handle_if_match_write(
        minds_config=minds_config,
        write_model_type=UiNotificationStyleWrite,
        apply_versioned_write=_apply_notification_style_write,
    )


def _handle_test_notification() -> Response:
    """POST /ui/api/settings/notifications/test: push one banner through the real OS path.

    Deliberately ignores the stored preferences: the button exists to find
    out whether banners reach the OS at all, which is the question the
    reader has when a preference looks right and nothing appears.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    dispatcher = get_state().notification_dispatcher
    if dispatcher is None:
        return _error_response("Notification dispatch is not configured", 503)
    dispatcher.dispatch(
        NotificationRequest(
            title="Imbue Studio",
            subtitle="Test notification",
            body="System notifications are reaching you.",
        )
    )
    return _json_response(UiTestNotificationResult(is_electron=dispatcher.is_electron))


def _has_completed_a_browser_sign_in(access: LatchkeyAccess) -> bool:
    """Whether this computer's latchkey holds a browser session from a completed sign-in.

    Latchkey writes the browser state only at the end of a completed,
    non-ephemeral browser sign-in (or of the import itself), and every machine
    store reaches the desktop's copy through a symlink, so the one file says
    whether the user has already logged in through the browser here.
    """
    return (access.latchkey.latchkey_directory / BROWSER_STATE_FILENAME).is_file()


def _browser_import_status() -> UiBrowserImportStatus:
    """The offer's standing, settling it from the browser state when nothing has recorded it yet.

    A user who has already signed in through the browser has already paid the
    login the offer exists to skip, so the offer is recorded as made the first
    time it is asked about, and the import stays reachable from Settings. Done
    here rather than at startup so an install that has never been asked stays
    untouched, and recorded rather than re-derived so the answer holds still
    even if the state file later goes away.
    """
    minds_config = get_state().minds_config
    access = get_state().latchkey_access
    if minds_config is None:
        is_offered = True
    else:
        is_offered = minds_config.get_is_browser_import_offered()
        if not is_offered and access is not None and _has_completed_a_browser_sign_in(access):
            minds_config.set_is_browser_import_offered(True)
            is_offered = True
    return UiBrowserImportStatus(is_offered=is_offered, is_available=access is not None)


def _handle_browser_import_status() -> Response:
    """GET /ui/api/settings/browser-import: whether the one-time offer is still due, and whether an import can run.

    Without settings storage there is nowhere to remember an offer, so it reads
    as already made rather than being repeated on every Approve.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    return _json_response(_browser_import_status())


def _handle_browser_import_offered() -> Response:
    """POST /ui/api/settings/browser-import/offered: record that the one-time offer has been shown.

    Shown is what counts, whatever the answer was: the offer is made once, and a
    user who waved it away is not asked again on their next Approve. The import
    stays reachable from Settings.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    minds_config = get_state().minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    minds_config.set_is_browser_import_offered(True)
    return _json_response(_browser_import_status())


def _handle_browser_import_run() -> Response:
    """POST /ui/api/settings/browser-import: import the user's Chrome cookies and site logins into latchkey.

    Blocks for the whole run (tens of seconds), like the browser sign-in an
    Approve runs: the caller shows a spinner and reads the outcome from the
    body. A failed import answers 200 with ``is_success`` false, the sentence
    to show, and latchkey's reason, so the dialog can say why and go on to the
    sign-in; when latchkey coded the failure, ``error_code`` carries it, and
    ``is_full_disk_access_needed`` says whether this desktop's platform makes
    the Full Disk Access list the fix, so the client can say what to do rather
    than quote the reason. ``is_chrome_missing`` marks a computer with no Chrome
    profile to import from, where running the import again cannot help, so the
    client leaves out its retry and Report a bug. Also counts as the offer
    having been made, since running it is one way of answering it.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    access = get_state().latchkey_access
    if access is None:
        return _error_response("Browser cookies are not configured on this desktop", 503)
    minds_config = get_state().minds_config
    if minds_config is not None:
        minds_config.set_is_browser_import_offered(True)
    outcome = access.latchkey.import_chrome_browser_state()
    is_chrome_missing = not outcome.is_success and is_chrome_profile_missing_failure(outcome.detail)
    if outcome.is_success:
        message = ""
    elif is_chrome_missing:
        message = _CHROME_NOT_FOUND_SENTENCE
    else:
        message = _CHROME_IMPORT_FAILED_SENTENCE
    return _json_response(
        UiBrowserImportResult(
            is_success=outcome.is_success,
            message=message,
            detail=outcome.detail,
            error_code=outcome.error_code,
            is_full_disk_access_needed=is_full_disk_access_needed(outcome.error_code, sys.platform),
            is_chrome_missing=is_chrome_missing,
        )
    )


def _empty_update_window_response() -> Response:
    return _refusal_response(EMPTY_UPDATE_WINDOW_MESSAGE, "EMPTY_WINDOW")


def _resolved_account_settings(account_id: str) -> UiAccountSettings:
    """The account's record as the routes serve it, through the resolution path."""
    context = load_settings_context(get_state().minds_config, get_state().account_settings_store, account_id)
    update_window = resolve_update_window(context)
    return UiAccountSettings(
        settings_format=context.account.settings_format,
        update_window_start_hour=update_window[0],
        update_window_end_hour=update_window[1],
        auto_update_workspaces=resolve_auto_update_workspaces(context),
        auto_update_prompt_decision=resolve_auto_update_prompt_decision(context),
        notifications_enabled=resolve_notifications_enabled(context),
    )


def _handle_account_settings(account_id: str) -> Response:
    """GET/PUT /ui/api/settings/<account_id>: the account's settings record (spec section 7.3).

    Each account id reads and writes its own replica of the synced ``settings``
    document; the PUT marks it dirty and kicks the sync scheduler, whose next
    pass pushes it. The PUT is partial (any subset of the record's fields) and
    unguarded, like the plain-preference writes it replaced: each field is
    independent, so the last write to a field is simply the newest choice.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    if not is_valid_account_id(account_id):
        return _error_response("The path must name an account id", 400)
    if request.method != "PUT":
        return _json_response(_resolved_account_settings(account_id))
    settings_store = get_state().account_settings_store
    if settings_store is None:
        return _error_response("Settings storage is not configured", 503)
    write = _read_json_write(UiAccountSettingsWrite)
    if isinstance(write, Response):
        return write
    if (write.update_window_start_hour is None) != (write.update_window_end_hour is None):
        return _error_response("Quiet hours need both a start and an end hour", 400)
    if write.update_window_start_hour is not None and write.update_window_start_hour == write.update_window_end_hour:
        return _empty_update_window_response()
    try:
        # Only the explicitly-sent fields land: a key never chosen stays
        # absent from the record, which is what "never chosen" means to it.
        settings_store.apply_settings_values(account_id, write.model_dump(mode="json", exclude_none=True))
    except SettingsRecordTooNewError as e:
        return _refusal_response(
            str(e),
            "SETTINGS_TOO_NEW",
            status_code=409,
            detail=f"The stored settings record is format {settings_store.get_stored_settings_format(account_id)}.",
        )
    except SettingValueError as e:
        logger.warning("Refused a settings change onto a record that would not read: {}", e)
        return _refusal_response(
            SETTINGS_UNREADABLE_SENTENCE,
            "SETTINGS_UNREADABLE",
            status_code=409,
        )
    except OSError as e:
        logger.warning("Could not save the account's settings: {}", e)
        return _error_response(f"Could not save your settings: {e}", 500)
    sync_scheduler = get_state().sync_scheduler
    if sync_scheduler is not None:
        sync_scheduler.kick()
    # Every armed workspace's file carries the window, and the updates frame
    # carries the auto-update fields; the sweep rewrites both.
    if write.update_window_start_hour is not None or write.auto_update_workspaces is not None:
        apply_account_settings_change_side_effects()
    return _json_response(_resolved_account_settings(account_id))


def apply_account_settings_change_side_effects(app: Flask | None = None) -> None:
    """Re-resolve every surface an account-settings change moves: the armed windows and the updates frame.

    Called by the PUT (in request context) and, with the app passed
    explicitly, by the sync scheduler when a pull lands another device's
    change.
    """
    state = get_state(app)
    if state.workspace_update_service is not None:
        state.workspace_update_service.detector.request_pass()
    if state.ui_publisher is not None:
        state.ui_publisher.notify_change()


def _read_json_write(model: type[_WriteT]) -> _WriteT | Response:
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return _error_response("Invalid JSON body", 400)
    try:
        return model.model_validate(body)
    except ValidationError as e:
        logger.debug("Rejected a malformed {} body: {}", model.__name__, e)
        return _error_response("Invalid JSON body", 400)


def _handle_sign_in_browser_write() -> Response:
    """POST /ui/api/settings/sign-in-browser: choose the browser provider sign-ins open in."""
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    state = get_state()
    minds_config = state.minds_config
    if minds_config is None:
        return _error_response("Settings storage is not configured", 503)
    write = _read_json_write(UiSignInBrowserWrite)
    if isinstance(write, Response):
        return write
    if write.browser_id is not None and all(
        browser.browser_id != write.browser_id for browser in state.sign_in_browsers.list_browsers()
    ):
        return _refusal_response("That browser isn't installed any more. Pick another.", "BROWSER_NOT_INSTALLED")
    try:
        minds_config.set_sign_in_browser_id(write.browser_id)
    except (MindsConfigError, OSError) as e:
        logger.warning("Could not save the sign-in browser: {}", e)
        return _error_response(f"Could not save the sign-in browser: {e}", 500)
    return _json_response(write)


def _trim_status_payload(trim_status: BackupTrimStatus | None) -> UiTrimStatus | None:
    if trim_status is None:
        return None
    return UiTrimStatus(
        is_running=trim_status.is_running, detail=trim_status.detail, error_detail=trim_status.error_detail
    )


def _privacy_policy_url() -> str:
    """The tier's privacy-policy page, served by the connector's accounts surface.

    Prefers the dedicated accounts origin (production: accounts.imbue.com)
    and falls back to the connector host, mirroring how the login page is
    resolved. Empty when the app runs without a client env config.
    """
    client_env_config = get_state().client_env_config
    if client_env_config is None:
        return ""
    return client_env_config.accounts_origin_url() + "/privacy-policy"


def _handle_account_plan_context(user_id: str) -> Response:
    """GET /ui/api/accounts/<user_id>/plan-context: what this computer adds to an account's plan section.

    The page reads the plan and its usage from the connector itself; how a
    backup trim for the account stands, and where the tier's privacy policy
    is, are this app's to say.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    trim_status = get_state().backup_trim_manager.get_status(user_id)
    return _json_response(
        UiAccountPlanContext(
            trim_status=_trim_status_payload(trim_status),
            privacy_policy_url=_privacy_policy_url(),
        )
    )


def _handle_account_identity_refresh(user_id: str) -> Response:
    """POST /ui/api/accounts/<user_id>/identity/refresh: read a signed-in account's name and picture again.

    The page asks for this after it changes either at the connector, since
    the account's session holds what they were at sign-in. A changed identity
    reaches every window through the accounts frame.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    state = get_state()
    session_store = state.session_store
    imbue_cloud_cli = state.imbue_cloud_cli
    if session_store is None or imbue_cloud_cli is None:
        return _error_response("Imbue Cloud is not configured on this app", 503)
    email = session_store.get_account_email(user_id)
    if email is None and session_store.is_last_identity_read_failed:
        return _error_response("Couldn't check which accounts are signed in. Try again in a moment.", 503)
    if email is None:
        return _error_response("No signed-in account has that id", 404)
    try:
        refreshed = imbue_cloud_cli.auth_refresh_identity(email)
    except ImbueCloudCliError as e:
        logger.debug("Could not refresh the identity of account {}: {}", user_id[:8], e)
        return _error_response(str(e), 502)
    if refreshed.is_changed:
        session_store.invalidate_identity_cache()
        if state.ui_publisher is not None:
            state.ui_publisher.notify_change()
    return _json_response(
        UiAccountIdentity(
            display_name=refreshed.display_name or "",
            profile_picture_url=refreshed.profile_picture_url or "",
        )
    )


def _handle_ai_keys_context() -> Response:
    """GET /ui/api/ai-keys?workspace=<workspace_id>: context for the mint page.

    A machine's host id is also accepted as the coordinate while in-workspace
    deep links (written before workspace ids) transition.
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    workspace_coordinate = request.args.get("workspace", "").strip()
    if not workspace_coordinate:
        return _json_response(
            UiAiKeysContext(
                workspace_id="",
                workspace_display_name="",
                account_id="",
                account_email="",
                error_message=(
                    "This page needs to be opened from a workspace: use the Sign in with Imbue "
                    "option in the workspace's Claude sign-in dialog."
                ),
            )
        )
    sync_scheduler = get_state().sync_scheduler
    record_store = None if sync_scheduler is None else sync_scheduler.record_store
    resolved = resolve_workspace_account(workspace_coordinate, record_store, get_state().session_store)
    if resolved is None:
        return _json_response(
            UiAiKeysContext(
                workspace_id=workspace_coordinate,
                workspace_display_name="",
                account_id="",
                account_email="",
                error_message=(
                    "This workspace has no associated Imbue account. Associate an account on the "
                    "workspace's settings page, then come back here."
                ),
            )
        )
    return _json_response(
        UiAiKeysContext(
            workspace_id=resolved.workspace_id,
            workspace_display_name=resolved.workspace_display_name,
            account_id=resolved.user_id,
            account_email=resolved.account_email,
            error_message="",
        )
    )


def register_settings_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule("/api/settings", view_func=_handle_settings_overview)
    # Werkzeug ranks static segments over the <account_id> converter, so the
    # named sub-routes below stay reachable; no real account id collides with
    # them (SuperTokens ids are UUIDs, and the device's is "local").
    blueprint.add_url_rule("/api/settings/<account_id>", view_func=_handle_account_settings, methods=["GET", "PUT"])
    blueprint.add_url_rule("/api/error-reporting", view_func=_handle_error_reporting_read)
    blueprint.add_url_rule("/api/settings/error-reporting", view_func=_handle_error_reporting_write, methods=["POST"])
    blueprint.add_url_rule(
        "/api/settings/remote-execution", view_func=_handle_remote_execution_write, methods=["POST"]
    )
    blueprint.add_url_rule("/api/settings/notifications", view_func=_handle_notification_style_write, methods=["POST"])
    blueprint.add_url_rule("/api/settings/notifications/test", view_func=_handle_test_notification, methods=["POST"])
    blueprint.add_url_rule("/api/settings/sign-in-browser", view_func=_handle_sign_in_browser_write, methods=["POST"])
    blueprint.add_url_rule("/api/settings/browser-import", view_func=_handle_browser_import_status)
    blueprint.add_url_rule(
        "/api/settings/browser-import",
        view_func=_handle_browser_import_run,
        methods=["POST"],
        endpoint="browser_import_run",
    )
    blueprint.add_url_rule(
        "/api/settings/browser-import/offered", view_func=_handle_browser_import_offered, methods=["POST"]
    )
    blueprint.add_url_rule("/api/accounts/<user_id>/plan-context", view_func=_handle_account_plan_context)
    blueprint.add_url_rule(
        "/api/accounts/<user_id>/identity/refresh", view_func=_handle_account_identity_refresh, methods=["POST"]
    )
    blueprint.add_url_rule("/api/ai-keys", view_func=_handle_ai_keys_context)
