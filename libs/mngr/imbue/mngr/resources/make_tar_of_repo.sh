#!/usr/bin/env bash

# Packages the current git repository at commit $1, with its git history, as $2/current.tar.gz.
set -euo pipefail

HASH="$1"
DEST="$2"

# A GitHub remote URL, e.g. git@github.com:owner/repo.git; its last group is owner/repo.git.
GITHUB_REMOTE_URL='^(([a-z][a-z0-9+.-]*://)([^@/]*@)?github\.com(:[0-9]+)?/|([^@/]*@)?github\.com:)(.+)$'

mkdir -p "$DEST";

# A partial clone lacks blobs that a --no-local clone would have to pack, so it is copied whole.
if git config --get-regexp '^(extensions\.partialclone|remote\..*\.promisor)$' > /dev/null; then
  clone_mode=--no-hardlinks
else
  clone_mode=--no-local
fi

# The packaged origin: a GitHub origin's credential-free https URL, or empty to drop any other origin.
origin=$(git remote get-url origin 2> /dev/null || true)
if [[ "$origin" =~ $GITHUB_REMOTE_URL ]]; then
  packaged_origin="https://github.com/${BASH_REMATCH[6]}"
else
  packaged_origin=""
fi

# current.tar.gz holds $HASH's tree only while $HASH.checkpoint is the sole checkpoint.
# That checkpoint records the tarball's packaged origin, e.g. `origin=https://github.com/owner/repo.git`.
checkpoint_record="origin=$packaged_origin"
checkpoints=("$DEST"/*.checkpoint)
{ [ -f "$DEST/current.tar.gz" ] && [ "${checkpoints[*]}" = "$DEST/$HASH.checkpoint" ] && [ "$(cat "$DEST/$HASH.checkpoint")" = "$checkpoint_record" ]; } || ( \
  commit=$(git rev-parse --verify "$HASH^{commit}"); \
  tmp=$(mktemp -d); \
  rm -rf "$tmp"; \
  git clone --origin origin "$clone_mode" . "$tmp"; \
  git -C "$tmp" cat-file -e "$commit" 2>/dev/null \
    || git -C "$tmp" fetch --upload-pack='git -c uploadpack.allowAnySHA1InWant=true upload-pack' "$PWD" "$commit"; \
  if [ -n "$packaged_origin" ]; then \
    git -C "$tmp" remote set-url origin "$packaged_origin"; \
  else \
    git -C "$tmp" remote remove origin; \
  fi; \
  git -C "$tmp" checkout "$commit"; \
  rm -f "$DEST"/*.checkpoint; \
  COPYFILE_DISABLE=1 tar --no-xattrs -czf "$DEST/current.tar.gz" -C "$tmp" .; \
  rm -rf "$tmp"; \
  printf '%s' "$checkpoint_record" > "$DEST/$HASH.checkpoint"; \
)

# The Dockerfile COPYs this manifest before it extracts the tarball.
manifest=apps/minds/scripts/git-manifest.json
if [ -f "$manifest" ]; then
  mkdir -p "$DEST/$(dirname "$manifest")"
  cp "$manifest" "$DEST/$manifest"
else
  rm -f "$DEST/$manifest"
fi
