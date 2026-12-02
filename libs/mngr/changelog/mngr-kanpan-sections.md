`mngr list --sort` orders agents through `sort_by_cel_keys` in `imbue.mngr.utils.cel_utils`, which other tools can call to sort with the same syntax and semantics; its behavior is unchanged. `is_tolerant_miss`, which tells a missing schemaless key apart from other CEL evaluation errors, is public in the same module.

The `mngr kanpan` reference says the board groups agents into configurable sections and orders them with `plugins.kanpan.sort`.
