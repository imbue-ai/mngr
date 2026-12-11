- The bundled latchkey moves to 3.33.1, which fixes the cookie-capture sign-in for a login URL that permanently redirects (to `www`, say), reports a `curl` that could not be started instead of crashing, and no longer ends on a sign-in that fails before its OAuth callback arrives.

- Latchkey's new built-in `google-chat` service is hidden for now: it is absent from the connectors page and the permission dialog, and agents do not see it.
