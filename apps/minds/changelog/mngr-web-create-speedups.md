Creating a workspace from the web client is about three times faster: about 20 seconds from the click on Create to the workspace's first page on a dev environment, where it took about a minute. The connector and the workspace template changed for this as well.

- The tab asks for a machine at the click, with no reads from the connector first. The new workspace's name is checked against the lists the page already holds, and the connector refuses a claim whose name another workspace took since (`name_taken`): a default name (`workspace-N`) is then chosen again and claimed once more, and any other ends the create. The workspace's key is sealed under the account key the tab holds, and its update settings are the account's as read when the form opened.

- The claim answers the workspace's address, so the tab asks the workspace itself whether it is up, several times a second, in place of asking the connector every three seconds.

- The creating page loads the workspace under its cover as soon as the workspace's gateway answers, while the tab's own checks of the create still run. A create that fails those checks takes the cover down and returns to the creating page, which says what went wrong at once.

- The cover over a new workspace lowers as soon as the workspace has its first page on screen, on the desktop too. It no longer says "Your workspace is ready!" for a second and a half first; a workspace created with an app still says it and waits for Continue.

- The web's creating page shows a checklist ("Create your keys", "Start your workspace", "Set up encryption", "Connect") in place of the line naming the step, brought in by a five-second opening for a create the page was opened for. It is only something to read: the page moves on when the create does. The bar expects a create to take about 20 seconds and keeps moving, ever more slowly, when a step runs long.

- A web create that ends because its name is taken says that another workspace already has its name, and to check the workspaces list and create it again from home if it is not there.

For callers of the web test helpers in `imbue/minds/testing.py`: `create_workspace_from_web` is built from `submit_web_create_form` and `wait_for_web_create`, which returns when the workspace opens; `wait_for_web_create_to_end` also waits for the cover to lower and raises a create's failure with the sentence the client showed; and `release_account_pool_hosts_best_effort` takes the connector's URL. The checked-in connector API description (`frontend/connector/front_end_api.json`) carries the new wording of `POST /hosts/claim`. The WSL browser installer test retries its container's package install up to three times.
