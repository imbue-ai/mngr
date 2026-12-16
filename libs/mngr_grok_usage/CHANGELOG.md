# Changelog - mngr_grok_usage

A concise, human-friendly summary of changes for the `mngr_grok_usage` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New package `imbue-mngr-grok-usage`: `mngr usage` for Grok Build agents, reporting each top-level session's token totals under source `grok`, priced at xAI's list price as subscription (imputed) or API cost by grok's credential. Cloned or adopting agents count only tokens used after creation, `mngr upgrade` updates the writer, and destroy runs a final pass.
