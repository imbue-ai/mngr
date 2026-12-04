- The dialog of a permission request for a predefined service has a third answer beside Deny and Approve: **Allow once**. It lets one request through that the workspace's permissions would have refused, and leaves those permissions as they are, so the agent has to ask again for the next one. The agent is told that the grant holds for one request, and that a failed request or a dry run uses it up.

- Allow once is offered only where the workspace's machine runs a doorway that names `requests.grant-limited`. A machine with no doorway, and a request to create a connection, get Deny and Approve alone.

- The workspace's Permissions tab draws an "Allowed once" badge beside the switch of a permission that is off and that such a grant still lets a request through for. A grant that was not used is removed when the account's access is revoked or the account is signed out.

- The packaged app's doorway takes `@imbue-ai/detent` from the latchkey bundle, as it takes latchkey, so the app ships one copy. The build refuses a bundle that holds another version of either than the doorway pins.
