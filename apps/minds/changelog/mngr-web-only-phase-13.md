- The doorway is on by default on every tier: this computer's gateway runs as the doorway, and a new workspace's machine runs it, unless an install's `use_local_doorway` or a create's `use_doorway` says otherwise. The create form's "Run this workspace's machine on the doorway" switch is gone; the API keeps `use_doorway`.

- Imbue Studio moves each existing remote machine it provisions onto the doorway. A machine whose container still reaches its gateway over the reverse tunnel keeps its software, and its workspace shows "Recreate to update" with a card that explains why and a "Copy the prompt" button whose text, `/migrate-workspace from <name>`, the owner pastes to the agent of a new workspace.

- On the web, an account whose desktop seen in the last fourteen days is older than 0.11.0 is refused with a notice naming the version and the date, until that computer updates. The minimum is `[web_workspaces] minimum_desktop_version` in a tier's `deploy.toml` (`"0"` turns the gate off), which the deploy pushes to the connector.

- Fixed: a doorway answer padded to the doubled size is no longer accepted; only the one size `paddedSizeOf` gives is.
