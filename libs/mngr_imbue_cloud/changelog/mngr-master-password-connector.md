- `mngr imbue_cloud sync` gains the verbs of an optional master password (`specs/master-password/spec.md`): `default-key` prints the data key of an account that has none, `sealed-blobs` lists every record and document holding a client-encrypted blob, and `rekey` replaces the key bundle and all of those blobs together. A rekey request may carry `sealing_key_check`, the check value of the key its blobs are sealed under, which is sent with it; the connector's refusal of one that names another key than the account is left with is `ImbueCloudKeyNotCurrentError` (`key_not_current`).

- `sync bundle push` takes `--if-absent` and `--if-wrapped-dek <base64>`, and a bundle's `key_check` is passed through. `sync records push` and `sync documents push` send a `sealing_key_check` member, which they used to drop.

- The connector's refusals over an account's data key are typed (`ImbueCloudDataKeyError` and its subclasses), and the JSON error carries their `code`, with the rows a refusal names under `records` and `documents`.

- `ImbueCloudRecordFormatTooNewError` carries the stored row, printed under `stored`.

- `ImbueCloudConnectorClient.admin_run_default_key_rotation_sweep` runs one batch of the connector's sweep for a rotation of its default-key secret, and answers a `DefaultKeyRotationSweepBatch`. A connector that is not rotating is the typed `ImbueCloudDefaultKeyRotationNotInProgressError` (`rotation_not_in_progress`).
