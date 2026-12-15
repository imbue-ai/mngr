# Changelog - app_sdk

A concise, human-friendly summary of changes for the `app_sdk` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: `ErrorResponse` and `error_response` take optional `user_facing_message`, `routine` and `kind` fields, omitted from the JSON when unset.

### Changed

- Changed: Requires pydantic 2.12 or later.

## [v0.1.0] - 2026-12-14

### Added

- Added: New library `imbue-app-sdk` (`imbue.app_sdk`) for Imbue Studio workspace apps, moved from the default workspace template: the request guard and identity-header rules, route helpers, the OpenAPI document built from an app's routes, and test assertions (`imbue.app_sdk.app_testing`, `testing` extra). Depends only on `flask` and `pydantic`.
- Added: `register_shell_module_routes(app)`, serving the shell's browser modules from the app's own origin, and `resolve_app_url(name)`, finding another workspace app by name.
- Added: `install_request_guard_with_web_client_routes(app, exempt_rules, web_client_rules)` admits cross-origin requests from the hosted web client's page on the named routes when the share gateway vouches for it (`RequestIdentity.is_from_web_client`); `RequestProvenance` gains `is_web_client_route`.
- Added: The package ships its own `py.typed` marker, so type checkers treat `imbue.app_sdk` as typed without `imbue-common` installed.
