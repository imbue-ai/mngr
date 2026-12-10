# Reaching the app on the user's own machine

## Finding the socket

Imbue Studio keeps one state directory per tier.
The tier is named by `MINDS_ROOT_NAME`; when it is unset the tier is production and the root name is `minds`.
Any other root name has the form `minds-<tier>`.

| Platform | State root |
|---|---|
| macOS | `~/Library/Application Support/Imbue Studio/<tier>/` (`production` for the default) |
| Linux | `$XDG_DATA_HOME/imbue-studio/<tier>/`, by default `~/.local/share/imbue-studio/<tier>/` |

While the app runs, the state root holds `app.json` and, normally, `api.sock`.
Read `app.json` first when it exists: it names the real `socket_path` (which can live elsewhere when the state root's path is too long for a socket) and the `launch.argv` command that starts this install.
Without `app.json`, assume `<state root>/api.sock`.

```bash
# The production tier; for another, replace `production` with its name.
# A relative $XDG_DATA_HOME is invalid, so the app ignores one and so does this.
case "${XDG_DATA_HOME-}" in /*) DATA_HOME="$XDG_DATA_HOME" ;; *) DATA_HOME="$HOME/.local/share" ;; esac
case "$(uname -s)" in
  Darwin) ROOT="$HOME/Library/Application Support/Imbue Studio/production" ;;
  *)      ROOT="$DATA_HOME/imbue-studio/production" ;;
esac
SOCKET=$(jq -r .socket_path "$ROOT/app.json" 2>/dev/null || echo "$ROOT/api.sock")
```

## Starting the app when it is not running

A connection refused, or no socket file, means the app is not running.
Start it in the background; it shows no window and the user's shortcut still opens one later.

- With `app.json` present: run its `launch.argv` exactly as given.
  It returns immediately and leaves the app running detached from your shell.
- Without `app.json`: on macOS `open -g -n -a "Imbue Studio" --args --background`; on Linux `imbue-studio --background` for a package install, or the AppImage file with `--background`; from a source checkout, `uv run minds run --no-browser` from the repo root.
  The source-checkout form stops with an error when the install's data is still in `~/.minds`, because writing to the new state root first would block the move the app makes on its next launch. Launch the installed app instead, and start again from `app.json`.

Then wait for readiness by polling the version route; a packaged launch syncs its environment first, so allow up to about two minutes:

```bash
until curl -sf --unix-socket "$SOCKET" http://localhost/api/v1/app/version >/dev/null; do sleep 2; done
```

Running `launch.argv` while the app is already running is harmless; the running instance ignores it.
