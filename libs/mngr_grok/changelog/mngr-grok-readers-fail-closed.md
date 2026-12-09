- `mngr message` refuses `/multiline` (`/ml`), `/compact-mode`, `/minimal`, `/vim-mode` and `/settings` with its aliases, in any letter case: mngr cannot drive grok in the mode they switch to. Run them from `mngr connect`, and switch the mode back off before mngr sends again.

- mngr refuses to press Ctrl+D, which quits grok like Ctrl+Q.
