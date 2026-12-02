Changed: the board's `STATE` column shows what mngr publishes about an agent, word for word, as `<state> [<age>] [· <reason>]`: e.g. `WAITING 2h`, `WAITING · PERMISSIONS`, `WAITING 6h · FAILED rate_limit`, `STOPPED · host PAUSED`.

- The age is the time since the agent's last turn ended (`now`, then `5m`, `6h`, `2d`). `RUNNING` has none: mngr publishes no turn-start time.

- New `state_cell_parts` picks which published fields the cell shows; `background_tasks` (kinds counted, e.g. `2 SHELL, 1 SUBAGENT`) is off by default.

- New `[plugins.kanpan.state_colors]` colors the cell by a published value and `[plugins.kanpan.state_age_colors]` colors the age by how old it is; the README has an example palette. Board colors may be 256-color values such as `h40`, which kanpan uses when the terminal supports them.

- Defaults ship as a TOML file in the package, which kanpan reads under your mngr settings on every launch: a setting you set replaces the file's, a table such as `state_colors` merges key by key, and `""` clears a color. `RUNNING` and `WAITING` keep today's colors. `mngr kanpan --print-default-settings` prints the file.

- Bad settings stop kanpan at startup with a one-line error. Search matches the whole cell (`/FAILED`).

- `--format json` entries carry `turn_end`, `waiting_reason`, `background_tasks` and `host_state` (the shapes `mngr list` uses) and the cell as `cells.state`; header counts can read them.
