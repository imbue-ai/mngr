- A workspace's synced record can now be written by more than one client without one replacing what another wrote. The desktop sends only the fields it changed, and a write Imbue Cloud refuses because the record changed is applied again to the record as it now stands, up to three times. It used to send its whole earlier copy again, replacing whatever another device had written in the minute before.

- A record's secrets (the backup credentials, the SSH key, and the material by which the machine is reached) change only when something is done to them. Setting up backups or moving them tells the record once it has succeeded, and a device that holds nothing for a workspace no longer blanks what another device stored: its periodic sync only fills what the record lacks.

- Backup credentials are never removed from a record. Turning backups off, or moving them to another repository, moves the credentials that were in use to a new key of the record's encrypted part, `restic_env_archived`, by repository: they hold the only password that opens it. Turning backups off used to blank them and leave the account's other devices reading the backups as set up. Those devices now archive their own copy.

- The record is now the truth for a workspace's display name and colour. A rename or a recolour writes the record as well as the label inside the machine, and each sync pass that has read the record from Imbue Cloud writes its name or colour into the labels of a running workspace where they differ, so a rename made on another device arrives and stays. The desktop used to copy the label over the record on every pass. A workspace under no account keeps its labels as the truth, and a rename or a recolour is refused for a record a newer version of the app wrote.

- The desktop no longer writes a new revision of every backed-up workspace's record on each sync pass. Imbue Cloud never answers where a workspace's backups live, so the desktop took the value as changed after every read.

- A workspace taken out of its account while a sync pass was reading or writing the account's records is no longer put back by that pass. The pass used to take the record from the listing it had already asked for, or write the copy of it that it held, and could then write it to Imbue Cloud as a new record.

- The cases the write rules are tested against are in `frontend/record-write-cases.json`, for the web client to be tested against as well.

- A record whose decrypted secrets are malformed is reported in the log by where it is malformed. The log used to quote the malformed value, which is part of a backup password or a private key.
