Imbue Studio started from a checkout now builds and uses the doorway, as a packaged app does (`specs/doorway-from-source/spec.md`). Before, a checkout held the doorway only after `just doorway-package` had been run in it, and an app started from one that had not ran the latchkey gateway and said so in one info-level log line.

- `pnpm start`, and so `start-desktop.sh`, the Linux launcher and the `just minds-start` recipes, runs `scripts/ensure-doorway.js` before the UI build. It builds the doorway's program and its machine installer, and builds nothing again while they are current. Against an env that follows the dev repository it also builds a development package of the checkout's doorway; against any other env, production included, it builds none.

- A build that fails does not stop the start. An app that then runs without the doorway logs it at warning level and shows a notice in its window.

- A backend started with no Electron shell (`uv run minds run`) finds the doorway its checkout built, where the shell would have named it.

- The end-to-end tests run the doorway: the snapshot image builds it in the checkout, so every app a test launches holds the program and the installer. `MINDS_RELEASE_E2E_DOORWAY_PACKAGE_DIR` is gone.
