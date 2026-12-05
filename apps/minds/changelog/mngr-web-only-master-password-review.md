Hardened the optional master password against the server it is meant to keep out, on the desktop and on the web.

- A device that knows an account to have a master password no longer follows Imbue Cloud's answer that it has none. It keeps the account's key, syncs no keys for the account, and shows a notice on the home page; the account's card (and the web's gate) offers "Continue without a master password", and the card also offers to set one again, which keeps what the one before protected. An answer that does not say whether a key bundle is stored is treated as a failed read.

- A workspace record's encrypted part and a cloud connection's payload now name, inside what is encrypted, the record or document they were sealed for. One found on any other row is treated as unreadable and left as stored. Only what names the row is compared, so a later release can name more without this one reading its blobs as another row's.

- With a master password, nothing is read under the key Imbue Cloud derives for accounts without one. With no master password, a desktop decides whether a workspace is on Imbue Cloud from its own discovery, so nothing of a workspace on your own computer is synced or read under that key, and the workspace's Backup page goes by the same answer. That discovery includes what the desktop last found, so it holds right after the app starts and while Docker is not running. Removing a master password is also blocked by a record whose encrypted part says it was sealed for a workspace on another provider.

- Setting a master password carries over only the keys of Imbue Cloud workspaces from the key Imbue Cloud derives. Anything else stored under that key (a cloud connection's credentials, or the keys of a workspace that is not on Imbue Cloud) was not put there by one of your devices, so it is left as it is and is not carried over.

- A master password is brought to its Unicode NFKC form before a key is derived from it, so the same password unlocks however its accented or full-width characters were typed. The 8-character minimum is counted in that form, and nothing is trimmed.
