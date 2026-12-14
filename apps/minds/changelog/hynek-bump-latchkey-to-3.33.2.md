- The bundled latchkey moves to 3.33.2, which fixes the browser sign-in to Linear (it now reaches the API key form through the workspace's preferences, since the form's direct URL stopped working) and has the gateway stream a request's body to `curl` instead of holding it in memory for as long as the response takes.

- Granola's permissions are described as what they now cover: searching meetings and transcripts as well as listing and reading them.
