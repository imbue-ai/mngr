- The updater and the installer read the doorway's apt indexes into a lists directory of their own, `/var/lib/imbue-doorway/apt-lists`, and refuse an index whose `Suite:` is not the suite the sources entry names, as `REPOSITORY_REFUSED` in the updater and as the repository-not-read outcome in the installer, before anything is downloaded.

- The installer takes `_dw_version`: with a release version it installs exactly `imbue-doorway=<version>` from the entry's suite, and prints `MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED` without installing when the index does not list it. A version together with a local package is refused.

- `scripts/build-package.mjs --no-packages` builds the installer alone, without the doorway's own build, and such a build counts as current until the installer's inputs change.
