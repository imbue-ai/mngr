from pathlib import Path
from typing import Final

# A real agy 1.5.21 session on a Google sign-in, with step content replaced: 4 requests, one with a tool call.
AGY_RAW_TRANSCRIPT_FIXTURE_PATH: Final[Path] = (
    Path(__file__).parent / "resources" / "test_fixtures" / "agy_raw_transcript.jsonl"
)
AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID: Final[str] = "0d2f6a1e-7c4b-4e2a-9b1d-3f5e8a7c6b40"
