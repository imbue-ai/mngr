The web client opens a workspace as the account it is showing. Every account signed in to a browser shares one place for the session cookie a workspace's frame uses, so after switching accounts a workspace went on treating you as the account before, and a shared workspace opened from a link, a reload or a bookmark stopped in its frame on "Choose an account".

- Every address the web client loads in a workspace's frame names the page's account (`imbue_expected_user_id`): a workspace's own frame, a shared workspace's frame however it is opened, and the hidden frame that signs a workspace in before the page acts on it. A workspace's share gateway signs the frame in again, as that account, when its session is anyone else's, and asks no "Choose an account" when the connector is signed in as that account.

- The page signs one of its own workspaces in again when the workspace says the browser holds another account's session there, where before it gave up and said the browser was signed in as someone other than the owner.

- A workspace whose template's share gateway predates this keeps the earlier behavior, with no added wait: an open from its "Shared with me" row still skips "Choose an account" through `POST /share/confirm`, which the web client keeps calling until every workspace has the new gateway.
