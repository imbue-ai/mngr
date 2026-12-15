- A machine's gateway reads request bodies of up to 64 MiB (was 32 MiB), and still answers a larger one a 413. The unit's memory limit stays at 384 MiB. The doorway is version 0.1.5, which carries the change: 0.1.4 is released, and keeps 32 MiB. Nothing is released by this change.

- The limit follows from a measurement on a machine with latchkey 3.33.2, which streams a request's body into curl: a body with a stated length costs the doorway about one and a half times its size and a chunked one about twice, where both cost 3 to 4 times. The README's "The machine's package" has the figures.
