New logs for a docker provider whose daemon is reached over `ssh://`:

- When building its docker-py client fails, a debug line records the exception class, whether the failure came during API version negotiation (after the SSH connect succeeded), and whether the connection the failed build dropped was released. A failed build that got past the SSH connect and leaves that connection unreleased is numbered, and is logged at info the first time and at every doubling after that (1, 2, 4, 8, ...), so a daemon that keeps failing every discovery poll leaves a few info lines rather than one per poll.
- When the provider is closed, a line records whether the client's SSH transport was still active and whether it ran through a `ProxyCommand`. It is at debug when the transport is active and at info when it has already ended or is gone. If closing raises a paramiko `SSHException`, its class is logged at info before it propagates.

No host names, addresses or `ProxyCommand` strings are logged.
