Fixes to a workspace's Updates tab, found by running updates end to end against a dev env.

- A new workspace's Updates tab names its version within seconds of the workspace coming up. The desktop asked a workspace for its status once as it started and again five minutes later, and the tab read "Version unknown" in between.

- Until a workspace's update state has been read, the tab says "Checking for updates" with nothing to press, where it drew "Version unknown" with "Schedule update" and "Update now".

- A workspace scheduled to update to a version its owner named is no longer offered "Schedule update" for the supported version when it is already on that version or past it.

- A client that knows no update feed leaves a workspace the feed address it holds, where opening the workspace from such a client cleared it and the workspace stopped reading its release channel.
