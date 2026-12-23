# Changelog - mngr_antigravity_usage

A concise, human-friendly summary of changes for the `mngr_antigravity_usage` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New package `imbue-mngr-antigravity-usage`: `mngr usage` for antigravity agents (`[antigravity]` section), pricing each model request from agy's transcript at list price, as API cost when `modelProvider` is `gemini` and imputed subscription cost otherwise; subagent requests count toward the root conversation.
- Added: `mngr usage` shows agy's 5-hour and weekly account quota windows under a Google sign-in: `five_hour` and `seven_day` for Gemini models, `third_party_five_hour` and `third_party_seven_day` for third-party models. `mngr usage wait` predicates can read them.
