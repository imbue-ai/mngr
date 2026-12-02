What a desktop and a pool bake need for the signed path from the web client (`specs/web-desktop-consolidation/phase_9_signed_path.md`).

- `mngr latchkey forward` takes `--signed-listener-port` beside `--gateway-port`: the loopback port of the signed listener of the doorway the caller runs as the gateway. Every agent wired to that gateway through a reverse tunnel then gets a second one, from port 1990 of its own loopback (`AGENT_SIDE_SIGNED_LISTENER_PORT`), set up and removed with the first. Without the flag nothing changes, and the two flags cannot name one port. `LatchkeyForwardSupervisor` takes the port as `signed_listener_port`.

- `remote/doorway_owner.py` gains `set_web_access_by_operation`, which sends a machine's doorway `POST doorway/v1/machine/web-access` to open or close its signed listener for a host, and `parse_signed_listener_status` for what a doorway says of that listener. A doorway that serves nothing at the path is a `DoorwayOperationNotServedError`.

- `install_doorway_on_new_machine` marks a machine for the doorway, installs the doorway's package and sends the machine its docker bridge address, with no key and no listen password, for whatever creates a machine before any desktop reaches it. A provisioning pass does what it did.
