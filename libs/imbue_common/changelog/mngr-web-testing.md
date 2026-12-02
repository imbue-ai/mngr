An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is what the entry of `mngr-master-password` and those of the phases under it in this directory describe. Where they meet `main`:

- The `crypto` extra lists no `httpx2`. `main` moved that dependency into the extra for `owner_exec_client`, which these branches remove.

One change is this branch's own: the trailing comments ratchet no longer counts a `#name` that runs up to a string literal's closing quote, such as the last id of a CSS selector or a tmux format token. It is not a comment, and a string that ended in one was counted as a comment after code.
