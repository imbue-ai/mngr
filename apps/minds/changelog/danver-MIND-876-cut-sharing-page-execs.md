The Sharing page waits on fewer runs of `mngr exec` inside the workspace (MIND-876). Each run is a fresh `mngr` process, and against an Imbue Cloud workspace it costs several seconds (7 to 9 s measured on staging). Every workspace on a released template (`minds-v0.10.8` and older) has its share state read and written this way.

- Opening the page reads the workspace once. Its two opening reads, the quick one that draws the list and the full one that also asks Imbue Cloud, share one exec where they made one each.

- Turning sharing on writes the workspace in one exec when the page read it within the last minute; otherwise it reads the workspace first, as before. Each readiness poll that finds the link not live yet still reads the gateway's status.

- Adding or removing a person is one exec when the backend knows the grants document the workspace holds: the write lands only while the workspace still holds that document. If the workspace changed it since (its gateway turns an invitation into an account on the first visit), the same exec reads the new document back, and the save checks it and writes in a second exec, as before.

- Turning sharing off clears and reads the workspace in one exec, where it took one to clear and another to read the grants back.

What the page shows, and when, is unchanged, and so is how it reports a workspace it cannot reach or whose grants it cannot read.
