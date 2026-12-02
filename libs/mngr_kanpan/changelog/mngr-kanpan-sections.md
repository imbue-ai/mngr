Changed: the board's sections are rules you write. Each `[[plugins.kanpan.sections]]` table has an `id`, a `title`, an optional `subtitle` and `color`, and a CEL `when`; an agent goes into the first section whose `when` holds. `section_order` sets the display order apart from that matching order.

- A rule reads what `mngr list --include` reads about an agent (`labels.project`, `host.provider`, `state`, `turn_end`, `background_tasks`, `plugin.<harness>.waiting_reason`, `idle`, ...) plus the board's `fields.<column>`, `cells.<column>` and `is_muted`.

- An agent no rule matches goes into a built-in `Other - no section matched` section, so no agent drops off the board. A rule that cannot be evaluated for an agent does not hold for it and is logged once, not once per agent.

- The seven PR sections ship as the `sections` and `section_order` of kanpan's default settings file (`mngr kanpan --print-default-settings`), with today's ids, order and heading colors, so a board with no section settings looks as it does today. `section_order` alone still reorders or hides them. Setting `sections` replaces them, and the default `section_order` with them.

- New `sort` orders the rows in each section, with `mngr list --sort`'s syntax and semantics (default `create_time`). Rows it ranks equal stay in name order, so they keep their places across refreshes.

- A muted row greys out whatever section it is in. Bad `sections`, `section_order` or `sort` stop kanpan at startup with a one-line error.
