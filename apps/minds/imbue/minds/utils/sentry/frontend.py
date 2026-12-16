"""Frontend (web-UI / browser) Sentry configuration for the desktop client.

The Python backend reports errors to Sentry via ``setup_sentry`` in
:mod:`imbue.minds.utils.sentry.core`. The page the backend serves reports its
own JavaScript errors too, from its own script, which bundles the Sentry SDK
(``apps/minds/frontend/src/platform/errorReports``). The page asks the backend
before each report whether it may send one and where to
(``GET /ui/api/error-reporting`` in ``desktop_client/ui_api_settings.py``),
and this module resolves the answer.

The Python backend reports to its own (Python) Sentry projects; all of Imbue Studio's
**JavaScript** -- the page of the desktop app, the web client's page and the
Electron main process (``electron/sentry.js``) -- reports to one shared set of
**JavaScript** Sentry projects (production / staging / dev). Backend and frontend
stay on separate projects because a single Sentry project is tied to one platform
(its issue grouping, source-map handling, and release-health UI are all
platform-specific), so mixing a Python SDK and a JavaScript SDK into one project
is discouraged even though the ingest endpoint technically accepts both.

The desktop's page reports automatic JavaScript errors, so it is gated by the
same per-machine user setting as the backend's automatic error reporting
(``report_unexpected_errors`` in :class:`MindsConfig`, surfaced via the
first-launch consent screen and Settings). The caller passes that setting in as
``is_error_reporting_enabled``; the environment selection (activated minds env
-> production / staging / development) is shared with the backend via
:mod:`imbue.minds.utils.sentry.core`, so the backend and the page report under
the same environment, release, and ``git_sha`` tag. The deploy step reads the
same table of projects to tell a web build where its tier reports to
(``apps/minds_admin/imbue/minds_admin/envs/per_env_deploy.py``).
"""

from collections.abc import Mapping

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.sentry.core import fixup_release_id
from imbue.minds.build_info import resolve_git_sha
from imbue.minds.build_info import resolve_release_id
from imbue.minds.utils.sentry.core import SentryDeployEnvironment
from imbue.minds.utils.sentry.core import resolve_sentry_environment

# Keep these in sync with the Sentry projects declared in apps/minds/electron/sentry.js.
SENTRY_FRONTEND_DSN_PRODUCTION = (
    "https://70356438f3a945b8e58cb0a6f8773d0a@o4504335315501056.ingest.us.sentry.io/4511620037804032"
)
SENTRY_FRONTEND_DSN_STAGING = (
    "https://b8ce0a0ea4d38de2bda94e5ff6168572@o4504335315501056.ingest.us.sentry.io/4511620045144064"
)
SENTRY_FRONTEND_DSN_DEV = (
    "https://ddc0f18beba95166b72eacd9d4b48bf0@o4504335315501056.ingest.us.sentry.io/4511620043243520"
)

_FRONTEND_DSN_BY_ENVIRONMENT: Mapping[SentryDeployEnvironment, str] = {
    SentryDeployEnvironment.PRODUCTION: SENTRY_FRONTEND_DSN_PRODUCTION,
    SentryDeployEnvironment.STAGING: SENTRY_FRONTEND_DSN_STAGING,
    SentryDeployEnvironment.DEVELOPMENT: SENTRY_FRONTEND_DSN_DEV,
}


def frontend_sentry_dsn_for_environment(environment: SentryDeployEnvironment) -> str:
    """The DSN of the JavaScript Sentry project the web UI and the Electron shell report to in ``environment``."""
    return _FRONTEND_DSN_BY_ENVIRONMENT[environment]


class FrontendSentryConfig(FrozenModel):
    """What the backend answers its page about error reporting, asked before each report.

    ``is_enabled`` is the user's ``report_unexpected_errors`` setting as it
    stands when asked. ``environment`` / ``release`` / ``git_sha`` match the
    values the backend reports so frontend and backend events line up.
    """

    is_enabled: bool
    dsn: str | None
    environment: str
    release: str
    git_sha: str
    anonymous_user_id: str


def resolve_frontend_sentry_config(is_error_reporting_enabled: bool, anonymous_user_id: str) -> FrontendSentryConfig:
    """Resolve the frontend Sentry config for the current process.

    ``is_error_reporting_enabled`` is the user's ``report_unexpected_errors``
    setting. The environment selection is shared with the backend so frontend
    and backend events line up; the release id + git sha come from the same
    Electron-passed env vars the backend uses. ``anonymous_user_id`` is the
    install's stable, PII-free id (shared with the backend) so the page's
    events count as the same install in Sentry's per-issue user counts.
    """
    environment = resolve_sentry_environment()
    dsn = _FRONTEND_DSN_BY_ENVIRONMENT[environment]
    return FrontendSentryConfig(
        is_enabled=is_error_reporting_enabled,
        dsn=dsn,
        environment=environment.value,
        release=fixup_release_id(resolve_release_id()),
        git_sha=resolve_git_sha(),
        anonymous_user_id=anonymous_user_id,
    )
