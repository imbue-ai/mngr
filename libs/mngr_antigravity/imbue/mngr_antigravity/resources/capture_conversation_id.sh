#!/usr/bin/env bash
# Record every distinct agy conversation ID this agent touches, for transcripts.
#
# agy fires this as a PreInvocation hook handler (see
# build_antigravity_hooks_config). On every invocation -- for the root agent
# AND each subagent it spawns -- agy passes a JSON object on stdin that includes
# `"conversationId":"<uuid>"` (verified live against agy 1.0.4, alongside
# artifactDirectoryPath/transcriptPath). We extract that id and append it once
# to the per-agent conversation-ids file, whose `sort -u` is every conversation
# this agent has touched -- stream_transcript.sh tails each one's transcript.
#
# This file is the transcript-scoping *set* only; it does NOT pick the agent's
# main conversation for resume (its lines include subagents). Resume reads
# root_conversation, written by statusline.sh. See
# AntigravityAgent.assemble_command and CONVERSATION_IDS_FILENAME.
#
# For a subagent invocation the payload also names its parent (or a root
# conversation different from its own). That `<conv_id> <parent_id>` pair -- or
# a bare `<conv_id>` when only a distinct root id is present -- is appended
# once to antigravity_conversation_parents, which decode_agy_transcript.py
# reads to mark the subagent's transcript records as a sidechain when its
# conversation .db carries no trajectory metadata.
#
# The file names are kept in sync with CONVERSATION_IDS_FILENAME and
# CONVERSATION_PARENTS_FILENAME in antigravity_config.py. This script must
# never write to stdout: agy treats non-empty PreInvocation stdout as injected
# steps. It also deliberately avoids `set -e`/non-zero exits on the common
# paths so a malformed payload never disrupts agy's execution loop.

# mngr sets MNGR_AGENT_STATE_DIR for every agent process, and agy invokes this
# script through a path that embeds it (`$MNGR_AGENT_STATE_DIR/commands/...`),
# so it is always set in the real hook path -- an unset/empty value means a
# wiring bug, not a tolerable runtime case. Fail loudly (to stderr, never
# stdout -- agy treats PreInvocation stdout as injected steps) rather than
# silently writing the ids file to the filesystem root.
set -euo pipefail

if [ -z "${MNGR_AGENT_STATE_DIR:-}" ]; then
    echo "capture_conversation_id.sh: MNGR_AGENT_STATE_DIR is not set" >&2
    exit 1
fi

ids_file="$MNGR_AGENT_STATE_DIR/antigravity_conversation_ids"
parents_file="$MNGR_AGENT_STATE_DIR/antigravity_conversation_parents"

payload=$(cat)

# Extract the first `"<key>":"<uuid>"` value. POSIX grep/sed only -- no jq
# dependency (jq may be absent on remote hosts). `|| true` keeps a payload with
# no match (grep exits 1) from tripping `set -e` via `pipefail`.
_extract_uuid_field() {
    printf '%s' "$payload" \
        | grep -oE "\"$1\"[[:space:]]*:[[:space:]]*\"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\"" \
        | head -n 1 \
        | sed -E 's/.*"([0-9a-f-]+)".*/\1/' \
        || true
}

conv_id=$(_extract_uuid_field conversationId)

# No id in the payload -> nothing to record (never clobber the file).
if [ -z "$conv_id" ]; then
    exit 0
fi

# Record subagent lineage before appending to ids_file so the decoder never
# reads a newly-added subagent id before its lineage entry exists. Only a true
# parentConversationId is recorded as the parent; a distinct rootConversationId
# alone marks the conversation as a sidechain without guessing its parent.
parent_id=$(_extract_uuid_field parentConversationId)
if [ -n "$parent_id" ] && [ "$parent_id" != "$conv_id" ]; then
    if ! grep -qE "^${conv_id}( |$)" "$parents_file" 2>/dev/null; then
        printf '%s %s\n' "$conv_id" "$parent_id" >> "$parents_file"
    fi
else
    root_id=$(_extract_uuid_field rootConversationId)
    if [ -n "$root_id" ] && [ "$root_id" != "$conv_id" ]; then
        if ! grep -qE "^${conv_id}( |$)" "$parents_file" 2>/dev/null; then
            printf '%s\n' "$conv_id" >> "$parents_file"
        fi
    fi
fi

# Append each distinct id once. Order/recency does not matter: the only
# consumer is stream_transcript.sh, which reads the unique set (`sort -u`). The
# agent's main conversation for resume is tracked separately in
# root_conversation by statusline.sh. `grep -qxF` is a whole-line fixed
# match; on a missing file it returns non-zero, so the first id is appended.
if ! grep -qxF "$conv_id" "$ids_file" 2>/dev/null; then
    printf '%s\n' "$conv_id" >> "$ids_file"
fi
