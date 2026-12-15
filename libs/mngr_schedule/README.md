# mngr-schedule

Run AI agents on a schedule.

A plugin for [mngr](https://github.com/imbue-ai/mngr) that adds the `mngr schedule` command for scheduling recurring invocations of `mngr` commands (even on remote providers)

## Overview

`mngr schedule` lets you set up cron-scheduled triggers that automatically run `mngr` commands (create, start, message, exec) at regular intervals -- for example, a nightly code review agent or a periodic test runner.

## Usage

```bash
# Add a nightly agent that runs at 2am in modal
mngr schedule add --command create --args "--type claude --message 'review recent PRs' --provider modal" --schedule "0 2 * * *" --provider modal

# Pin the timezone the cron is interpreted in (modal only). Without --timezone,
# the schedule uses the deploying machine's local timezone, so the fire time
# depends on where you deployed from.
mngr schedule add --command create --args "..." --schedule "0 0 * * *" --timezone America/Los_Angeles --provider modal

# Add a named trigger that runs locally
mngr schedule add nightly-test-checker --command create --args "--message 'make sure all tests are passing'" --schedule "0 3 * * *" --provider local

# List all active local schedules
mngr schedule list --provider local

# List all modal schedules including disabled ones
mngr schedule list --provider modal --all

# Update an existing trigger
mngr schedule update my-trigger --schedule "0 4 * * *"

# Disable a trigger without removing it
mngr schedule update my-trigger --disabled

# Test a trigger by running it immediately
mngr schedule run my-trigger

# Remove a trigger
mngr schedule remove my-trigger

# Remove multiple triggers without confirmation
mngr schedule remove trigger-1 trigger-2 --force
```

## Subcommands

Run `mngr schedule <subcommand> --help` for more details on each subcommand:

- **`add`** -- Create a new scheduled trigger
- **`remove`** -- Remove one or more scheduled triggers
- **`update`** -- Modify fields of an existing trigger
- **`list`** -- List scheduled triggers
- **`run`** -- Execute a trigger immediately for testing

## Packaging code for remote execution

Running `mngr` commands in a scheduled environment like Modal requires four things to be available in the Modal Function execution environment:

1. The `mngr` CLI itself.
2. For the `create` command: the target project code the agent will run (or it must be supplied via the command, e.g. `--snapshot <snapshot-id>`).
3. The environment variables and files the command refers to.
4. The `mngr` configuration.

The `mngr schedule` plugin handles all of these automatically. The sections below describe how.

### 1. `mngr` CLI availability

The function's base image is built from the `mngr` Dockerfile, which already includes `mngr` and all its dependencies. When `mngr` is installed from a source checkout, the image gets that checkout's committed files at `HEAD`, without its git history. Each `RUN`, `COPY` or `ADD` step of the Dockerfile, with the settings such as `ENV` and `ARG` just before it, is one cached Modal image layer. Modal reuses a layer across deploys in the same workspace until its instructions, the files it copies or an earlier layer change. From a source checkout, a deploy of a new commit rebuilds only the layers from copying in `mngr`'s source on; when `mngr` is installed from PyPI, every layer is reused, including the one that installs `mngr`. The first deploy of each UTC month in a Modal workspace rebuilds every layer, which refreshes the base image, the system packages and tools, and a PyPI-installed `mngr`; to rebuild every layer sooner, set `MODAL_FORCE_BUILD=1` for the deploy. Your project is then layered on top: it is packaged and extracted into the container at a configurable path (default `/code/project`, set by `--target-dir`), which becomes the working directory.

### 2. Code availability for `create` commands

`mngr schedule add` packages the project it is run from:

- Inside a git repository, it packages the commit at `HEAD` with its git history. Uncommitted changes are left out.
- Outside git, it packages the whole folder. `mngr create` takes its source from the git repository it runs in, so a scheduled `create` there needs a source named with `--from` in its args.

The project needs no files of its own for this, and no remote. A GitHub origin is packaged as its `https://github.com/<owner>/<repo>` URL, without any credentials in it; any other origin is left out. Each deploy packages `HEAD` again, and reuses the previous package when neither `HEAD` nor the packaged origin has changed.

Without a GitHub origin, the agents a `create` schedule makes get the project label `project`, after the folder the package is extracted into. Pass `--project <name>` in `--args` to set it.

#### Auto-merge at runtime

With `--auto-merge` (off by default), the scheduled function fetches and merges the latest code of a branch from the project's origin before each run, so the agent works with up-to-date code. The branch is the one checked out when you deploy, or the one given by `--auto-merge-branch <branch>`.

Auto-merge needs:

- An origin remote on GitHub.
- `GH_TOKEN` in the deployed environment (via `--pass-env` or `--env-file`).

`mngr schedule add --auto-merge` checks both before it packages anything. Auto-merge is for the Modal provider only; the local provider rejects `--auto-merge`.

### 3. Ensuring environment variable and file availability for remote execution

The `mngr schedule` plugin automatically forwards any secrets and files required by the scheduled create or start commands. The "message" and "exec" commands need no files or environment variables.

### 4. Ensuring `mngr` configuration availability for remote execution

The `mngr schedule` plugin automatically syncs the relevant `mngr` configuration into the execution environment. This includes much of the data in `~/.mngr/` (except your own personal SSH keys, which are never transferred).

So that you can connect to the newly created agent, `mngr schedule add` automatically includes your SSH key as a known host for "create" and "start" commands.
