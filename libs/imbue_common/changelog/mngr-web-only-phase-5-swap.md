Removed `imbue.imbue_common.owner_exec_client`, its tests and its copy of the owner-exec test cases (`owner_exec_vectors/`). The in-container owner-exec daemon it signed requests for is deleted from the workspace template, and nothing called the client.

`httpx2` is no longer a dependency of `imbue-common`: that client was its only user. A project that imports `httpx2` declares it itself.
