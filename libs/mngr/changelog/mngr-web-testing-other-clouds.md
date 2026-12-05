- The generated command docs follow the Imbue Cloud plugin: `imbue_cloud auth` lists its new `refresh-identity` command.

- Tests: a tmux session's cleanup no longer fails its test when listing the session's panes takes longer than five seconds; like the cleanup's other tmux steps, a slow one is skipped and the rest of the cleanup runs. `test_cleanup_dry_run_with_real_agent`, which failed in CI that way, is marked flaky.
