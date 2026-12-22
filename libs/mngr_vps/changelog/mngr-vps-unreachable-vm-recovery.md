- Fixed: a cloud VM (aws, gcp, azure) that is up but does not answer over SSH, such as one that has run out of memory, stays in `mngr list` as `UNKNOWN` with its agents, read from the provider's state store. It used to be left out of an otherwise error-free listing, which consumers read as the host being gone. A VM this machine holds no key for is still left out.

- Fixed: `mngr stop --stop-host` on such a VM stops the instance through the cloud API alone and records the stop in the state store, so a stop followed by `mngr start` power-cycles a machine that no longer answers. It used to fail because the host record could not be read. Providers supply the stop through a new `_force_pause_cloud_instance` hook, which defaults to the ordinary pause.

- Changed: a command pays an unanswering VPS's connection timeout once. A host lookup no longer reads every VPS again for a host whose VPS just failed to answer.
