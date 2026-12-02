# Document vectors

`documents.json` holds what a desktop sends a machine's doorway and what the doorway answers, case by case.
It is what holds the two sides of the five documents together while they are written in two languages: `tests/vectors.test.ts` applies each document to a doorway and compares its answer and the machine's files, and a test in `libs/mngr_latchkey` builds each document and parses each answer with the code that sends them for real.

Each case names:

- `document` and `entries`: which of the five documents, and the entries it carries, as text.
- `document_text`: the document exactly as it travels, one `<key> <base64>` line for each entry.
- `files_before`, `files_after` and `absent_after`: the machine's files, under `latchkey/` for its latchkey directory and `devices/` for the records of its connected desktops.
  `files_before` is everything the machine's latchkey directory holds when the document arrives: a doorway gives a machine its key and its policy as it starts, so the doorway's test puts a case's files in place of what the start left.
- `answers`, `explanation` and `outcome`: what the answer means.
- `answer_text`: the answer exactly as it travels.

The two `_text` fields are checked against the fields they are written from, so a case edited by hand cannot disagree with itself.
The machine of every case reports `/root` as its home and the package version the file names.

# Sign-in cases

`sign_in.json` holds what latchkey says of a service and how an account of it is then connected: whether a browser sign-in is offered, which values are asked for, and the command they are stored with.
`tests/signIn.test.ts` runs each case against the doorway's rule, and a test in `apps/minds` runs it against the rule of the handlers the desktop's backend answers the same operations with, so the two offer typed credentials for the same services.

Each case names:

- `service` and `credential_header`: the service's name, and the header its registration sends a typed value under, or `null` when it names none.
- `description`: what `latchkey services info` says of it (`auth_options`, `is_system_browser_login_supported`, `set_credentials_example`), or `null` for a service latchkey says nothing of.
- `sign_in`: the catalog's `sign_in` of the service.
- `command`: the arguments of the command its typed credentials are stored with, each value still a placeholder, or `null` for a service that takes none, for which `credentials/add` with values is refused.
