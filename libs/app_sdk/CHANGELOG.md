# Changelog - app_sdk

A concise, human-friendly summary of changes for the `app_sdk` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New library `imbue-app-sdk` (`imbue.app_sdk`) for Imbue Studio workspace apps, moved from the default workspace template: the request guard and identity-header rules, route helpers, the OpenAPI document built from an app's routes, and test assertions (`imbue.app_sdk.app_testing`, `testing` extra). Depends only on `flask` and `pydantic`.
- Added: `register_shell_module_routes(app)`, serving the shell's browser modules from the app's own origin, and `resolve_app_url(name)`, finding another workspace app by name.
