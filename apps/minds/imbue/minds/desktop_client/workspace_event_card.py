"""The feed card for a system event about one workspace.

Kept apart from :mod:`error_notifications` so the modules that raise such
events (backup setup, create) need not import the recovery machinery that
module depends on.
"""

from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.notification_feed import SystemEventCard
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.mngr.primitives import AgentId


def build_workspace_system_event_card(
    agent_id: AgentId, title: str, body: str, link_path: str, backend_resolver: BackendResolverInterface
) -> SystemEventCard:
    """A system event about one workspace, headed by its display name and accent as the resolver knows them now."""
    return SystemEventCard(
        title=title,
        body=body,
        workspace_agent_id=str(agent_id),
        workspace_name=backend_resolver.get_workspace_name(agent_id) or str(agent_id)[:8],
        workspace_accent=backend_resolver.get_workspace_color(agent_id) or DEFAULT_WORKSPACE_COLOR,
        link_path=link_path,
    )
