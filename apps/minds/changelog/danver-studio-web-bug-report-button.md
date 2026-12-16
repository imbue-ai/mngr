- The web client has the desktop's "Report a bug": the bug button in the titlebar, the form it opens, and "Report a bug" on an error, on a create that failed, and on a workspace's own pages. The page sends the report itself, straight to the Sentry project of its tier, whatever the account answered about automatic error reports, and shows the report's id. A report names the signed-in account's email address, the workspace it is about, the deploy and the browser. What was written and what an error attached also travel as two files attached to the event, since Sentry blanks a whole text that holds a word such as "auth" or "token".

- The web's form is the report alone. It offers no help from an agent and no workspace logs or recent chats, which the desktop's computer starts and collects. A web build made outside a deploy names nowhere to report to, and offers no bug report.

- The recovery card's "Report a problem" opens the form on the web, where it led to "Page not found".

- Filing a bug report is a group of the front end's platform adapter (`bugReports`) with a capability of its own (`hasBugReports`). The desktop files one through its backend as before.

- A crispy-comments pass over the front-end code of the web's bug report (PR #4157): the comments that restated a name or a signature are gone, and a reason two files gave is kept in one. No behaviour changes.
