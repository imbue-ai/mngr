- The web build of the front end is built for `/web` (`vite.web.config.ts`), where the connector now serves it in place of the old web client. Its page, its routes and its sign-in links are under that base.

- In a browser, the web build's store of remembered keys holds the keys and nothing else: it no longer makes the two stores the old web client kept beside them. A browser that already holds that database opens it as before, and keeps the old stores unread.

- The web's types for `POST /hosts/claim` (`frontend/connector/front_end_api.json`) require the record's encrypted part and the initial data, as the connector now does.

- The deployment test of `/web` (`deployment_tests/test_web_chrome.py`) drives the web build's account gate: setting the master password, reaching the home page, and unlocking from a fresh browser with a wrong password and then the right one.

- Comments and docs no longer point at the owner-exec client, which is deleted: the stream of a command run on the user's computer is described by its own shape (`docs/latchkey-permissions.md`), the lock on a workspace's `authorized_keys` names the share gateway's removal of retired visiting-agent key lines as its other holder, and `docs/overview.md` and the glossary say that a visiting agent works through the share gateway and no longer name an exec channel in a workspace.

- `docs/deploy/ops/services.md` lists `apps/minds/frontend` among what a connector deploy ships, in place of the old web client's directory, and `docs/deploy/next_deploy.md` lists what to check of the swap after a connector deploy.
