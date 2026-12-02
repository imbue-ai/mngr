An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is what the entries of `mngr-web-only-phase-9`, `mngr-web-only-phase-10` and `mngr-master-password-connector`, and those of the phases under them in this directory describe.

Two release tests of the documentation links (`test_main_pinned_doc_url_resolves`, `test_missing_doc_url_404s`) are marked flaky: each failed once when github.com answered 503. Their status read now asks again after a 5xx answer, which says nothing of the link.

The release test `test_troubleshoot_destroy_and_recreate_modal` is marked flaky too: its create failed once while Modal had not yet finished deploying the app's snapshot endpoint (the lookup of `snapshot_and_shutdown` answered not found, as tracked under MIND-647).

The project's trailing comments ratchet records no violation, where it recorded one: what it counted was the tmux window title format `#S  #T`, a string the rule no longer takes for a comment.
