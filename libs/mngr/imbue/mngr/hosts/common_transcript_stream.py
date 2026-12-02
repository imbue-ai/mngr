"""When each agent's common transcript stream was last written, read in one ``stat`` for a whole host.

The stream sits under the agent's state dir as
``events/<source>/common_transcript/events.jsonl`` plus its rotated
``events.jsonl.<stamp>`` segments (see ``HasCommonTranscriptMixin``). The
converter's own output under ``events/logs/`` is not the stream, matching
``find_common_transcript_source``.
"""

from typing import Final

from imbue.imbue_common.pure import pure
from imbue.mngr.hosts.common import build_path_mtimes_script

COMMON_TRANSCRIPT_STREAM_GLOB: Final[str] = "events/*/common_transcript/events.jsonl*"

_EVENTS_DIR_NAME: Final[str] = "events"
_COMMON_TRANSCRIPT_DIR_NAME: Final[str] = "common_transcript"
_CONVERTER_LOG_SOURCE_NAME: Final[str] = "logs"


@pure
def build_transcript_stream_mtimes_script(agents_dir_expression: str) -> str:
    """Build the command printing ``<mtime> <path>`` for every stream file of every agent under a directory.

    ``agents_dir_expression`` is a shell word naming the directory that holds the
    agents' state dirs (e.g. ``"$HOST_DIR"/agents``); it must already be quoted.
    """
    return build_path_mtimes_script(f"{agents_dir_expression}/*/{COMMON_TRANSCRIPT_STREAM_GLOB}")


@pure
def parse_transcript_stream_mtime_by_agent_dir_name(stat_output: str) -> dict[str, int]:
    """Each agent's newest stream mtime, keyed by its state dir's name, from ``<mtime> <path>`` lines.

    Lines that are not a stream file (other files the same ``stat`` covered, or a
    glob bash left unexpanded) are skipped.
    """
    mtime_by_agent_dir_name: dict[str, int] = {}
    for line in stat_output.splitlines():
        mtime_text, _, path_text = line.strip().partition(" ")
        path_parts = path_text.split("/")
        if len(path_parts) < 5 or not mtime_text.isdigit():
            continue
        agent_dir_name, events_dir_name, source_name, stream_dir_name, _file_name = path_parts[-5:]
        if (
            events_dir_name != _EVENTS_DIR_NAME
            or stream_dir_name != _COMMON_TRANSCRIPT_DIR_NAME
            or source_name == _CONVERTER_LOG_SOURCE_NAME
        ):
            continue
        mtime = int(mtime_text)
        mtime_by_agent_dir_name[agent_dir_name] = max(mtime, mtime_by_agent_dir_name.get(agent_dir_name, mtime))
    return mtime_by_agent_dir_name
