A master password is now optional, per account, and the same on the desktop and the web (`specs/master-password/spec.md`).

- An account with no master password uses a default key, which the connector derives and each signed-in client fetches. Under it a client syncs only the keys of Imbue Cloud workspaces, which then open on every device with no question. Every other workspace's secrets, and cloud connections, still need a master password.

- Each account's card under Settings > Accounts has a "Master password" section, on both clients: it sets one, changes it with no need of the old one, removes it, or enters it on a device where the account is locked. Remove is held, beside a list of what the password protects, while the account holds a cloud connection or a workspace that is not on Imbue Cloud whose record carries secrets. The section of Settings > Studio is gone, an empty new password clears nothing, and every such form submits on Enter, the home page's unlock banner included.

- On the web, an account with no master password opens with no question: the gate is drawn only for a browser with no session and for a locked account. Its "Set a master password" form is gone, with its claim that Imbue cannot read a workspace's keys.

- Backing up a workspace that is not on Imbue Cloud, under an account with no master password, asks once whether to set one: in a dialog of the create form and of the template create page, as a step of the first run, and in the same dialog on the workspace's Backup page when its backups are turned on later. "Not now" is kept for that account on that computer (`[master_password].declined_for_local_backups` in `config.toml`) until a master password is set there. The Backup page then says that the backups can be restored from this computer only, and links to the account's card.

- `POST /api/v1/workspaces` refuses such a create with `409` and the code `master_password_required` until the account's owner has answered, so an agent's create is refused in a sentence it passes on to the user. A create with backups off, or on Imbue Cloud, needs no answer.

- A workspace whose changes this computer has failed to write to its synced record for five minutes shows a "Not synced" chip, with the reason. A change the desktop cannot make to a record's encrypted part is kept and tried again once the record or the key has moved, and a record a newer app wrote becomes read-only. The "No access from this device" chip is gone.

- New backend routes, behind one front-end interface (`account.masterPassword`), take the window's session cookie alone, so no agent can call them: `GET /ui/api/accounts/<user_id>/master-password`, and `POST .../set`, `.../change`, `.../remove`, `.../unlock` and `.../decline-local-backups`. `/_chrome/backup-password` and `/_chrome/sync-unlock` are removed, with `is_master_password_set` from `GET /ui/api/settings`. `GET /api/v1/workspaces/<id>/backups` answers `is_restorable_from_this_device_only` and `is_master_password_question_raised_by_enabling`.

- Setting a master password makes a new random key and replaces the stored bundle and every sealed blob in one request, or changes nothing. Changing one wraps the same key. A new password has at least 8 Unicode code points.

- Both clients check that the key they hold is still the account's, by a check value the stored bundle carries, and drop one that is not. A password changed on another device asks no client that holds the key, one set anew elsewhere locks the others, and one removed elsewhere returns them to the default key. The desktop checks on every sync pass and never uploads its own copy of a bundle, so a removed password cannot come back from a device.

- Every write of a sealed blob, and the request that changes an account's key, names the key it was sealed under, and a client the connector refuses for that key checks its key at once. A record write refused for want of a master password is sent again without its encrypted part, so a rename made with it still lands.

- A cloud connection's credentials are sent only by a change that means to change them: new or replaced credentials, a removal, and a switch to a login on the device. Any other change leaves them out, so a device that holds credentials under a key the account no longer uses cannot put them back.

- When an operator replaces the secret the connector derives default keys from, a running client follows with no restart: it fetches the default key again when a write is refused for the previous one, which it then makes again, when a workspace's synced keys stop opening, and before it sets or removes a master password. Keys the connector has yet to seal again are read once it has.

- A desktop from before this release shows "Enter your master password" for an account that has none, once a newer client has synced its Imbue Cloud workspaces' keys, and nothing unlocks it there. Update that desktop: its workspaces keep working meanwhile.

- The desktop reads a stored key bundle as strictly as the web, and shared cases hold both implementations: `secrets-encryption-cases.json`, `record-write-cases.json` and the new `rekey-cases.json`.
