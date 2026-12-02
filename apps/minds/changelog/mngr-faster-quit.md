Quitting the app no longer ends with its backend being killed. The backend needed about 8 seconds to stop and the shell killed it after 5: on one developer machine 105 of the 108 quits in its logs ended that way. A stop now takes 5 to 6.5 seconds there, and the shell waits 10.

- The backend stops `mngr forward` alongside the rest of its teardown, where it waited up to 3 seconds for it before doing anything else. The two seconds the latchkey forward and the doorway are given are counted from where their stops begin, where they were counted from the end of the wait for everything else.

- The backend's exit no longer waits out the rest of a three-second poll of the watcher that ends it when the app dies, nor do the mngr processes it runs (see the `mngr` entry).

- A workspace that stops answering while the backend is shutting down is not started again. The probes go through the forward the shutdown stops, so their failures read as a stuck workspace, and the start that was dispatched outlived the app and brought a stopped workspace's container back up.

- A sync pass in flight when the app quits ends at its next step, where the quit waited for the whole pass and each of its rounds of calls to Imbue Cloud.

- The shell gives the backend 10 seconds to stop before it kills it, where it gave 5. What is left of a stop is mostly the Python interpreter's own shutdown, 1.5 to 3.5 seconds of it.
