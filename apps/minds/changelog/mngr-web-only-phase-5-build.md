- Nothing a user sees changes. The front end's lifecycle client (`frontend/src/platform/lifecycle`) is now defined by what the pages need and no longer by the backend's handlers, so that the web build can implement it too. Whatever takes time (a create, a start, a stop, a restart, a destroy, a recovery) is one shape, an operation: an id, a subscription to its steps and log lines, and a result. The desktop's operations poll the backend and read its log streams as the pages did, and the creating, destroying and recovery pages' models now follow an operation and no longer poll.

- What only the desktop has moved from the lifecycle client to the computer client, with the request each sent before: a create attempt's record and its retry, the home page's extras, dismissing a failed destroy, the kernel fix, the backup operation and its log, the workspace settings page's options, and linking a workspace to an account.

- The front end now asks what the platform it runs on can do before it offers a feature, through the capability list (`frontend/src/platform/capabilities.ts`), which gains `hasOperationLogs`, `hasBackupDestinationChoice` and `hasPublishing`. Every capability is true on the desktop, so nothing a desktop user sees changes; a platform that lacks one hides what the capability names, and a page that only some platforms have is no route on the others.

- Nothing outside `frontend/src/platform` requires the computer client any more. A model or a view takes it behind the capability that hides its feature (`askComputer`, `computerFor`), a platform without one sends nothing, and a lint restriction refuses `requireComputer` and a bare read of the adapter's `computer` member everywhere else.

- The front end bundles the embed contract's module, imported from the one file the backend also serves to workspaces (`desktop_client/static/embed_contract.js`), and no longer loads it from `/_static/embed_contract.js` when a workspace's frame mounts. The file and the route that serves it are unchanged.

- Where a workspace is reached is now the platform adapter's to say (`frontend/src/platform/workspace/addresses.ts`): its entry, tab, frame and app addresses, which origins its frame may be at, and which workspace an address reaches. The desktop's answers are the local forward's, as before.

- The marks of the services a workspace can be connected to are bundled with the front end, from the files the app also serves, in place of being asked of the app one by one. A service with no mark shows its fallback glyph at once.
