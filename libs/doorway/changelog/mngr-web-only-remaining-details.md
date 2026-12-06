A machine's doorway is held to a share of the memory the machine keeps outside its workspace's container, so one large transfer through its gateway can no longer starve the rest of the machine.

- The package's unit sets `MemoryMax=384M` (with no swap): past it the kernel kills the doorway alone and systemd starts it again within seconds. It also sets `OOMScoreAdjust=1000`, so that if the machine runs out of memory anyway the doorway is killed ahead of the workspace's sandbox.

- A machine's gateway reads request bodies of at most 16 MiB, down from 512 MiB, and answers a larger one a 413, so a git push through the gateway whose packfile is larger fails on a machine. The gateway uses 10 to 12 times a request body's size while it handles it, so a larger one would have the doorway killed at the limit. A response costs twice its size and has no limit of its own: a download of more than about 150 MiB through the gateway ends with the doorway restarted. The doorway of the user's computer keeps 512 MiB.

- A request the machine sends to several of the user's desktops at once (`X-Latchkey-Device: *`, or a list that names more than one) may carry at most 1 MiB, and so may each desktop's response: a longer request is answered a 413 and reaches no desktop, and a desktop that answers more is an entry with an `error`. A request for one desktop is streamed as before and has no limit.
