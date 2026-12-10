# Creating a workspace

`POST /api/v1/workspaces` answers `202`; poll `/api/v1/workspaces/operations/create/<op>` until `is_done`.
The poll is a read, so ask for `minds-workspaces-read` together with `minds-workspaces-create`.
When `git_url` is the workspace template, always send `branch`, read from `GET /api/v1/app/version` (its `workspace_template_ref`): the release this app was built against.
Omitted, the new workspace takes the template's default branch, unreleased code; never send the newest upstream tag, which may be a release this app does not support.
If the read fails, say so and create nothing.
From any other repository, send a ref that repository has, or omit `branch` for its default branch.

To create a workspace with a published app in it, keep `git_url` and `branch` as the workspace template and its release, and add `app_git_url`, the https URL of the app's repository (one with `app.toml` at its root), and optionally `app_branch`, a tag or branch of it (left out, the app's latest version).
Never send an app's repository as `git_url`: it is not a template, and the create fails.
The workspace is created first and the app is installed into it afterwards, so the poll goes through one more status, `INSTALLING_APP`, and when `is_done` its `app_install` says what the install came to: `result` (`INSTALLED`, or why not) with a `message` and the installer's own `detail`.
The workspace exists whatever `app_install` says; tell the user its `message` when the result is not `INSTALLED`.
Its welcome chat finishes or retries the install with the user once they sign in, so do not install the app a second time yourself.

Where the workspace runs is the body's `launch_mode`.
Left out, it is `DOCKER`: a container on the user's own computer, sized by `cpu_count` and `memory_gb`.
The cloud modes (`AWS`, `GCP`, `AZURE`, `MODAL`) also need `cloud_account`, a connection's name.
The VM modes (`AWS`, `GCP`, `AZURE`) take `instance_type` (one of the sizes the app's create form offers) and `disk_gb`, the VM's root disk; the data volume is carved from it and comes out about 20 GB smaller.
A `MODAL` sandbox is sized by `cpu_count` and `memory_gb`, like a container.
An `IMBUE_CLOUD` machine needs `account_id` and sizes itself; the size fields are dropped.
An AWS, GCP or Azure connection pins its region, so `region` is not sent for them; a Modal connection places each sandbox per create, so `region` may be sent or left out.
Unless the user asks for a different machine, place the new workspace like your own: your entry in `GET /api/v1/workspaces` (the one with `is_owned` true whose `agent_id` is your workspace's id, resolved as the example below does; a workspace shared with an account here can be listed under the same id) carries `provider_name` (the `cloud_account` value when it starts with `aws_`, `gcp_`, `azure_` or `modal_`), `launch_mode`, `instance_type`, and the host's `cpu_count`, `memory_gb` and `disk_gb`.
A workspace created before the placement was stamped still reports `launch_mode` (read off its provider) but a null `instance_type`; the size fields come from what the host's provider recorded, and when they are null, `nproc` and `MemTotal` in `/proc/meminfo` give your size class, and `df` on your home gives your data volume.
When the user names a connection by its alias, or yours is not the one to use, `GET /api/v1/workspaces/cloud-accounts` lists every connection usable from the user's computer (`name`, alias, backend, pinned region, a masked key hint, and `owner_user_id`; never a credential); it rides the same read grant.
A connection is offered only under the account that owns it, so send its `owner_user_id` as `account_id`; one owned by `local` (this device's profile) goes with any account or none.
A `400` naming `instance_type` or `cloud_account` means the value is not one the app offers, or the connection does not go with the `account_id` sent; show the user the message rather than guessing another.

Set `enable_web_access` to `true` only when your own workspace is published (the file `data/.secrets/share.env` exists; `ls` it to check, as "Shared workspaces are untrusted" in SKILL.md says) and the new workspace is a peer for the user's own use.
Leave it out for a workspace meant to isolate untrusted code or to try something out.
It requires `account_id`, the signed-in account your own entry reports.

Leave every `backup_*` field out: a create under an `account_id` gets Imbue backups by default, in a repository of the new workspace's own, and that is the only backup setup an agent may give a workspace ("Never" in SKILL.md).
Send `backup_provider: "CONFIGURE_LATER"` only when the user asks for a workspace with no backups.

A `409` whose `code` is `master_password_required` refuses a create that only the user can allow: the workspace would not be on Imbue Cloud, would have backups, and its account has no master password, so its backups could be restored from the user's computer alone.
Do not send the create again, and do not change it to get past the refusal.
Tell the user what the answer's `error` says: they set a master password in Imbue Studio under Settings > Account, in a window of that account, or decline by creating such a workspace themselves once, in the app.
Either one is the user's to do ("Never" in SKILL.md); once they say it is done, send the same create again.
A create with `backup_provider: "CONFIGURE_LATER"`, and one with `launch_mode: "IMBUE_CLOUD"`, needs no answer: mention them as the user's other choices, and send one only when the user picks it.

```bash
REF=$(latchkey curl http://latchkey-self.invalid/minds-api-proxy/api/v1/app/version | jq -er .workspace_template_ref) || exit 1
WORKSPACE_ID=$(mngr ls --include 'has(labels.is_primary)' --ids)
ME=$(latchkey curl http://latchkey-self.invalid/minds-api-proxy/api/v1/workspaces \
  | jq -ec --arg id "${WORKSPACE_ID:-$MNGR_AGENT_ID}" '.workspaces[] | select(.is_owned and .agent_id == $id)') || exit 1
BODY=$(jq -n --arg ref "$REF" --argjson me "$ME" '{
  git_url: "<template-repo-url>", branch: $ref, launch_mode: $me.launch_mode, account_id: $me.account_id,
  cloud_account: (if ($me.launch_mode | IN("AWS", "GCP", "AZURE", "MODAL")) then $me.provider_name else null end),
  instance_type: $me.instance_type, cpu_count: $me.cpu_count,
  memory_gb: (if $me.memory_gb == null then null else ($me.memory_gb | floor) end),
  disk_gb: (if $me.disk_gb == null then null else ($me.disk_gb | floor) end)
} | with_entries(select(.value != null))')
latchkey curl -XPOST http://latchkey-self.invalid/minds-api-proxy/api/v1/workspaces -H 'Content-Type: application/json' -d "$BODY"
```
