- The deployment tests' per-test env (`ephemeral_env`) is destroyed when its deploy fails, where the destroy ran only after a deploy that succeeded. A deploy creates the env's Modal environment, Neon project and SuperTokens app first and rolls nothing back, so each failed deploy left an env behind.

- The environments reference says that a dev or ci env is destroyed from its name alone, and the testing overview lists the `cleanup-minds-ci-envs` job, which now fails when it cannot destroy a stale ci env.
