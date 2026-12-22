- Quitting Imbue Studio no longer leaves its Python backend running. When the backend did not stop within the 10-second grace, the app killed only the `uv run` wrapper, and the backend under it kept running with no app attached. The backend now runs in a process group of its own, and the kill reaches the whole group.

- On a network that does not answer SSH, the backend's shutdown no longer waits for its SSH connects to workspaces to time out. Each connect still in flight gives up as soon as the shutdown begins, so the backend can finish inside the app's grace.

- A backend could hang forever after a quit when several of its SSH connects started at once (see the mngr changelog). It now exits.
