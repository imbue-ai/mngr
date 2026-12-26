The smoke suite's signup test and the deployment tests' signup test receive their verification email in a Postmark inbox, the inbound address of the ci tier's server, in place of a mail.tm mailbox: mail.tm has offered no domain since at least 2026-12-23, and both tests were skipped while their jobs passed.

Both now fail when the inbox cannot be reached, and the smoke suite fails when a run names a handoff its setup never wrote. `docs/testing-overview.md` ("The test inbox") says where the token is kept.
