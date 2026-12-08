- The behavior corpus gains a `files/` folder for Files, the app inside every workspace: one scenario per file type states that a file of that type can be viewed and what its view page shows (`files.view-pdf`, `files.view-markdown`).

- A test in the minds-snapshot stage, `test_files_e2e.py`, witnesses them on release dispatches: it creates a local Docker workspace through the desktop app, writes a sample of each type into it, opens the file's view page in a Files window, and requires the content drawn, each type a subtest named for its behavior.

- A guard test fails when a behavior under `files/` has no test witnessing it, and `docs/testing-overview.md` (1.11) says how to add a file type.
