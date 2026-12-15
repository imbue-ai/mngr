#!/usr/bin/env bash
# Usage writer for grok agents: runs grok_usage_writer.py, installed beside this script, with these arguments.
#
# Usage: grok_usage.sh [--single-pass | --record-baseline]
#
# Environment:
#   MNGR_AGENT_STATE_DIR  - agent state directory (contains commands/, events/, plugin/grok/)

set -euo pipefail

exec python3 "$(dirname "${BASH_SOURCE[0]}")/grok_usage_writer.py" "$@"
