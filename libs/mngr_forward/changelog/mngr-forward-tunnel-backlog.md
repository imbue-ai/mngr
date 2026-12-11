`mngr forward` on macOS no longer turns away requests when a page opens many connections to one remote agent at once.

- Each SSH tunnel's local socket queued only 8 waiting connections. On macOS, a connection that found the queue full was refused before the tunnel saw it. A page that drew many items at once, each loading its own image and data, lost some of those requests with a 503, and kept broken images until it was reloaded. The queue now takes the system's maximum (128 on macOS). Linux was not affected, because a full queue there makes the connection wait.

- An HTTP request whose connection to the tunnel fails to open is now re-dialed up to twice (at once, then after half a second) before the proxy gives up. A failed open never sent the request, so this is safe for every method, and it covers bursts larger than the queue.

- A request refused by this device's own end of a tunnel now has its own reason, `LOCAL_TUNNEL_REFUSED`, in both the `system_interface_backend_failure` envelope and the 503's `X-Mngr-Forward-Reason`. It means the failure is on this device, passes on its own, and the backend was never contacted. Before, it read as `CONNECT_ERROR` / `NOT_ANSWERING`, as if the agent's backend were unreachable. The proxy logs it as a warning.
