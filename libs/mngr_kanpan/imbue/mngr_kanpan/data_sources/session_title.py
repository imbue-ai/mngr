from collections.abc import Sequence

from pydantic import TypeAdapter

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.interfaces.data_types import AgentDetails
from imbue.mngr.primitives import AgentId
from imbue.mngr_kanpan.data_source import FIELD_SESSION_TITLE
from imbue.mngr_kanpan.data_source import FieldValue
from imbue.mngr_kanpan.data_source import STRING_FIELD_ADAPTER
from imbue.mngr_kanpan.data_source import StringField
from imbue.mngr_kanpan.data_source import now_utc


class SessionTitleDataSource(FrozenModel):
    """Shows each agent's `session_title`, the session title its harness reports, as `mngr list` publishes it."""

    @property
    def name(self) -> str:
        return FIELD_SESSION_TITLE

    @property
    def is_remote(self) -> bool:
        return False

    @property
    def columns(self) -> dict[str, str]:
        return {FIELD_SESSION_TITLE: "SESSION TITLE"}

    @property
    def field_types(self) -> dict[str, TypeAdapter[FieldValue]]:
        return {FIELD_SESSION_TITLE: STRING_FIELD_ADAPTER}

    def compute(
        self,
        agents: tuple[AgentDetails, ...],
        cached_fields: dict[AgentId, dict[str, FieldValue]],
        mngr_ctx: MngrContext,
    ) -> tuple[dict[AgentId, dict[str, FieldValue]], Sequence[str]]:
        now = now_utc()
        # Every agent gets a field, empty value included: a local refresh merges over the
        # previous snapshot, so an omitted field would keep an earlier session_title on the board.
        fields: dict[AgentId, dict[str, FieldValue]] = {
            agent.id: {FIELD_SESSION_TITLE: StringField(value=agent.session_title or "", created=now)}
            for agent in agents
        }
        return fields, []
