from imbue.imbue_common.conftest_hooks import register_conftest_hooks
from imbue.mngr.utils.logging import suppress_warnings
from imbue.mngr.utils.plugin_testing import register_plugin_test_fixtures
from imbue.mngr_grok.testing import register_grok_agent_environment_fixtures

suppress_warnings()
register_conftest_hooks(globals())
register_plugin_test_fixtures(globals())
register_grok_agent_environment_fixtures(globals())
