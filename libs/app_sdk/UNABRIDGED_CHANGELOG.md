# Unabridged Changelog - app_sdk

Full, unedited changelog entries consolidated nightly from individual files in `libs/app_sdk/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-14

`ErrorResponse` carries three optional fields beside `detail`: `user_facing_message`, a sentence written for the person using the workspace that its frontends show as written; `routine`, whether the refusal is ordinary operation that sentence fully explains (an app still starting), so nothing is broken and the frontends offer no help with it (unset, the frontends treat the failure as owing help); and `kind`, which case of refusal it was, for a frontend that offers different controls per case. `error_response` takes all three. Each is left out of the JSON when unset, so a route that sends none answers exactly `{"detail": ...}` as before, and every route may send them without listing a richer failure model. The package now needs pydantic 2.12 or later.

The README's "Dependencies and versioning" section says what a version step means while the library is 0.x: a release that adds to or changes the API raises the minor version, and a patch release does not change the API.

## 2026-12-14

The package now ships its own `py.typed` marker, so type checkers treat `imbue.app_sdk` as typed even when `imbue-common` is not installed. The README lists the `shell_client`, `primitives` and `errors` modules.

## 2026-12-02

An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is where those branches meet `main`, which moved the request guard and the identity header's rules here from the default workspace template:

- `install_request_guard_with_web_client_routes(app, exempt_rules, web_client_rules)` is the request guard for an app with routes the hosted web client's page may call. A request to one of those routes from another origin is admitted when its identity carries the share gateway's word that the web client's page sent it (`RequestIdentity.is_from_web_client`, read by `is_vouched_web_client_request`); that page is refused on every other route, like any other origin's.

- `RequestProvenance` carries `is_web_client_route`, which `request_provenance()` fills from the rules the guard was installed with.

## 2026-11-29

New library: `imbue-app-sdk` (`imbue.app_sdk`), what an Imbue Studio workspace app is built on. It carries the request guard and the identity header's rules, the route helpers and the OpenAPI document built from an app's routes, and test assertions for an app's own suite (`imbue.app_sdk.app_testing`, behind the `testing` extra), all moved from the default workspace template so that an app can lock and run outside a workspace.

Two functions are new: `register_shell_module_routes(app)` serves the shell's two browser modules from the app's own origin by fetching them from the running shell, and `resolve_app_url(name)` finds another app of the workspace by name.

The library depends on `flask` and `pydantic` only: it defines its own frozen model base and logs through Flask's logger, so it needs neither `imbue-common` nor `loguru`.
