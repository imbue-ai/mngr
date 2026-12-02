- The provider no longer asks the connector for a new host's backup storage. The `backup_storage_document` build arg is gone, with the merging of storage credentials into one of a create's uploads. A create's `--upload-file` uploads are still written on the fast path, with their modes.

- `mngr imbue_cloud machines resize` leaves the judging of a size to the connector and prints the connector's own sentence when it refuses one. The command no longer holds a copy of the allowed sizes, so a size the connector does not take is refused after the request and not before it.
