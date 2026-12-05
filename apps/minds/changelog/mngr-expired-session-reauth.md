An Imbue Cloud sign-in that has expired (the connector refuses to refresh the session) is now treated as "sign in again", not as a raw `mngr` error.

- A create that fails because the session expired says "Couldn't create <name>. Your Imbue sign-in has expired. Sign in again, and it will be created as you asked." It offers "Sign in and retry" in place of Retry, which retries the same create once the sign-in lands, and it is no longer reported as an error.

- The sync pass and the share handler recognize the expired session by the plugin's error class instead of matching its message, and backup setup no longer retries it. The share panel reads a rejected access token as "sign in again", as the settings page already does.
