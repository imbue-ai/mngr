Requests from a workspace page that opens many connections at once no longer fail on macOS. The workspace connection (`mngr forward`) queued only 8 waiting connections per remote workspace and refused the rest, so a burst of permission cards in a chat could show broken icons and raw scope names until the page was reloaded.

When this device's end of that connection does turn a request away, Imbue Studio now treats it as a short wait: the workspace frame keeps its loading spinner, with no advice to restart Imbue Studio.
