from imbue.mngr_kanpan.data_source import FIELD_SESSION_TITLE
from imbue.mngr_kanpan.data_source import StringField
from imbue.mngr_kanpan.data_sources.session_title import SessionTitleDataSource
from imbue.mngr_kanpan.testing import make_agent_details
from imbue.mngr_kanpan.testing import make_mngr_ctx


def test_session_title_data_source_is_local_with_a_session_title_column() -> None:
    data_source = SessionTitleDataSource()

    assert data_source.is_remote is False
    assert data_source.columns == {FIELD_SESSION_TITLE: "SESSION TITLE"}


def test_session_title_compute_shows_each_agents_published_session_title_and_blank_without_one() -> None:
    titled_agent = make_agent_details(name="titled-agent", session_title='Fix the "login" bug')
    untitled_agent = make_agent_details(name="untitled-agent")

    fields, errors = SessionTitleDataSource().compute(
        agents=(titled_agent, untitled_agent), cached_fields={}, mngr_ctx=make_mngr_ctx()
    )

    assert errors == []
    titled_field = fields[titled_agent.id][FIELD_SESSION_TITLE]
    untitled_field = fields[untitled_agent.id][FIELD_SESSION_TITLE]
    assert isinstance(titled_field, StringField)
    assert isinstance(untitled_field, StringField)
    assert titled_field.display().text == 'Fix the "login" bug'
    assert untitled_field.display().text == ""
