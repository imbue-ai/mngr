"""The session-authed `/ui` surface: SPA index + `/ui/api/*` + `/ui/ws`.

This is the SPA's private backend, distinct from the agent-facing `/api/v1`
surface (latchkey-gated at the gateway) which stays untouched. Everything
here authenticates with the same session cookie the rest of the desktop
client uses.

- ``GET /ui/`` serves the SPA index page: hashed asset tags read from the
  Vite manifest plus the inlined ``window.__MINDS_BOOTSTRAP__`` document (the
  same publisher-built snapshot a fresh WebSocket receives, so first paint
  needs zero extra round trips).
- ``GET /ui/ws`` runs the channel connection (auth first, then handshake --
  see ``ui_channel.py``).
- ``/ui/api/<area>`` routes are registered by the per-area modules; each page
  tranche owns exactly one module, so parallel work never collides here.
"""

import json
import os
import re
from pathlib import Path
from typing import Final

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger

from imbue.imbue_common.profiling import get_profiler
from imbue.minds.desktop_client.onboarding_progress import resolve_is_onboarding_complete
from imbue.minds.desktop_client.session_store import get_owning_account_id_for_workspace
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_account_scope import is_valid_account_id
from imbue.minds.desktop_client.ui_api_app_install import register_app_install_routes
from imbue.minds.desktop_client.ui_api_backups import register_backup_routes
from imbue.minds.desktop_client.ui_api_client_permissions import register_client_permission_routes
from imbue.minds.desktop_client.ui_api_create import register_create_routes
from imbue.minds.desktop_client.ui_api_device_grants import register_device_grant_routes
from imbue.minds.desktop_client.ui_api_device_resources import register_device_resource_routes
from imbue.minds.desktop_client.ui_api_folder_syncs import register_folder_sync_routes
from imbue.minds.desktop_client.ui_api_held_settings import register_held_settings_routes
from imbue.minds.desktop_client.ui_api_inbox import register_inbox_routes
from imbue.minds.desktop_client.ui_api_lifecycle import register_lifecycle_routes
from imbue.minds.desktop_client.ui_api_machine import register_machine_routes
from imbue.minds.desktop_client.ui_api_master_password import register_master_password_routes
from imbue.minds.desktop_client.ui_api_notifications import register_notification_routes
from imbue.minds.desktop_client.ui_api_onboarding import register_onboarding_routes
from imbue.minds.desktop_client.ui_api_options import register_options_routes
from imbue.minds.desktop_client.ui_api_passthrough import register_passthrough_routes
from imbue.minds.desktop_client.ui_api_profile import register_profile_routes
from imbue.minds.desktop_client.ui_api_provider_relay import register_provider_relay_routes
from imbue.minds.desktop_client.ui_api_requests import register_request_routes
from imbue.minds.desktop_client.ui_api_settings import register_settings_routes
from imbue.minds.desktop_client.ui_api_shared_with_me import register_shared_with_me_routes
from imbue.minds.desktop_client.ui_api_updates import register_update_routes
from imbue.minds.desktop_client.ui_api_windows import register_window_routes
from imbue.minds.desktop_client.ui_api_windows import resolve_request_account_id
from imbue.minds.desktop_client.ui_api_workspace_assets import register_workspace_asset_routes
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_channel import run_ui_websocket_connection
from imbue.minds.desktop_client.ui_models import UI_SCHEMA_VERSION
from imbue.minds.desktop_client.ui_models import UiBootstrap
from imbue.minds.desktop_client.ui_models import UiBootstrapSeed
from imbue.minds.desktop_client.ui_models import UiClientStateMessage
from imbue.minds.desktop_client.ui_models import UiProfilingBootstrap
from imbue.minds.desktop_client.ui_models import UiWindowKind
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.errors import MindError
from imbue.minds.errors import MindsConfigError
from imbue.minds.utils.sentry.core import resolve_anonymous_user_id
from imbue.minds.utils.sentry.frontend import frontend_sentry_browser_payload

_STATIC_UI_DIRECTORY: Path = Path(__file__).resolve().parent / "static" / "ui"
_VITE_MANIFEST_PATH: Path = _STATIC_UI_DIRECTORY / ".vite" / "manifest.json"

# Test/tooling override for the Vite manifest location (e.g. the visual-diff
# harness serving a scratch build); production always uses the packaged path.
_MANIFEST_PATH_ENV_VAR: str = "MINDS_UI_MANIFEST_PATH"


def _resolve_vite_manifest_path() -> Path:
    override = os.getenv(_MANIFEST_PATH_ENV_VAR)
    return Path(override) if override else _VITE_MANIFEST_PATH


_FRONTEND_NOT_BUILT_HTML: str = (
    "<html><body><p>Frontend not built. Run <code>pnpm install &amp;&amp; pnpm generate &amp;&amp; "
    "pnpm build</code> in <code>apps/minds/frontend/</code>.</p></body></html>"
)


class UiPublisherMissingError(MindError, RuntimeError):
    """Raised when the /ui surface is served by an app missing its publisher wiring."""

    ...


def read_vite_entry_tags() -> str | None:
    """Build the script/link tags for the built bundle, or None when it is not built.

    Reads the Vite manifest fresh per request: the dev loop rebuilds into the
    same directory and a stale cached manifest would serve hashed names that
    no longer exist.
    """
    manifest_path = _resolve_vite_manifest_path()
    try:
        manifest_raw = manifest_path.read_text()
    except FileNotFoundError:
        # The expected "frontend not built" state; the caller serves the 503.
        return None
    except OSError as e:
        # The manifest exists but could not be read: a real failure that must
        # not be silently collapsed into the not-built page.
        logger.warning("Could not read the Vite manifest at {}: {}", manifest_path, e)
        return None
    try:
        manifest = json.loads(manifest_raw)
    except json.JSONDecodeError as e:
        logger.warning("Ignoring an unparseable Vite manifest at {}: {}", manifest_path, e)
        return None
    tags: list[str] = []
    for entry in manifest.values():
        if not entry.get("isEntry"):
            continue
        for css_file in entry.get("css", ()):
            tags.append(f'<link rel="stylesheet" href="/_static/ui/{css_file}">')
        tags.append(f'<script type="module" src="/_static/ui/{entry["file"]}"></script>')
    if not tags:
        return None
    return "\n    ".join(tags)


# Accent colors are plain hex everywhere in the palette; anything else in the
# query string is discarded rather than inlined into the page's CSS.
_HEX_COLOR_PATTERN: re.Pattern[str] = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _sanitize_accent(raw_accent: str | None) -> str:
    """The accent query param constrained to a hex color (it feeds a CSS custom property)."""
    if raw_accent is not None and _HEX_COLOR_PATTERN.match(raw_accent):
        return raw_accent
    return DEFAULT_WORKSPACE_COLOR


def _build_bootstrap_json() -> str:
    """The serialized ``window.__MINDS_BOOTSTRAP__`` document for the current request."""
    state = get_state()
    publisher = state.ui_publisher
    if publisher is None:
        # create_desktop_client always wires a publisher; reaching this means
        # the app was constructed some other way, which is a bug.
        raise UiPublisherMissingError("The UI publisher was never wired into the app state")
    user_agent = request.headers.get("user-agent", "")
    account_id = resolve_request_account_id(state, request.path, request.query_string.decode())
    seed = UiBootstrapSeed(
        accent=_sanitize_accent(request.args.get("accent")),
        is_mac="Macintosh" in user_agent or "Mac OS" in user_agent,
        # Imbue Studio always runs the forward proxy with TLS, so the scheme is https.
        mngr_forward_origin=f"https://localhost:{state.mngr_forward_port or 8421}",
        is_onboarding_complete=resolve_is_onboarding_complete(state.minds_config, state.backend_resolver),
        account_id=account_id,
        is_doorway_missing_from_build=state.is_doorway_missing_from_build,
    )
    bootstrap = UiBootstrap(
        seed=seed,
        schema_version=UI_SCHEMA_VERSION,
        snapshot=publisher.build_snapshot(account_id),
        profiling=UiProfilingBootstrap(is_enabled=get_profiler().is_enabled),
    )
    # "</" must not appear verbatim inside an inline <script> body: a name or
    # log line containing "</script>" would otherwise terminate the tag early.
    return bootstrap.model_dump_json().replace("</", "<\\/")


def _build_sentry_head_tags() -> str:
    """The browser Sentry bootstrap tags for the SPA index, or "" when reporting is off.

    Mirrors the old JinjaX ``Base`` layout: emitted only when the user's
    ``report_unexpected_errors`` setting is on and a real DSN is configured for
    the environment. The config rides as a JSON blob (not inline JS) that
    ``sentry_init.js`` reads; the bundle + init load synchronously in ``<head>``,
    before the SPA bundle, so early errors are captured.
    """
    minds_config = get_state().minds_config
    if minds_config is None:
        return ""
    is_error_reporting_enabled = minds_config.get_report_unexpected_errors()
    # Attach the install's stable anonymous user id (no PII) so browser events
    # count as the same install as the backend's in Sentry's per-issue user counts.
    anonymous_user_id = resolve_anonymous_user_id(minds_config.data_dir)
    sentry_payload = frontend_sentry_browser_payload(is_error_reporting_enabled, anonymous_user_id)
    if sentry_payload is None:
        return ""
    # "</" must not appear verbatim inside an inline <script> body (see the
    # bootstrap blob below for the same rule).
    payload_json = json.dumps(sentry_payload).replace("</", "<\\/")
    return (
        f'    <script type="application/json" id="minds-sentry-config">{payload_json}</script>\n'
        '    <script src="/_static/sentry.browser.min.js"></script>\n'
        '    <script src="/_static/sentry_init.js"></script>\n'
    )


# The endpoint-name prefix of every SPA page route (``create_desktop_client``
# registers each page path under it), so a hook can tell a page load from an action.
SPA_INDEX_ENDPOINT_PREFIX: Final[str] = "spa_index:"


def serve_spa_index(**_path_params: str) -> Response:
    """Serve the SPA index for any hub route.

    Registered both at ``/ui/`` and (by ``create_desktop_client``) at every
    page path the SPA router owns; the router reads the real
    ``location.pathname``, so the handler ignores path parameters. The embed
    contract is an ES module the workspace frame imports when it mounts
    (``WorkspaceFrame.loadEmbedContract``), so the page only preloads it.
    """
    if not is_ui_request_authenticated():
        return Response(status=302, headers={"Location": "/login"})
    entry_tags = read_vite_entry_tags()
    if entry_tags is None:
        return Response(_FRONTEND_NOT_BUILT_HTML, status=503, mimetype="text/html")
    html = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "    <title>Imbue Studio</title>\n"
        f"{_build_sentry_head_tags()}"
        f"    <script>window.__MINDS_BOOTSTRAP__ = {_build_bootstrap_json()};</script>\n"
        f"    {entry_tags}\n"
        "  </head>\n"
        '  <body><div id="app"></div></body>\n'
        "</html>\n"
    )
    return Response(html, mimetype="text/html")


def _handle_app_status() -> Response:
    """Startup probe for the Electron main process (and any headless caller).

    Auth-optional by design: the shell calls this before it knows whether a
    session exists. Unauthenticated callers learn only that they are not
    authenticated; workspace ids are disclosed only with a valid session.
    ``restorable_workspace_ids`` carries BOTH coordinates of each workspace
    (agent-keyed and host-keyed) because persisted window URLs are host-keyed
    while Imbue Studio records are agent-keyed, and the shell's restore filter does
    plain membership checks.
    """
    if not is_ui_request_authenticated():
        return Response(
            json.dumps({"is_authenticated": False, "restorable_workspace_ids": []}), mimetype="application/json"
        )
    state = get_state()
    restorable_ids = [str(agent_id) for agent_id in state.backend_resolver.list_restorable_workspace_ids()] + [
        str(host_id) for host_id in state.backend_resolver.list_restorable_workspace_host_ids()
    ]
    minds_config = state.minds_config
    needs_consent = minds_config is not None and not minds_config.get_error_reporting_consent_given()
    payload = {
        "is_authenticated": True,
        "restorable_workspace_ids": restorable_ids,
        "needs_error_reporting_consent": needs_consent,
        # The Electron startup router's inputs (decideStartupRoute): how many
        # workspaces exist, and whether the install is past the first-run
        # start flow.
        "workspace_count": len(state.backend_resolver.list_active_workspace_ids()),
        "is_onboarding_complete": resolve_is_onboarding_complete(minds_config, state.backend_resolver),
    }
    return Response(json.dumps(payload), mimetype="application/json")


def _record_recent_window_state(state: DesktopClientState, client_state: UiClientStateMessage) -> None:
    """Move the reporting main window's account, and the workspace it shows, to the front of the recent lists.

    A pulled-out window is a view of one window, not a place the reader went,
    so only main windows' reports count. The workspace counts only when it is
    the account's own (its association's, or the device's for one with no
    record): a window moving to another account reports the workspace it is
    leaving under the account it is going to, and that must not put one
    account's workspace among another's recents.
    """
    minds_config = state.minds_config
    if minds_config is None or client_state.account_id == "" or client_state.window_kind != UiWindowKind.MAIN:
        return
    if not is_valid_account_id(client_state.account_id):
        # The SPA only reports ids it validated, so this is a bug or a stray client, not a user's doing.
        logger.warning("Ignoring a window's report of an account id that is not one: {!r}", client_state.account_id)
        return
    workspace_id = client_state.workspace_agent_id or None
    if (
        workspace_id is not None
        and get_owning_account_id_for_workspace(session_store=state.session_store, workspace_any_id=workspace_id)
        != client_state.account_id
    ):
        workspace_id = None
    try:
        minds_config.note_window_shows(client_state.account_id, workspace_id)
    except MindsConfigError as e:
        logger.warning("Could not record the window's account in config.toml: {}", e)


def _handle_ui_websocket() -> Response:
    # Auth runs BEFORE the WebSocket handshake: rejection is a plain HTTP 401
    # on an intact connection (no socket hijack, no gateway suppression).
    if not is_ui_request_authenticated():
        return Response(json.dumps({"error": "authentication required"}), status=401, mimetype="application/json")
    state = get_state()
    publisher = state.ui_publisher
    if publisher is None:
        raise UiPublisherMissingError("The UI publisher was never wired into the app state")
    return run_ui_websocket_connection(
        broadcaster=state.ui_channel_broadcaster,
        # Passed as a callable: the connection derives the snapshot only after
        # registering with the broadcaster, so no concurrent publish is lost.
        build_snapshot_frames=publisher.build_snapshot_frames,
        on_client_state=lambda client_state: _record_recent_window_state(state, client_state),
    )


def create_ui_blueprint() -> Blueprint:
    """Assemble the `/ui` blueprint: index, channel, and the per-area route groups."""
    blueprint = Blueprint("ui", __name__, url_prefix="/ui")
    blueprint.add_url_rule("/", view_func=serve_spa_index)
    blueprint.add_url_rule("/api/app-status", view_func=_handle_app_status)
    # websocket=True is required for werkzeug's router to match upgrade
    # requests to this rule (they raise WebsocketMismatch -> 400 otherwise).
    blueprint.add_url_rule("/ws", view_func=_handle_ui_websocket, websocket=True)
    register_create_routes(blueprint)
    register_app_install_routes(blueprint)
    register_settings_routes(blueprint)
    register_master_password_routes(blueprint)
    register_options_routes(blueprint)
    register_machine_routes(blueprint)
    register_device_grant_routes(blueprint)
    register_request_routes(blueprint)
    register_client_permission_routes(blueprint)
    register_folder_sync_routes(blueprint)
    register_lifecycle_routes(blueprint)
    register_inbox_routes(blueprint)
    register_notification_routes(blueprint)
    register_device_resource_routes(blueprint)
    register_onboarding_routes(blueprint)
    register_update_routes(blueprint)
    register_provider_relay_routes(blueprint)
    register_window_routes(blueprint)
    register_shared_with_me_routes(blueprint)
    register_workspace_asset_routes(blueprint)
    register_held_settings_routes(blueprint)
    register_passthrough_routes(blueprint)
    register_backup_routes(blueprint)
    if get_profiler().is_enabled:
        register_profile_routes(blueprint)
    return blueprint
