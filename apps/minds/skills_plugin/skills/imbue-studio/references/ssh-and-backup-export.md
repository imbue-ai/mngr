# SSH into another workspace, and exporting a backup

## SSH into another workspace

Generate a keypair locally; only the public key leaves you, and the grant is time-limited (`expires_at`; re-request to refresh, it does not stack).
Pass your own workspace id as `requester_workspace_id`: the hub needs it to dedupe your grant and, for a local target, to broker a tunnel back into your container.

```bash
ssh-keygen -t ed25519 -N '' -f /tmp/mind_key
CONN=$(latchkey curl -XPOST http://latchkey-self.invalid/minds-api-proxy/api/v1/workspaces/<TARGET_ID>/ssh \
  -H 'Content-Type: application/json' \
  -d '{"public_key": "'"$(cat /tmp/mind_key.pub)"'", "requester_workspace_id": "'"$MNGR_AGENT_ID"'"}')
ssh -i /tmp/mind_key -p "$(echo "$CONN" | jq -r .port)" "$(echo "$CONN" | jq -r .user)@$(echo "$CONN" | jq -r .host)"
```

A remote target answers with its real address.
A local (Docker/Lima) target answers `host="127.0.0.1"` and a port reachable from inside your own workspace, so run the `ssh` from there.
`502` usually means the target (or your own container) is offline; `404` means the workspace id is unknown.

## Exporting a backup

`GET /api/v1/workspaces/<id>/backups` lists snapshots, even for an offline or destroyed workspace.
An export is a binary stream; save it under `/var/tmp`, which is disk (an export can run to many GB, and `/tmp` is memory):

```bash
latchkey curl -o /var/tmp/restore.zip \
  -XPOST http://latchkey-self.invalid/minds-api-proxy/api/v1/workspaces/<id>/backups/<snapshot_id>/export
```
