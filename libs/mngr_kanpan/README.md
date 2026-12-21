# Kanpan

All-seeing agent tracker. The name combines Sino-Japanese 看 (*kan*, "to look", as in 看板 *kanban*) and Greek πᾶν (*pan*, "all") -- a unified view that aggregates state from all sources (mngr agent lifecycle, git branches, GitHub PRs and CI) into a single board.

Launch with `mngr kanpan`. Requires the `gh` CLI to be installed and authenticated.

The footer shows the command keys (`/: search  r: refresh  m: mute  d: mark delete  x: execute  q: quit  ?: more keys`); press `?` for an overlay listing every binding (`space` peek, `enter` attach, marks, and your configured commands). `Esc` closes it.

On a terminal too narrow for the whole legend, bindings are dropped whole rather than clipped mid-word, starting from the left. `?: more keys` is listed last and so survives longest, since it is how the dropped keys can still be found.

## State column

`STATE` shows what mngr publishes about an agent, word for word. The board adds only an age, counts, the `·` separator and the label `host`. A cell reads `<state> [<age>] [· <reason>]`:

| Cell | The agent |
|---|---|
| `RUNNING` | is mid-turn |
| `WAITING now` | finished its turn less than a minute ago |
| `WAITING 2h` | finished its turn 2 hours ago |
| `WAITING · PERMISSIONS` | is held mid-turn on a dialog that needs your answer |
| `WAITING 6h · FAILED rate_limit` | had its last turn fail 6 hours ago; `rate_limit` is its harness's name for the error |
| `WAITING 5m · INTERRUPTED` | had its last turn stopped before it finished |
| `RUNNING_BACKGROUND 40m` | ended its turn 40 minutes ago and left work running in the background |
| `DONE 3h · INTERRUPTED user_interrupt` | has exited; its last turn was interrupted 3 hours ago |
| `STOPPED 9h · FAILED overloaded_error` | has no running session; its last turn failed 9 hours ago |
| `STOPPED · host PAUSED` | is on a host that is paused |
| `UNKNOWN` | could not be read |

Each part is a field of `mngr list --format json` (see its [available fields](../mngr/docs/commands/primary/list.md#available-fields)):

- **State**: `state`.
- **Age**: the time since `turn_end.ended_at`, so how long ago the last turn ended whatever the state. Under a minute it reads `now`; from a minute on it is one whole unit, rounded down (`5m`, `6h`, `2d`). It is counted as of the board's last repaint, which every [refresh](#refresh-behavior) triggers.
- **`PERMISSIONS`**: `plugin.<harness>.waiting_reason`, on a `WAITING` agent. The ordinary reason, `END_OF_TURN`, is not shown.
- **`FAILED`, `INTERRUPTED`**: `turn_end.kind`, then `turn_end.native_type`, the harness's own word for it, when there is one. A word longer than 24 characters is cut with `…`. The ordinary kind, `COMPLETED`, is not shown.
- **`host PAUSED`**: `host.state`, on a `STOPPED` agent whose host is not `RUNNING`.
- **`2 SHELL, 1 SUBAGENT`**: the `kind` of each of a `RUNNING_BACKGROUND` agent's `background_tasks`, counted. Not shown unless you list `background_tasks` (below).

Search matches the whole cell: `/PERMISSIONS` and `/FAILED` jump to those agents.

The cell cannot show what mngr does not publish:

- **How long an agent has been `RUNNING`.** mngr publishes no turn-start time. `turn_end` is empty while a turn is open, so `RUNNING` and `WAITING · PERMISSIONS` carry no age.
- **`PERMISSIONS` for an agent on a Modal, VPS or imbue_cloud host.** Those hosts publish no `waiting_reason`, and an agent held on a dialog there shows `RUNNING`.
- **A turn end for an agent created before mngr recorded one.** It shows its state alone until you run [`mngr upgrade`](../mngr/docs/commands/secondary/upgrade.md) on it and it finishes a turn.

### Choosing the parts

`state_cell_parts` lists the parts the cell shows after the state word, named by the fields they come from: `age`, `waiting_reason`, `turn_end`, `host_state`, `background_tasks`. The [default settings](#default-settings) show every part but the background task kinds:

```toml
[plugins.kanpan]
state_cell_parts = ["age", "waiting_reason", "turn_end", "host_state"]
```

To count a `RUNNING_BACKGROUND` agent's tasks by kind, list `background_tasks` too:

```toml
[plugins.kanpan]
state_cell_parts = ["age", "waiting_reason", "turn_end", "host_state", "background_tasks"]
```

which turns `RUNNING_BACKGROUND 40m` into `RUNNING_BACKGROUND 40m · 2 SHELL, 1 SUBAGENT, 3 SCHEDULE`.

The cell follows the list: the state word always comes first, the age is the word after it, and each other part follows a `·` in the order listed. A part you leave out is never shown, so `state_cell_parts = []` shows the state alone. Since the age always sits right after the state, list it first or not at all. An unknown or repeated name, or `age` after another part, stops kanpan at startup with a one-line `Error: ...`. `--format json` prints `cells.state` as the board shows it, and the fields behind it (`turn_end`, `waiting_reason`, `background_tasks`, `host_state`) in full whatever you list.

### Colors

The [default settings](#default-settings) draw `RUNNING` in `light green`, `WAITING` in `light magenta` and every other cell in the terminal's default text color. Two tables color the cell, each merged key by key over the default settings' table. `state_colors` colors the whole cell except the age, and `state_age_colors` colors the age by how old it is:

```toml
[plugins.kanpan.state_colors]
PERMISSIONS = "h220"
FAILED = "h160"
DONE = "h160"
RUNNING = "h40"
RUNNING_BACKGROUND = "h37"
STOPPED = "h244"

[plugins.kanpan.state_age_colors]
"1m" = "h46"
"1h" = "h34"
"1d" = "h214"
"7d" = "h250"
older = "h240"
```

- **`state_colors`** is keyed by a value mngr publishes: a `state` (`RUNNING`), a `waiting_reason` (`PERMISSIONS`) or a `turn_end.kind` (`FAILED`). When several apply to an agent, the `waiting_reason` of a `WAITING` agent wins, then `turn_end.kind`, then `state`: with the example, `PERMISSIONS` and `FAILED` win over the state word, so `STOPPED 9h · FAILED overloaded_error` is drawn in `h160` rather than `h244`. An agent no key names, yours or the default settings', stays in the default text color; with the example, `WAITING 2h` keeps the default `light magenta`.
- **`state_age_colors`** is keyed by upper bounds, `<n>m`, `<n>h` or `<n>d`, listed in increasing order. An age takes the color of the first bound it is under, so the example draws `now` in `h46`, `5m` in `h34`, `6h` in `h214`, `2d` in `h250`, and `older` colors anything past the last bound (`9d` in `h240`). Without `older`, an age past the last bound keeps the rest of the cell's color, as every age does when no `state_age_colors` is set. A cell with no age is unaffected.

A color is anything urwid can draw: a 16-color name (`light red`, `yellow,bold`), a 256-color value (`h0` to `h255`), `#rgb`, a gray (`g0` to `g100`), or `""` for the default text color. The 16 named colors are whatever your terminal theme puts in its slots, and some themes put grays there (Solarized's `light green`, `yellow` and `light cyan` are grays), while a 256-color value is the same color in every theme, which is why the example uses them. kanpan draws 256-color values on a terminal that supports them, as its terminfo entry says, or else `TERM` (`xterm-256color`) or `COLORTERM` (`truecolor`); on a 16-color terminal such a value is drawn in the default text color.

kanpan checks both tables at startup, the default settings' merged with yours, before it takes over the terminal, and stops with a one-line `Error: ...` on an unknown key, a bound it cannot read, bounds out of order, or a color urwid cannot draw. The colors never change the words, so search and the column's width are the same with or without them. A muted agent's row stays gray. On the focused row each color is highlighted in its own hue, except a gray, which takes the plain highlight.

The `PRS` column's colors are set the same way, by [`pr_colors`](#pr-colors).

## Default settings

The defaults of some kanpan settings, such as the `STATE` column's parts and colors, the `PRS` column's colors and the board's [default sections](#the-default-sections), ship inside the package as a TOML file, written the way you write `[plugins.kanpan]` in your mngr settings. Print it with:

```bash
mngr kanpan --print-default-settings
```

kanpan reads the file on every launch, under your mngr settings from every scope, so you copy nothing. Where you set a setting it also sets:

- Your value replaces the file's, a list included: `state_cell_parts = ["age"]` shows the age and no other part.
- A table merges key by key: set only `RUNNING` in `[plugins.kanpan.state_colors]` and the file's `WAITING` color still applies.
- `""` as a color clears the file's color for that key, drawing it in the default text color.
- `sections` and `section_order` go together: once you set `sections`, the file's `section_order` no longer applies (see [the default sections](#the-default-sections)).

To change one color, set that key alone:

```toml
[plugins.kanpan.state_colors]
RUNNING = "h40"
```

To draw `WAITING` in the default text color:

```toml
[plugins.kanpan.state_colors]
WAITING = ""
```

Copy a block from the printed file to start from it. Copying the whole file freezes your copy: every value in it is then yours, so a later kanpan release that changes one of those defaults no longer reaches you.

## Attach, peek, and reply

Interact with an agent without leaving the board:

- **Attach** (`Enter`): enter the focused agent's full interactive session (equivalent to `mngr connect`). The board suspends while you are attached and restores immediately when you detach (tmux's `Ctrl-b d`), so you return to the board rather than a bare shell. The screen clears to a brief `Connecting to <agent>...` line on the way in, rather than flashing the shell. A running local agent whose tmux session exists is attached with `tmux attach` directly; anything else runs `mngr connect`, as does every agent when `connect_command`, a `connect` pre-command script or a `[commands.connect]` table is set.
- **Peek** (`Space`): open a live bordered panel below the board showing the focused agent's recent user/agent conversation, refreshed every couple of seconds, with the board still visible above. The board reads the transcript in its own process and shows the text `mngr transcript --role user --role agent` prints with no `[commands.transcript]` defaults set. Tool results and framework-injected turns do not appear, and an agent turn's tool calls show as one-line `-> tool(args)` previews, so the peek reads like the human conversation. Each message's `[timestamp] role:` header is trimmed to a dim role cue. It shows the newest lines, so a long final message renders its end (the agent's conclusion, or the question it is waiting on) under a `⋯` marker, rather than mirroring the agent's scrolled-up screen. The panel says `(no messages yet)` when there is no readable message, and `(no transcript: <reason>)` when the transcript cannot be read. If a later refresh fails, the panel keeps the last conversation it read with a `(refresh failed: <reason>)` line under it until a refresh succeeds.
  - `Esc` closes the panel. To peek a different agent, close it, move the board selection, and press `Space` again.
- **Reply**: type into the panel's `›` input and press `Enter` to send the message to that agent (equivalent to `mngr message`); an empty reply does nothing. Your reply is echoed into the panel immediately as a `›` line, so you see it without waiting: `mngr message` blocks until durable evidence shows the agent accepted the reply, up to ~90s, so the send runs in the background and is not awaited. Being busy is not what makes an agent slow to accept: a claude agent's evidence is the reply appearing in its transcript, which Claude Code writes as it queues it, so a reply to an agent mid-turn confirms in seconds rather than when the turn ends. An agent type whose evidence is a turn marker rather than transcript content (antigravity) does hold its confirmation until the queued prompt opens a turn. Once the agent accepts the reply and it appears in the transcript, the echo is replaced by the real message. Several replies typed in a row are delivered in the order you sent them.
  - Replying to an agent that is not live starts it (the send passes `mngr message --start`): an offline host is brought up and a `STOPPED` or `DONE` agent is (re)launched, so the reply lands rather than failing with the agent's state. Reviving a `DONE` agent tears down its lingering tmux session, discarding that pane's content -- attach instead if you want to read it first. The reply takes correspondingly longer to confirm, since the agent has to come up before it can accept anything, and a start slow enough to outrun the send's own three-minute ceiling is reported as a failure whether or not the reply eventually lands.
  - A reply leaves the row's `STATE` stale -- a `WAITING` agent goes back to work, a `STOPPED` one is now running -- so the board re-probes local state once the send returns and the row catches up on its own. A failed send re-probes too, since it may have moved the row as well: the (re)launch happens before delivery is attempted, and the failure does not say whether it got that far.
  - The input supports readline-style editing: word movement (`Option`/`Ctrl`+`←`/`→`), word delete (`Option`+`Delete`, `Ctrl-W`), start/end (`Ctrl-A`/`Ctrl-E`), and kill to start/end (`Ctrl-U`/`Ctrl-K`).
- **Selections**: a text reply cannot move a selection cursor, and selection menus (e.g. `/login`) are not part of the transcript, so they do not appear in the peek; attach (`Enter`) to make the choice in the real session.

These are builtins; they do not need any configuration.

## Session title column

`SESSION TITLE` shows the title each agent's harness gives its session, exactly as `mngr list` publishes it in `session_title`: the title the harness generated for the conversation, or the name you gave the session with the harness's own rename command (for example Claude's `/rename`). `/` [search](#search) finds an agent by its session title, and `--format json` prints it in each entry's `fields.session_title.value` (the displayed text is `cells.session_title.text`).

A row's session title is blank until the agent's harness reports one, for an agent created before mngr recorded session titles, and for an agent whose host is offline. A stopped agent keeps the last session title it reported. To hide the column, set `[plugins.kanpan.data_sources.session_title] enabled = false`.

## Search

Press `/` to jump to a row on a crowded board. A prompt opens in the footer and the selection moves to the best match as you type -- the board itself is never reordered or hidden.

The query is matched case-insensitively against every column you can see, so you can jump by agent name, session title, PR number, CI status, repo, or the value of any custom column: `/kanpan` finds an agent by name, `/#2531` finds the agent whose PR that is. Matches are ranked by name prefix, then name substring, then any other cell, and ties keep board order. The prompt shows which match you are on (`2/6`), or `no match`, in which case the selection stays where it was.

| Key | Effect |
|---|---|
| `↑` / `↓` | move to the previous/next match |
| `Enter` | close the prompt, leaving the match selected |
| `Esc` | close the prompt and return to the row you started from |
| `Backspace` | erase a character; on an empty query it erases the `/` too and cancels, same as `Esc` |
| click a row | close the prompt and select the row you clicked |

Backspace retraces exactly what you typed: erasing the query rewinds the selection to where the search started and leaves the prompt open, and only the next backspace takes the `/` with it. `Ctrl-U` kills back to the start of the query, for a retype without leaving the prompt.

`Enter` only selects: it closes the prompt and leaves the match highlighted, it does not attach. Acting on the row is a separate keystroke afterwards, so `/mngr` `Enter` `Enter` attaches (`space` peeks, `d` marks).

While the prompt is open it owns the keyboard, so `q` and the command keys type into the query instead of acting on the board. The prompt opens in the footer's status slot, taking the place of the refresh stamp rather than adding a row, so the board never shifts under the cursor; the belt beside it swaps the board's key legend for the prompt's and shows the match count, since none of the board keys fire until you close it. The query input takes the same readline editing as the peek reply input (`Ctrl-A`/`Ctrl-E`, `Ctrl-W`, `Ctrl-U`, word movement).

Searching only moves the selection -- it leaves no filter behind, and a board refresh while the prompt is open re-runs the query against the new rows, leaving you on the match you were on unless it is no longer there. If such a refresh leaves the query with nothing to match, the selection falls back to the row you started from, so the highlight always shows what `Enter` would commit to. If it takes that row away too, `Esc` comes back to no selection at all rather than keeping the match, which is what `Enter` means.

`/` is a builtin bound like any other command, so a custom command on `/` overrides it and `enabled = false` disables it, through `[plugins.kanpan.commands]`.

## Filtering

Filter which agents appear on the board using CEL expressions:

```bash
# Show only agents for a specific project
mngr kanpan --project mngr

# Show only agents that are still working: mid-turn, or carrying work that outlived their turn
mngr kanpan --include 'state == "RUNNING" || state == "RUNNING_BACKGROUND"'

# Exclude done agents
mngr kanpan --exclude 'state == "DONE"'
```

`--include` and `--exclude` accept arbitrary CEL expressions (repeatable). `--project` is a convenience shorthand that translates to an include filter on `labels.project`. Multiple `--project` flags are OR'd together.

When any filter is active, the header displays a `[filtered]` indicator.

## Header status

The right of the header can carry a line of your own text, built from counts over the agents on the board:

```toml
[plugins.kanpan]
header_status = 'Running: {state == "RUNNING"}'
```

Each braced CEL expression renders as the number of agents it holds for; everything outside the braces is literal text, so the label goes wherever you want it. The expressions are the same language `--include` takes, evaluated against the entry shape `--format json` emits -- so a count can be taken against any board column, not just the agent state:

```toml
[plugins.kanpan]
header_status = 'Running: {state == "RUNNING"} · Red: {cells.ci.text == "failure"} · Ahead: {fields.commits_ahead.count > 0} · Merged: {section == "PR_MERGED"}'
```

`cells.<column>.text` is the text a column shows, `fields.<column>` the structured value behind it, and `section` the id of the agent's [section](#sections). `{total}` counts every agent, though each section heading already carries its own count. Write `{{` and `}}` for literal braces.

The values behind the [`STATE` column](#state-column) count the same way:

```toml
[plugins.kanpan]
header_status = 'PERMISSIONS: {waiting_reason == "PERMISSIONS"} · FAILED: {has(turn_end.kind) && turn_end.kind == "FAILED"} · SHELL: {background_tasks.exists(t, t.kind == "SHELL")} · host PAUSED: {host_state == "PAUSED"}'
```

`turn_end` and `background_tasks` have the shape `mngr list` gives them, so an expression over either reads the same here as in `--include`. `turn_end` is null while a turn is open, hence the `has(...)` guard.

Use a single-quoted TOML string, since the expressions themselves contain double quotes.

An agent with no value for the column a count names -- or whose value has no such member, as a `pr` column holding a fetch failure has no `state` -- is simply not counted. Counts run over the agents the board is showing, so they follow any active filter.

A count sees the board entry, which is a narrower shape than `--include` sees. `--include` filters agents before the board is built and so reads the full agent (`labels.project`, `host.provider`, `age`, ...); a count reads only what the board holds: `name`, `state`, `turn_end`, `waiting_reason`, `background_tasks`, `host_state`, `provider_name`, `branch`, `work_dir`, `is_muted`, `section`, `fields`, `cells`. A count naming anything else matches no agent and stays at zero -- filter with `--project` or `--include` instead.

The title stays centred on the screen whatever the status says. The status takes the space to the right of the title, and is dropped whole on a terminal too narrow to hold it -- a right-aligned clip would leave a fragment of itself.

An unbalanced brace, or an expression that is not valid CEL, is reported when kanpan starts rather than once the board is up.

## JSON output

Pass `--format json` (or `--format jsonl`) to skip the TUI and print a single board snapshot to stdout instead. This is a read-only one-shot intended for scripting: it fetches the board once (reusing the on-disk field cache, without writing it back) and exits. The same `--include`/`--exclude` filters apply.

`--format json` emits one object with `columns`, `sections`, `errors`, and `fetch_time_seconds`:

- `columns` lists the displayed columns in board order (mirroring `column_order`). Headers are the plain column titles.
- `sections` groups agents the same way the board does, in display order and with each section's rows in [sort order](#sorting-the-rows), omitting empty sections. Each section carries its `section` id and its heading as `label` (`Done - PR merged`). Each entry carries both `cells` (the pre-rendered text/url/color shown on the board, plus `runs` for cells that link more than one thing) and `fields` (the structured underlying values -- e.g. the PR number as an integer -- so consumers don't have to parse display text).
- Each entry also carries what its `STATE` cell is built from, as mngr published it: `turn_end` (`kind`, `native_type` and `ended_at`, or `null`), `waiting_reason`, `background_tasks` (each with `name`, `kind`, `native_type`, `started_at` and `last_seen_at`) and `host_state`. `turn_end` and `background_tasks` are printed as `mngr list --format json` prints them. The cell itself is `cells.state`, with the parts and colors you configured and its age counted to the moment it was printed.
- Sections you exclude from a custom `section_order` are omitted from the output too, matching what the board shows.

`--format jsonl` emits one agent record per line (each the same shape as an `entries` element, in board order), followed by one `{"event": "error", "message": "..."}` line per fetch error. Use it for streaming/line-oriented consumers; the column and section-order metadata that `json` carries is omitted.

## Data sources

Kanpan uses pluggable data sources to fetch per-agent data. Each data source produces typed fields that become columns on the board. Built-in data sources:

- **session_title**: The session title each agent's harness reports (see [Session title column](#session-title-column))
- **repo_paths**: Extracts GitHub repo path from agent remote labels (infrastructure data for other sources)
- **git_info**: Computes commits-ahead count from `git rev-list`
- **github**: Fetches PRs, CI status, merge conflict status, and unresolved review comments via the `gh` CLI

### Configuration

Data sources are configured in your mngr settings file:

```toml
[plugins.kanpan]
column_order = ["name", "state", "commits_ahead", "conflicts", "unresolved", "ci", "pr"]

# GitHub data source: all fields enabled by default
[plugins.kanpan.data_sources.github]
enabled = true
# Toggle individual fields:
# pr = true
# ci = true
# conflicts = true
# unresolved = true
```

The PR column displays clickable hyperlinks (OSC 8) in terminals that support them. When an agent has a PR, the column shows `#<number>` linked to the PR URL. When no PR exists but the branch is pushable, it shows `+PR` linked to the create-PR URL. Each PR number in the cell links separately.

#### The PRS column

The `pr` column lists the pull requests on every branch an agent's worktree has checked out. mngr records one branch per agent when it creates it, but a worktree is a checkout and can host any number of branches over its life -- stacked or follow-up work opens further PRs from the same worktree, and the board used to be blind to all of them.

```
  NAME        STATE    GIT           PRS                                 CI       REPO
  bundle      STOPPED  [7 unpushed]  #2376                               success  imbue-ai/mngr
  mngr-msg    STOPPED  [up to date]  #2392, #2482                        success  imbue-ai/mngr
  release40   STOPPED  [up to date]  #158, #248, #250, #247, #209, #210  success  imbue-ai/mngr-internal
  dev-bundle  STOPPED  [not pushed]  +PR, #110                           success  imbue-ai/mngr-internal
```

There is nothing to turn on, and one PR is the ordinary case: an agent with a single branch renders `#2376` as one cell with one hyperlink. The column only grows for a worktree that has been on more than one branch.

Note what that does and does not claim. These are branches the worktree has *had checked out*, which is not the same as branches it *produced*: check out a colleague's branch to look at it and its PR joins this agent's cell, because a reflog cannot tell working from visiting. The lookup also matches your own PRs rather than PRs this particular agent opened.

A column is as wide as its widest cell, so an agent on six branches makes `PRS` as wide as its six PR numbers on every row. A board wider than the terminal [cuts its widest column](#column-order).

Each PR number is its own clickable hyperlink. The cell leads with the branch mngr recorded -- the PR that `fields.pr` holds for [section rules](#what-a-rule-reads) and that its `CI`, `CONFLICTS` and `UNRESOLVED` columns describe -- so nothing else about the row changes meaning; the rest follow in priority order. `dev-bundle` shows the shape when the recorded branch has no PR yet: `+PR` still opens the create-PR page, and `#110` came out of the same worktree.

PRs are listed whatever their state, each drawn in its state's [color](#pr-colors), the first included.

The branch list is the agent's recorded branch plus its worktree's HEAD reflog, in this priority order: the checked-out branch, the recorded branch, then the rest of the checkout history most recent first.

Everything about it degrades to the single-PR cell rather than to an error: an agent with no local work dir, a work dir git cannot read, a repository with no reflog, a branch with no PR, and a failed fetch all fall back to what the column showed before. Reading the branch history costs one `git rev-parse` per agent work dir and one `git for-each-ref` per *repository* -- worktrees of one repository share a branch list, so a board full of agents on one repo asks for it once.

The extra PRs ride along in the board's existing search query rather than costing a request per branch or per agent; the board pages that one query 100 PRs at a time, so the only round trip this can add is a page the wider match set needs.

Each branch is another clause in that one query, and GitHub refuses a query past a certain length, so the extra branches are capped twice: per agent, and board-wide by how long the query is getting. Recorded branches are never dropped -- only the extra ones are, evenly across agents, and the board reports how many when it happens. A board big enough to hit the cap therefore loses breadth in this column rather than its `CI` column.

That cap covers the query's length only. GitHub's search API separately returns at most its first 1000 results, and a wider query matches more PRs, so a very large board that already sits near that ceiling can be pushed over it. That truncates the fetch rather than failing it: the agents whose PR fell past the ceiling show `?`.

The reflog infers rather than records which branches belong to an agent: a branch checked out once in passing shows up, and git expires reflog entries after 90 days by default, so a long-idle branch drops out. Branches are read against the repository's actual branch list, so a tag or an abbreviated commit checked out along the way cannot take a slot from a branch that has a PR, and a branch that never became a PR contributes nothing at all.

##### PR colors

`pr_colors` colors each PR in the cell by its state, keyed by `OPEN`, `DRAFT` (an open draft PR), `MERGED` and `CLOSED`. As GitHub colors PR states, the [default settings](#default-settings) draw an open PR in `h71` (green), a merged one in `h135` (purple), a closed one in `h167` (red) and a draft in the default text color. Your table merges key by key over theirs; this one draws drafts gray and closed PRs in the default text color, and keeps the other defaults:

```toml
[plugins.kanpan.pr_colors]
DRAFT = "h244"
CLOSED = ""
```

- A color takes any of the forms the [`STATE` colors](#colors) take, and `""` is the default text color.
- kanpan checks the table at startup, before it takes over the terminal, and stops with a one-line `Error: ...` on an unknown key or a color urwid cannot draw.
- The colors never change the cell's text or links. A muted or stale row still greys out whole, and on the focused row each color is highlighted in its own hue, except a gray, which takes the plain highlight.
- `--format json` prints the cell in the same colors: `cells.pr.color` is the first PR's color, and a cell listing more than one PR carries each one's own in its entry in `cells.pr.runs`. Each `fields.pr.additional_prs` entry carries `is_draft`.

#### Pull requests from nested repositories

An agent can check out another repository inside its work dir and open pull requests from it. The `pr` column lists those after the agent's own, each repository named once ahead of its pull requests:

```
  NAME        STATE    PRS                                                     REPO
  mngr-msg    STOPPED  #2392, #2482 · default-workspace-template #1264, #1270  imbue-ai/mngr
  dev-bundle  STOPPED  +PR · default-workspace-template #1270                  imbue-ai/mngr-internal
```

`nested_repo_globs` names where those repositories live, as glob patterns relative to an agent's work dir. The [default settings](#default-settings) set it to:

```toml
[plugins.kanpan]
nested_repo_globs = [".external_worktrees/*"]
```

- Each matching directory that holds a `.git` entry, so a clone or a linked worktree, is read the way the agent's own worktree is: its checked-out branch plus its reflog's branches, under the GitHub repository its `origin` remote names. A directory with no `origin` on GitHub is skipped. Only local agents are read.
- The cell's first entry, the row's section and the `CI`, `CONFLICTS` and `UNRESOLVED` columns still describe the agent's recorded branch.
- Your list replaces the default one, and `nested_repo_globs = []` turns this off. A glob that is not a relative path inside the work dir, or that uses `**`, stops kanpan at startup with a one-line `Error: ...`.
- `--format json` gives each `fields.pr.additional_prs` entry a `repo`: the nested repository as `owner/name`, or `null` for a PR in the agent's own repository.
- The lookups ride the board's one search. Reading a nested repository costs the git calls an agent's own work dir does, plus one `git remote get-url`.

### Shell command data sources

Add custom columns backed by shell commands:

```toml
[plugins.kanpan.shell_commands.slack_thread]
name = "Find Slack thread"
header = "SLACK"
command = """
THREAD=$(find-slack-thread --channel project-mngr --search "$MNGR_AGENT_NAME")
if [ -n "$THREAD" ]; then
  echo "$THREAD"
fi
"""
```

Shell commands run once per agent in parallel. The stdout (trimmed) becomes the column value. Commands receive environment variables:

| Variable | Description |
|---|---|
| `MNGR_AGENT_NAME` | Agent name |
| `MNGR_AGENT_BRANCH` | Git branch (empty if none) |
| `MNGR_AGENT_STATE` | Agent lifecycle state |
| `MNGR_AGENT_PROVIDER` | Provider instance name |
| `MNGR_FIELD_PR_NUMBER` | PR number (from cached fields) |
| `MNGR_FIELD_PR_URL` | PR URL (from cached fields) |
| `MNGR_FIELD_PR_STATE` | PR state: OPEN, MERGED, or CLOSED (from cached fields) |
| `MNGR_FIELD_CI_STATUS` | CI status (from cached fields) |
| `MNGR_FIELD_<KEY>` | Display text for any other cached field, uppercased key (e.g. `MNGR_FIELD_COMMITS_AHEAD`) |

If your script consumes any `MNGR_FIELD_<KEY>` env vars, declare those keys in `inputs` so the cell is marked stale whenever the inputs it depends on are stale. When `inputs` is unset (default), the cell is treated as freshly produced.

```toml
[plugins.kanpan.shell_commands.pr_age]
name = "PR age"
header = "PR_AGE"
command = '''
if [ -n "$MNGR_FIELD_PR_NUMBER" ]; then
  echo "PR #$MNGR_FIELD_PR_NUMBER"
fi
'''
inputs = ["pr"]  # marked stale when the cached `pr` field is stale
```

### Label-backed columns

Add extra columns that read from agent labels:

```toml
# Column showing the agent's "blocked" label value
[plugins.kanpan.columns.blocked]
header = "BLOCKED"
# label_key defaults to the field key ("blocked") if omitted
label_key = "blocked"

[plugins.kanpan.columns.blocked.colors]
yes = "light red"
no = "light green"
```

Each entry defines a column keyed by the field key (e.g. `blocked`). The `label_key` specifies which agent label to read (defaults to the field key). Use `colors` to map label values to colors, in any of the forms the [STATE colors](#colors) take.

### Disabling a data source

Set `enabled = false` to disable a data source. Its cached fields are excluded from the board:

```toml
[plugins.kanpan.data_sources.github]
enabled = false
```

## Custom commands

Add to your mngr settings file (e.g. `.mngr/settings.toml`):

```toml
[plugins.kanpan.commands.c]
name = "connect"
command = "mngr connect $MNGR_AGENT_ID"

[plugins.kanpan.commands.l]
name = "event"
command = "mngr event $MNGR_AGENT_ID"
refresh_afterwards = true
```

Each entry defines a keybinding (the table key, e.g. `c`) that appears in the status bar. The command runs with three environment variables set for the focused agent: `MNGR_AGENT_ID` (its ID), `MNGR_HOST_ID` (the ID of the host it runs on), and `MNGR_AGENT_NAME` (its name). Both the id and the name are unique only per host, not globally: two hosts can hold same-named agents, and the same agent id can exist on multiple hosts (e.g. while an agent is migrated between hosts). Prefer `$MNGR_AGENT_ID` over `$MNGR_AGENT_NAME` for commands that target the agent, and use the full address `"$MNGR_AGENT_ID@$MNGR_HOST_ID"` when the command must resolve to exactly one instance. Custom commands override builtins when they share the same key. Set `enabled = false` to disable a builtin.

By default, custom commands run immediately on the focused agent. Set `markable = true` to make a command use dired-style batch marking instead: pressing the key marks agents, then `x` executes all marks at once. If any operation fails (including a builtin delete), the marks for the failed agents are kept so you can retry, and the failures are listed at the bottom of the board (alongside fetch errors) until the next execution.

```toml
[plugins.kanpan.commands.s]
name = "stop"
command = "mngr stop $MNGR_AGENT_ID"
markable = true
refresh_afterwards = true
```

Marked operations run several at a time, since marked agents are independent -- otherwise a batch costs the sum of its parts, which is painful for a command that waits on the agent (`mngr message` blocks until the agent accepts). Four run at once by default:

```toml
[plugins.kanpan]
batch_concurrency = 8   # or 1 to run them strictly one at a time
```

The footer counts finished work (`Executing 2/5`) rather than naming one operation, since several are in flight. Batch work runs on its own worker pool, so a slow batch never delays a board refresh.

### Prompting for a value

Set `prompt` to ask for a value before the command runs. Pressing the key floats a small bordered input in the middle of the board, captioned with the `prompt` text and titled with the agent it will act on; the text you type is passed to the command as the `MNGR_INPUT` environment variable.

```toml
[plugins.kanpan.commands.R]
name = "rename"
prompt = "new name: "
command = 'mngr rename "$MNGR_AGENT_ID" "$MNGR_INPUT"'
refresh_afterwards = true
```

- The input supports the same readline editing as the peek reply (`Ctrl-A`/`Ctrl-E`, `Ctrl-W`, `Ctrl-U`/`Ctrl-K`, `Option`/`Ctrl`+`←`/`→`).
- `Enter` runs the command. **An empty line is a valid submission** -- it is how you clear a value -- so `Esc` (or `Ctrl-C`) is the way to cancel. Cancelling runs nothing and changes nothing.
- The target agent is captured when the prompt opens, so a periodic refresh landing while you type cannot retarget the command.
- Pressing the key with no agent focused does nothing.
- Prompted commands carry a trailing `…` wherever their key is listed: the `?` overlay, and the footer belt in the case where the command overrides one of the keys the belt advertises.
- The prompt is modal. Board keys type into it, and clicks on the board are ignored while it is open, so the selection cannot move out from under the agent named in the title. The board's own highlight is not drawn meanwhile, which is why the title names the target.
- Always quote `"$MNGR_INPUT"` in your command. The value is passed through the environment rather than interpolated into the command string, but the command still runs under a shell, so an unquoted expansion is word-split and glob-expanded.
### Prompting once for many agents

Combine `prompt` with `markable` to answer once for a whole batch: press the key on each agent to mark it, press `x`, and the value you type is applied to every marked agent.

```toml
[plugins.kanpan.commands.M]
name = "message"
prompt = "message: "
command = 'mngr message "$MNGR_AGENT_ID" -m "$MNGR_INPUT"'
markable = "light cyan"
```

- The prompt opens when `x` executes, not when you mark, and names how many agents it covers.
- Mark different agents with different prompted commands and `x` asks for each in turn, one prompt per command, before anything runs.
- `Esc` at any of those prompts runs **nothing at all** and leaves the marks, so a batch is never half-applied.
- Failures keep their marks so you can retry, and a retry asks again rather than reusing the earlier answer -- the value may be exactly what went wrong, and the prompt is the only place you see what is about to be applied.
- `refresh_afterwards` is redundant here: the batch path always refreshes when it finishes.

### Example: a note per agent

A prompted command that writes an agent label, plus a label-backed column that displays it, gives you one free-form line against each agent:

```toml
[plugins.kanpan.commands.w]
name = "note"
prompt = "note: "
command = 'mngr label "$MNGR_AGENT_ID" -l "note=$MNGR_INPUT"'
refresh_afterwards = true

[plugins.kanpan.columns.note]
header = "NOTE"
```

Press `w` on an agent, type a line, press `Enter`; `refresh_afterwards` repaints the `NOTE` cell. Submitting an empty line blanks it.

**This is one note, not a set of tags.** A label holds a single value, so pressing the key again replaces what was there -- there is no adding a second value or removing one of several. Name it accordingly: calling it a tag promises set semantics the mechanism does not have.

For a *status* -- a small fixed vocabulary you want colored -- a prompt is the wrong tool, since you would retype the same few words. Bind each value to its own key instead, which needs no prompt at all:

```toml
[plugins.kanpan.commands.B]
name = "blocked"
command = 'mngr label "$MNGR_AGENT_ID" -l "status=blocked"'
refresh_afterwards = true

[plugins.kanpan.columns.status]
header = "STATUS"

[plugins.kanpan.columns.status.colors]
blocked = "light red"
review = "yellow"
```

Two `mngr label` behaviours to know about, neither specific to kanpan:

- **An empty value clears the display, not the label.** `mngr label` has no delete path, so an empty submission sets the key to the empty string. The cell blanks, but `--include 'has(labels.note)'` keeps matching that agent. Filter on the value (e.g. `labels.status == "blocked"`) rather than on presence.
- **Use a bare identifier as the label key.** Filter expressions are CEL, where a key containing a dash parses as subtraction and silently matches zero agents. `note` works; `my-note` does not.

## Column order

Control which columns appear and in what order:

```toml
[plugins.kanpan]
column_order = ["name", "state", "commits_ahead", "ci", "pr"]
```

Built-in column names: `name`, `state`. Data source field keys: `session_title`, `commits_ahead`, `pr`, `ci`, `conflicts`, `unresolved`, `repo_path`. Shell command field keys match their config key (e.g. `slack_thread`).

Each column is as wide as its widest cell. When the columns together are wider than the terminal, the widest one gives up the difference, down to its header's width at the least: its longer cells are cut and end in `…`, and every other column keeps its text. On a terminal too narrow even for that, the columns that do not fit are not drawn, starting from the right.

## Sections

The board groups agents into sections, each under a heading that counts its agents. You define the sections as rules; with none configured, the board uses the [default sections](#the-default-sections), which group agents by their PR.

A section is a table under `[[plugins.kanpan.sections]]`:

```toml
[[plugins.kanpan.sections]]
id = "WORKING"
title = "Working"
subtitle = "mid-turn or running background work"
when = 'state in ["RUNNING", "RUNNING_BACKGROUND"]'
color = "h40"
```

- **`id`** names the section in `section_order`, in header counts (`{section == "WORKING"}`) and in `--format json`.
- **`title`** is the heading. **`subtitle`** (optional) follows it after a ` - `, so this heading reads `Working - mid-turn or running background work (3)`.
- **`when`** is a CEL expression: an agent goes into the first section whose `when` holds for it.
- **`color`** (optional) colors the title, in any of the forms the [STATE colors](#colors) take. A heading has no color unless you give it one.

Setting `sections` replaces the [default sections](#the-default-sections). To keep some of them alongside your own, copy their tables from `mngr kanpan --print-default-settings`.

### What a rule reads

A rule reads what `mngr list --include` reads about an agent, under the same names: `state`, `labels.<key>` and its `project` shorthand, `host.provider`, `host.state`, `type`, `turn_end`, `background_tasks`, `plugin.<harness>.waiting_reason`, `age`, `idle` and the rest of [`mngr list`'s available fields](../mngr/docs/commands/primary/list.md#available-fields). On top of those it reads three things the board adds:

- `fields.<column>`: the structured value behind a column, e.g. `fields.pr.state == "OPEN"` or `fields.commits_ahead.count > 0`.
- `cells.<column>.text`: the text a data source's column shows, e.g. `cells.ci.text == "failure"`.
- `is_muted`: whether you muted the agent with `m`.

The `STATE` column's cell is not among the `cells`: it is drawn after the rules run, so a rule over `cells.state` matches no agent. Read the fields it is built from instead, such as `state` and `turn_end`.

Use a single-quoted TOML string for `when`, since CEL strings take double quotes.

An agent that has no value for a column or label a rule names does not match it. Guard a member that can be null or absent with `has()`, as `mngr list` does: `turn_end` is null while a turn is open, and `plugin.claude.waiting_reason` is absent unless the agent is waiting on something.

```toml
when = 'has(turn_end.kind) && turn_end.kind == "FAILED"'
when = 'has(plugin.claude.waiting_reason) && plugin.claude.waiting_reason == "PERMISSIONS"'
```

A rule that cannot be evaluated for an agent, such as an unguarded `turn_end.kind == "FAILED"` on an agent mid-turn, does not hold for it. kanpan logs one warning per such rule, not one per agent, but the board shows nothing while it holds the terminal: run `mngr kanpan --format json`, which prints the warning to stderr, to check a new rule.

`age` and `idle` are counted as of the board's last [refresh](#refresh-behavior), so a rule such as `idle > 3600.0` moves an agent when a refresh finds it past the hour.

### Matching order and display order

Sections have two orders:

- **Matching order** is the order you write the `[[plugins.kanpan.sections]]` tables in. It only matters for an agent more than one rule holds for: the agent goes into the first.
- **Display order** is where the sections sit on the board, top to bottom. `section_order` sets it as a list of ids; without it, the sections you set display in matching order.

So a section can win an agent early and still display last. The defaults do exactly that with Muted.

### Agents no rule matches

An agent no rule holds for goes into the built-in `OTHER` section, headed `Other - no section matched`, so no agent drops off the board for want of a rule. To title those agents yourself, end your sections with a catch-all (`when = "true"`). `OTHER` displays last unless `section_order` lists it elsewhere, and `sections` cannot define it. `sections = []` puts every agent under Other.

### Hiding a section

`section_order` is the complete list of sections the board shows: a section left out of it is hidden, along with its agents. Omitting `MUTED` from the default order, for example, hides muted agents. `OTHER` is the exception: it shows whenever it has agents. Header counts and `--format json` cover only the sections the board shows.

### Example: what needs you

```toml
[plugins.kanpan]
section_order = ["NEEDS_YOU", "WORKING", "IDLE", "MNGR"]

[[plugins.kanpan.sections]]
id = "NEEDS_YOU"
title = "Needs you"
when = 'state == "WAITING" || (has(turn_end.kind) && turn_end.kind == "FAILED")'
color = "h220"

[[plugins.kanpan.sections]]
id = "WORKING"
title = "Working"
when = 'state in ["RUNNING", "RUNNING_BACKGROUND"]'
color = "h40"

[[plugins.kanpan.sections]]
id = "MNGR"
title = "mngr"
subtitle = "everything else"
when = 'labels.project == "mngr"'

[[plugins.kanpan.sections]]
id = "IDLE"
title = "Idle"
when = 'state in ["STOPPED", "DONE"]'
color = "h244"
```

An agent waiting on you, or whose last turn failed, is under Needs you whatever its project, and one mid-turn is under Working. Of the rest, the `mngr` project's agents are under mngr, matched ahead of Idle but displayed after it, and other projects' stopped and finished agents are under Idle. An agent in none of these, such as a `REPLACED` one from another project, is under Other.

### Sorting the rows

`sort` orders the agents in each section. It takes `mngr list --sort`'s syntax and gives the same order: comma-separated CEL expressions over [what a rule reads](#what-a-rule-reads), each optionally followed by `asc` (the default) or `desc`. The default is `create_time`, oldest first, as in `mngr list`.

```toml
[plugins.kanpan]
sort = "idle desc, name"
```

This puts the agent idle longest at the top of each section. An agent a key has no value for, such as one with no recorded activity for `idle`, goes last in either direction. Agents the keys rank equal stay in name order, so rows keep their places from one refresh to the next.

### The default sections

The default sections group agents by their PR. They ship in the [default settings](#default-settings) as a `sections` list and a `section_order`, with the color of each heading; `mngr kanpan --print-default-settings` prints them all:

```toml
[plugins.kanpan]
section_order = ["PR_MERGED", "PR_CLOSED", "PR_BEING_REVIEWED", "PR_DRAFT", "STILL_COOKING", "PRS_FAILED", "MUTED"]

[[plugins.kanpan.sections]]
id = "MUTED"
title = "Muted"
when = "is_muted"
color = "dark gray"

# ... then PRS_FAILED, PR_MERGED, PR_CLOSED, PR_DRAFT and PR_BEING_REVIEWED ...

[[plugins.kanpan.sections]]
id = "STILL_COOKING"
title = "In progress"
subtitle = "no PR yet"
when = "true"
color = "yellow"
```

Muted is matched first, so a muted agent is under Muted whatever its PR, and displayed last. `fields.pr` holds the PR on the branch mngr recorded for the agent (see [the PRS column](#the-prs-column)); an agent without one, or with only a `+PR` link, falls through to `STILL_COOKING`.

Your `sections` and `section_order` are layered over these defaults as one unit:

- **`section_order` alone** reorders or hides the default sections without redefining them:

  ```toml
  [plugins.kanpan]
  section_order = ["STILL_COOKING", "PR_DRAFT", "PR_BEING_REVIEWED", "PR_MERGED", "PR_CLOSED", "MUTED"]
  ```

- **`sections`** replaces the default sections, and the default `section_order` goes with them: your sections display in the order you wrote them, or in your own `section_order` if you set one.

`sections` is a list, so yours replaces the default list whole rather than merging into it. To recolor one default heading or change one rule, copy every `[[plugins.kanpan.sections]]` table from the printed file and edit the copy, and copy the `section_order` line with them to keep the default display order.

### Configuration errors

kanpan checks `sections`, `section_order` and `sort` at startup, before it takes over the terminal, and stops with a one-line `Error: ...` when a section is missing `id`, `title` or `when` or has an unknown key, two sections share an id, a section is named `OTHER`, a `when` is not valid CEL, a `color` is one urwid cannot draw, `section_order` names a section that does not exist or lists one twice, or `sort` is not a valid sort.

## Refresh behavior

Kanpan uses two refresh strategies:

- **Full refresh** (manual 'r' key, periodic 10-minute timer): runs all data sources. Only one can be in flight at a time -- pressing 'r' while a refresh is running is ignored.
- **Local refresh** (after push, delete, custom commands, attach, and a peek reply whether or not it was delivered, plus on a timer if you set one): runs every local data source -- `session_title`, `repo_paths`, `git_info`, and any label-backed column -- and carries the rest (PR, CI, shell columns) forward from the previous snapshot. Label-backed columns being local is why `refresh_afterwards` on a command that writes a label repaints that label's column.

An action's refresh is held, not dropped, when one is already running: the fetch in flight was started before the action, so it cannot show what the action changed, and a second one runs as soon as it lands. So the board always catches up with an action you took, whatever the refresh timing happened to be. A held outcome message waits for that second refresh too, keeping the message and the rows it describes together. A periodic full refresh that lands mid-fetch is skipped for that interval and resumes on the next one.

Both are configurable:

```toml
[plugins.kanpan]
# Seconds between periodic full refreshes (default 10 minutes)
refresh_interval_seconds = 600.0
# Seconds before retrying after a failed full refresh
retry_cooldown_seconds = 60.0
# Seconds between periodic local refreshes (default 30 seconds); 0 runs them
# only in response to an action.
local_refresh_interval_seconds = 30.0
```

### Keeping the board live

A local refresh runs every `local_refresh_interval_seconds`, so `STATE`, `commits_ahead` and any header count over them describe the fleet as it is rather than as the last full refresh found it. Shorten the interval to watch a count move in something close to real time:

```toml
[plugins.kanpan]
local_refresh_interval_seconds = 5.0
header_status = 'Running: {state == "RUNNING"}'
```

Set it to `0` to go back to refreshing only when you act. That is the way to turn the timer off -- TOML has no null, so a setting that is on by default needs a value that means off, and zero arms no alarm rather than one that is always due. A negative interval is rejected.

What to weigh in choosing one: a refresh costs roughly a second per few dozen agents and is spent whether or not anything changed. The default trades a small share of an idle board's time for columns that are seconds rather than minutes old; a few seconds an interval keeps a count live at the cost of the board reading the agent list almost continuously.

The interval is a floor, not a promise. A tick that lands while the previous refresh is still running is skipped rather than queued, so an interval shorter than a refresh takes settles into back-to-back refreshes instead of a growing backlog. A refresh that finishes inside its interval leaves the columns under two intervals behind; a slower one stretches that in step with itself, so a slow data source costs you freshness rather than piling work up. These refreshes run on their own worker, so a slow data source in one delays neither the periodic full refresh nor an action's repaint; only the agent listing is taken one refresh at a time, so either waits out a listing already under way.

A header count is only ever as fresh as the columns it reads. `{state == "RUNNING"}` and `{fields.commits_ahead.count > 0}` ride this timer, but `{cells.ci.text == "failure"}` still moves at the GitHub source's cadence, since remote sources sit these refreshes out.

The `Errors:` block at the bottom of the board belongs to the full refresh for the same reason: a tick has trouble of its own to report -- a provider that will not answer counts against it as much as against a full refresh -- but taking its list would drop what a remote source reported, which only the full refresh can put back. So a tick that goes wrong leaves the board exactly as it was -- no error row, no spinner, nothing at all. At a few seconds an interval, anything else would be noise. Trouble that persists still reaches the board within `refresh_interval_seconds`, since the full refresh does report the fetch errors it runs into, and what it reported stays up across these ticks. Every other refresh, timed or asked for, replaces the block: one that lands with the errors it ran into, if any, and one that fails with that one failure. So the block describes the last of those refreshes, and the retries after a failure never pile up rows.

## Staleness

Cells whose underlying value is older than `staleness_threshold_seconds` are rendered in dark grey to signal that the value may be out of date.

```toml
[plugins.kanpan]
# Cells older than this are rendered greyed-out. If unset (the default),
# resolves to 90% of refresh_interval_seconds, so a value that was not
# updated by the most recent refresh cycle shows as stale.
# staleness_threshold_seconds = 540.0
```
