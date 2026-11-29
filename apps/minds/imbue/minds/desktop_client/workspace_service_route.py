"""How the desktop reaches a service of a workspace through ``mngr forward``.

Every service a workspace registers owns an origin of the proxy,
``<service>.<workspace id>.localhost``. A request for one goes to the proxy's
port on loopback with that origin as its ``Host``, the proxy's session cookie,
and the proxy's local CA trusted; the proxy stamps the owner's identity on it
and hands it to the service.
"""

import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import AgentId
from imbue.mngr_forward.primitives import MNGR_FORWARD_SESSION_COOKIE_NAME
from imbue.mngr_forward.primitives import ServiceLabel

# Scheme of the `mngr forward` proxy origin. Imbue Studio always runs the proxy with
# `--use-http2`, so it terminates TLS and the probe/redirect URLs the Python
# side builds are always `https`.
MNGR_FORWARD_SCHEME: Final[str] = "https"


def make_workspace_probe_client(
    preauth_cookie: str, probe_timeout_seconds: float, ca_cert_path: Path
) -> httpx2.Client:
    """Construct a reusable httpx2.Client preconfigured for workspace probes.

    Callers that probe in a tight poll loop should construct one of these and
    pass it to ``probe_workspace_through_plugin`` on each iteration.

    The proxy serves TLS (HTTP/2) under a leaf signed by its persistent local
    CA, whose certificate is at ``ca_cert_path`` (see
    ``imbue.mngr_forward.tls.local_ca_cert_path``). The client trusts that CA
    and nothing else, so the preauth cookie, which the plugin accepts as the
    owner, only ever reaches the proxy that minted the CA. The probes dial
    ``127.0.0.1``, which the leaf names among its SANs, so hostname
    verification stays on; the workspace vhost rides the ``Host`` header.
    """
    return httpx2.Client(
        timeout=probe_timeout_seconds,
        follow_redirects=False,
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: preauth_cookie},
        verify=ssl.create_default_context(cafile=str(ca_cert_path)),
    )


# What a client the route builds waits for an answer unless a request says otherwise: a service on
# the workspace's own machine answering from its own state.
FORWARD_REQUEST_TIMEOUT_SECONDS: Final[float] = 10.0


class WorkspaceServiceForwardRoute(FrozenModel):
    """How the desktop reaches a workspace's services through ``mngr forward``: the proxy's port and a client for it."""

    forward_port: int = Field(description="The port the ``mngr forward`` proxy listens on, on loopback")
    make_client: Callable[[], httpx2.Client] = Field(
        description="Builds a client the proxy accepts: its session cookie set and its local CA trusted"
    )

    @property
    def base_url(self) -> str:
        """The proxy's own address; which workspace and which service a request is for rides its ``Host`` header."""
        return f"{MNGR_FORWARD_SCHEME}://127.0.0.1:{self.forward_port}"

    def service_url(self, path: str) -> str:
        """The proxy's URL for a path of a service."""
        return f"{self.base_url}{path}"


@pure
def service_forward_host(service_name: ServiceLabel, workspace_agent_id: AgentId) -> str:
    """The ``Host`` the proxy routes to the named service of the workspace.

    The proxy resolves an origin label it holds no mapping for as the service's registered name, so
    the name works where the service's minted label (``<name>-<rand>``) is not known.
    """
    return f"{service_name}.{workspace_agent_id}.localhost"


def make_workspace_service_forward_route(
    forward_port: int, preauth_cookie: str, ca_cert_path: Path
) -> WorkspaceServiceForwardRoute:
    """The route through the running proxy, with the client configuration the workspace readiness probe uses."""
    return WorkspaceServiceForwardRoute(
        forward_port=forward_port,
        make_client=lambda: make_workspace_probe_client(
            preauth_cookie=preauth_cookie,
            probe_timeout_seconds=FORWARD_REQUEST_TIMEOUT_SECONDS,
            ca_cert_path=ca_cert_path,
        ),
    )


def forward_answer_detail(response: httpx2.Response) -> str:
    """The ``detail`` of a JSON error answer (the service's own words), else the bare status."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("detail"), str) and body["detail"]:
        return body["detail"]
    return f"HTTP {response.status_code}"


def describe_forward_transport_failure(error: httpx2.RequestError) -> str:
    # httpx2 leaves several transport errors without a message, so the class name is all there is then.
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__
