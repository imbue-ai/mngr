- A machine's gateway reads request bodies of up to 32 MiB (was 16 MiB), and still answers a larger one a 413. The unit's memory limit stays at 384 MiB. Doorway 0.1.3 carries the change.

- The limit follows from a new measurement on a machine with latchkey 3.33.1, which streams responses and copies a request's body less: a request costs the doorway 3 to 4 times its body (was 10 to 12), and a response nothing that grows with its size, so a 2 GB download peaks near 85 MiB where a 200 MiB one had the doorway killed. The README's "The machine's package" has the figures.

- The doorway's tests hold it to a response that reaches an agent while the service is still sending it, and to a transfer that fails partway ending as a cut connection.
