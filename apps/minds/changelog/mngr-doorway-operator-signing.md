- The doorway's apt repositories are signed and published from a person's machine, and no workflow holds a credential of either. A release operator adds a release's packages to the pool with `just doorway-release-add <run id>` and, once the promotion pull request has merged, signs and publishes with `just doorway-release-publish`, from a clean checkout at the tip of `main`; a developer publishes a development build with `just doorway-dev-publish`. Merging an edit of `[doorway_channels]` in `release-channels.toml` publishes nothing by itself.

- A web pin moves to a template that names a doorway only once its channel's suite serves that doorway, so a channel's doorway is promoted and published before the pull request that moves its web pin is opened.

- The doorway repository's setup, the release runbook's step 9c, the Vault layout and the next-deployment queue describe that flow: the one-time setup is the `apt-mirror-dev` bucket and its token alone, the key ceremony puts the subkey in use at `secrets/minds/production/doorway-apt/SIGNING_KEY`, and the `minds-release` environment needs no branch rule for the doorway.

- The doorway repository's setup has the key ceremony as one command, `scripts/doorway_apt_keys/create.sh release <directory>`, and says what the operator does with the file it leaves.
