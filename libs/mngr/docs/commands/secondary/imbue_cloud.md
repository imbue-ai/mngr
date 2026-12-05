<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr imbue_cloud
**Usage:**

```text
mngr imbue_cloud [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud auth

**Usage:**

```text
mngr imbue_cloud auth [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud auth signin

**Usage:**

```text
mngr imbue_cloud auth signin [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email | None |
| `--password` | text | Password (prompts if omitted) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth signup

**Usage:**

```text
mngr imbue_cloud auth signup [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email | None |
| `--password` | text | Password. When omitted, the command prompts twice on the TTY and verifies the two entries match. | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth signout

**Usage:**

```text
mngr imbue_cloud auth signout [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--all-devices` | boolean | Revoke EVERY session for this account (other devices and the browser), not just this machine's. | `False` |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth list

**Usage:**

```text
mngr imbue_cloud auth list [OPTIONS]
```
**Options:**


## mngr imbue_cloud auth status

**Usage:**

```text
mngr imbue_cloud auth status [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account; pass to query a different signed-in account). | None |

## mngr imbue_cloud auth use

**Usage:**

```text
mngr imbue_cloud auth use [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email to mark as active. Must already be signed in (run `mngr imbue_cloud auth signin --account <email>` first). | None |

## mngr imbue_cloud auth refresh

**Usage:**

```text
mngr imbue_cloud auth refresh [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth refresh-identity

**Usage:**

```text
mngr imbue_cloud auth refresh-identity [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth login

**Usage:**

```text
mngr imbue_cloud auth login [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Optional account email. When set, the browser login must come back with the same email or the call fails (useful when re-authing a known account). When omitted, whatever account signs in on the hosted page becomes this session's account. | None |
| `--callback-port` | integer | Bind the local callback listener to a specific port (default: auto-pick free port). | None |
| `--no-browser` | boolean | Print the sign-in URL instead of launching the browser. The URL only works in a browser on THIS machine (it redirects back to a localhost listener); on a headless machine use `auth signin` instead. | `False` |
| `--success-redirect-url` | text | URL the success page links to once the callback lands (e.g. an imbue-studio:// deeplink so a click returns the user to the desktop app). Default: no link; the page just says to close the tab. | None |
| `--url-file` | file | Write the sign-in URL to this file once the callback listener is up. Lets an embedder (the Imbue Studio desktop client) offer a copy-the-link fallback without parsing stderr. | None |
| `--listen-timeout` | float range | Seconds to keep waiting for the browser to finish signing in. A browser that finishes after this lands on a closed local port, so embedders that stay open (the Imbue Studio desktop app) pass a long window. | `600.0` |
| `--connector-url` | text | Override connector URL | None |
| `--accounts-url` | text | Override the browser accounts-origin URL the login page is opened on (default: $MNGR__PROVIDERS__IMBUE_CLOUD__ACCOUNTS_URL, else the connector URL). Tiers with a dedicated accounts domain (e.g. production) only complete Google sign-in and session cookies on that origin. | None |

## mngr imbue_cloud auth forgot-password

**Usage:**

```text
mngr imbue_cloud auth forgot-password [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth resend-verification

**Usage:**

```text
mngr imbue_cloud auth resend-verification [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth is-verified

**Usage:**

```text
mngr imbue_cloud auth is-verified [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud auth browser-session-code

**Usage:**

```text
mngr imbue_cloud auth browser-session-code [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account

**Usage:**

```text
mngr imbue_cloud account [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud account show

**Usage:**

```text
mngr imbue_cloud account show [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account set-plan

**Usage:**

```text
mngr imbue_cloud account set-plan [OPTIONS] PLAN
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account cleanup-grant

**Usage:**

```text
mngr imbue_cloud account cleanup-grant [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account recheck-storage

**Usage:**

```text
mngr imbue_cloud account recheck-storage [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account notification-preferences

**Usage:**

```text
mngr imbue_cloud account notification-preferences [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud account notification-preferences show

**Usage:**

```text
mngr imbue_cloud account notification-preferences show [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud account notification-preferences set

**Usage:**

```text
mngr imbue_cloud account notification-preferences set [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--email`, `--no-email` | boolean | Whether notification email may be sent | `False` |
| `--in-app`, `--no-in-app` | boolean | Whether in-app notifications may be delivered | `False` |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud hosts

**Usage:**

```text
mngr imbue_cloud hosts [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud hosts list

**Usage:**

```text
mngr imbue_cloud hosts list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud hosts release

**Usage:**

```text
mngr imbue_cloud hosts release [OPTIONS] HOST_DB_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud hosts rotate

**Usage:**

```text
mngr imbue_cloud hosts rotate [OPTIONS] HOST_REF
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud hosts enable-sharing

**Usage:**

```text
mngr imbue_cloud hosts enable-sharing [OPTIONS] HOST_REF
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud machines

**Usage:**

```text
mngr imbue_cloud machines [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud machines show

**Usage:**

```text
mngr imbue_cloud machines show [OPTIONS] [MACHINE_REF]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud machines resize

**Usage:**

```text
mngr imbue_cloud machines resize [OPTIONS] MACHINE_REF
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--units` | integer | Desired size in units (1 unit = 1GiB of machine RAM; vCPUs and bandwidth scale with it). Up or down; Imbue Cloud refuses a size it does not offer and names the ones it does. | None |
| `--disk-gb` | integer | Desired data-disk size in GB. Grow-only: a value below the current size is refused. | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud keys

**Usage:**

```text
mngr imbue_cloud keys [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud keys litellm

**Usage:**

```text
mngr imbue_cloud keys litellm [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud keys litellm create

**Usage:**

```text
mngr imbue_cloud keys litellm create [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--alias` | text | Optional human-readable alias for the key | None |
| `--max-budget` | float | Max spend in USD | None |
| `--budget-duration` | text | Budget reset duration (e.g. '1d', '30d') | None |
| `--metadata` | text | JSON-encoded dict of metadata to attach to the key (e.g. agent_id=...) | None |
| `--connector-url` | text | Override connector URL | None |
| `--rotate-on-exists` | boolean | When --alias is already taken, delete the existing key and mint a fresh one (the whole rotation runs in this single invocation) | `False` |

## mngr imbue_cloud keys litellm list

**Usage:**

```text
mngr imbue_cloud keys litellm list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud keys litellm show

**Usage:**

```text
mngr imbue_cloud keys litellm show [OPTIONS] KEY_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud keys litellm budget

**Usage:**

```text
mngr imbue_cloud keys litellm budget [OPTIONS] KEY_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--max-budget` | float | New max budget in USD | None |
| `--budget-duration` | text | New budget reset duration (optional) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud keys litellm delete

**Usage:**

```text
mngr imbue_cloud keys litellm delete [OPTIONS] KEY_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud backup-repo

**Usage:**

```text
mngr imbue_cloud backup-repo [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud backup-repo create

**Usage:**

```text
mngr imbue_cloud backup-repo create [OPTIONS] WORKSPACE_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud backup-repo list

**Usage:**

```text
mngr imbue_cloud backup-repo list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud backup-repo roll-token

**Usage:**

```text
mngr imbue_cloud backup-repo roll-token [OPTIONS] WORKSPACE_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud backup-repo destroy

**Usage:**

```text
mngr imbue_cloud backup-repo destroy [OPTIONS] WORKSPACE_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--yes`, `-y` | boolean | Skip the confirmation prompt | `False` |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud backup-repo usage

**Usage:**

```text
mngr imbue_cloud backup-repo usage [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket

**Usage:**

```text
mngr imbue_cloud bucket [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud bucket create

**Usage:**

```text
mngr imbue_cloud bucket create [OPTIONS] NAME
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--access` | choice (`read` &#x7C; `readwrite`) | Access scope for the default key minted with the bucket | `readwrite` |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket list

**Usage:**

```text
mngr imbue_cloud bucket list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket info

**Usage:**

```text
mngr imbue_cloud bucket info [OPTIONS] NAME
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket destroy

**Usage:**

```text
mngr imbue_cloud bucket destroy [OPTIONS] NAME
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--force` | boolean | When the destroy is refused as non-empty, delete the bucket's contents (batched S3 deletes) and retry | `False` |
| `--yes`, `-y` | boolean | Skip the --force confirmation prompt | `False` |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket roll-key

**Usage:**

```text
mngr imbue_cloud bucket roll-key [OPTIONS] NAME
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket freeze

**Usage:**

```text
mngr imbue_cloud bucket freeze [OPTIONS] NAME
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud bucket keys

**Usage:**

```text
mngr imbue_cloud bucket keys [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud bucket keys list

**Usage:**

```text
mngr imbue_cloud bucket keys list [OPTIONS] [BUCKET_NAME]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares

**Usage:**

```text
mngr imbue_cloud shares [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud shares create

**Usage:**

```text
mngr imbue_cloud shares create [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
| `--entry-label` | text | The workspace's shell-service origin label (e.g. system-interface-<rand>); the hosted web chrome enters the workspace at <entry-label>.<workspace-domain>. Omit to keep any previously recorded label. | None |
| `--preferred-region` | text | Preferred relay region code (e.g. us1) for a first-time share of a local workspace. Ignored for pool hosts, unknown regions, and re-shares (the existing region sticks). | None |
| `--workspace-id` | text | The workspace's id (agent-<hex>). When given, the share is workspace-keyed: its domain leads with a minted, persisted share label instead of the host id, and re-shares resolve through the workspace id. | None |

## mngr imbue_cloud shares delete

**Usage:**

```text
mngr imbue_cloud shares delete [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares status

**Usage:**

```text
mngr imbue_cloud shares status [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares list

**Usage:**

```text
mngr imbue_cloud shares list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares relays

**Usage:**

```text
mngr imbue_cloud shares relays [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares set-grantees

**Usage:**

```text
mngr imbue_cloud shares set-grantees [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--user-id` | text | A grantee's user id (repeatable); passing none clears the desktop-written index for this share. | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares push-grants

**Usage:**

```text
mngr imbue_cloud shares push-grants [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--document-file` | file | A JSON file holding the workspace's parsed grants document: {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {"<app>": {...}}}, optionally with "workspace_name" and "targets" ({"<app>": {"label", "display_name"}}, the origin label and display name of every grantable target), from which a recipient's listing renders links and names. | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares invite

**Usage:**

```text
mngr imbue_cloud shares invite [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--user-id` | text | The account of a user grant to invite | None |
| `--email` | text | The address of an email grant to invite | None |
| `--app` | text | The app the invitation is for (the whole workspace when omitted) | None |
| `--link` | text | The share URL of that app; the shell's entry origin when omitted | None |
| `--workspace-name` | text | The workspace's display name, as the invitation should say it | None |
| `--app-display-name` | text | The name a person reads for that app, as the invitation should say it | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares mobile-access-link

**Usage:**

```text
mngr imbue_cloud shares mobile-access-link [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--link` | text | The workspace's share URL; the shell's entry origin when omitted | None |
| `--workspace-name` | text | The workspace's display name, as the message should say it | None |
| `--app-name` | text | The display name of the one app the link opens; the message is about the whole workspace when omitted | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares invitation-outcomes

**Usage:**

```text
mngr imbue_cloud shares invitation-outcomes [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares shared-with-me

**Usage:**

```text
mngr imbue_cloud shares shared-with-me [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares shared-with-me-matches

**Usage:**

```text
mngr imbue_cloud shares shared-with-me-matches [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares respond

**Usage:**

```text
mngr imbue_cloud shares respond [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--response` | choice (`accepted` &#x7C; `declined` &#x7C; `reported`) | accepted, declined, or reported (a report is a strike against the owner and cannot be withdrawn) | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud shares clear-response

**Usage:**

```text
mngr imbue_cloud shares clear-response [OPTIONS] HOST_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync

**Usage:**

```text
mngr imbue_cloud sync [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud sync records

**Usage:**

```text
mngr imbue_cloud sync records [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud sync records pull

**Usage:**

```text
mngr imbue_cloud sync records pull [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync records push

**Usage:**

```text
mngr imbue_cloud sync records push [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
| `--input-file` | text | Read the record JSON from this file instead of stdin | None |

## mngr imbue_cloud sync records delete

**Usage:**

```text
mngr imbue_cloud sync records delete [OPTIONS] RECORD_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync records retire

**Usage:**

```text
mngr imbue_cloud sync records retire [OPTIONS] WORKSPACE_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync scrub-secrets

**Usage:**

```text
mngr imbue_cloud sync scrub-secrets [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync default-key

**Usage:**

```text
mngr imbue_cloud sync default-key [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync sealed-blobs

**Usage:**

```text
mngr imbue_cloud sync sealed-blobs [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync rekey

**Usage:**

```text
mngr imbue_cloud sync rekey [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
| `--input-file` | text | Read the rekey request JSON from this file instead of stdin | None |

## mngr imbue_cloud sync bundle

**Usage:**

```text
mngr imbue_cloud sync bundle [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud sync bundle pull

**Usage:**

```text
mngr imbue_cloud sync bundle pull [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync bundle push

**Usage:**

```text
mngr imbue_cloud sync bundle push [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
| `--input-file` | text | Read the bundle JSON from this file instead of stdin | None |
| `--if-absent` | boolean | Store the bundle only when the account has none yet (fails with the code bundle_exists otherwise) | `False` |
| `--if-wrapped-dek` | text | Replace the bundle only while the stored one's wrapped_dek is this base64 value (fails with the code bundle_changed otherwise, and when none is stored) | None |

## mngr imbue_cloud sync bundle delete

**Usage:**

```text
mngr imbue_cloud sync bundle delete [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync documents

**Usage:**

```text
mngr imbue_cloud sync documents [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud sync documents pull

**Usage:**

```text
mngr imbue_cloud sync documents pull [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--kind` | text | Document kind to list (e.g. connection) | None |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud sync documents push

**Usage:**

```text
mngr imbue_cloud sync documents push [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
| `--input-file` | text | Read the document JSON from this file instead of stdin | None |

## mngr imbue_cloud sync documents delete

**Usage:**

```text
mngr imbue_cloud sync documents delete [OPTIONS] KIND DOC_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud users

**Usage:**

```text
mngr imbue_cloud users [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud users show

**Usage:**

```text
mngr imbue_cloud users show [OPTIONS] USER_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud users profile

**Usage:**

```text
mngr imbue_cloud users profile [OPTIONS] USER_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud users resolve

**Usage:**

```text
mngr imbue_cloud users resolve [OPTIONS] EMAIL
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud contacts

**Usage:**

```text
mngr imbue_cloud contacts [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr imbue_cloud contacts list

**Usage:**

```text
mngr imbue_cloud contacts list [OPTIONS]
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud contacts add

**Usage:**

```text
mngr imbue_cloud contacts add [OPTIONS] USER_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |

## mngr imbue_cloud contacts remove

**Usage:**

```text
mngr imbue_cloud contacts remove [OPTIONS] USER_ID
```
**Options:**

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--account` | text | Account email (defaults to the active account) | None |
| `--connector-url` | text | Override connector URL | None |
