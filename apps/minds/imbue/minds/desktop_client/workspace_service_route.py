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
from imbue.minds.desktop_client.data_types import WorkspaceProbeOutcome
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


# Path the workspace-readiness / health probes hit through the plugin. We probe
# ``/`` and treat any 200 as "ready" -- deliberately *not* coupled to any
# particular application running inside the workspace. The probe only confirms
# that some web server is up and answering on the inner port; it makes no
# assumption about which app that is or which routes it implements.
_WORKSPACE_PROBE_PATH: Final[str] = "/"


def probe_workspace_through_plugin(
    probe_client: httpx2.Client, mngr_forward_port: int, workspace_id: str
) -> WorkspaceProbeOutcome:
    """Issue a single probe through the plugin to the workspace's inner web server.

    Probes ``/`` (see ``_WORKSPACE_PROBE_PATH``) with a client from
    ``make_workspace_probe_client``. Reports the HTTP status observed (a 200
    means some web server is up and answering on the inner port), or the
    transport failure that produced no response (connect error, mid-stream
    EOF, read timeout). This is the one definition of "ready" Imbue Studio
    has, which is what makes every readiness check in it agree on the answer.

    ``workspace_id`` is the workspace's id (``agent-<hex>``, its services
    agent's id) -- the canonical vhost the plugin routes workspace origins on.
    Legacy ``host-<hex>`` vhosts must not be probed: the plugin only ever
    redirects or refuses those, so they can never answer 200. The vhost rides
    an explicit ``Host`` header while the URL targets loopback directly, which
    keeps the probe from depending on ``*.localhost`` name resolution (not
    available on a bare Linux host, where only ``localhost`` itself reliably
    resolves).

    A failure at the transport layer is reported by name rather than
    swallowed: it is the only record of *why* a probe never saw a 200, and a
    probe that fails while the renderer is connected through the same plugin
    cannot be diagnosed without it.
    """
    probe_url = f"{MNGR_FORWARD_SCHEME}://127.0.0.1:{mngr_forward_port}{_WORKSPACE_PROBE_PATH}"
    try:
        response = probe_client.get(probe_url, headers={"Host": f"{workspace_id}.localhost"})
    except (httpx2.ConnectError, httpx2.RemoteProtocolError, httpx2.ReadError, httpx2.TimeoutException) as e:
        return WorkspaceProbeOutcome(status_code=None, failure=describe_forward_transport_failure(e))
    return WorkspaceProbeOutcome(status_code=response.status_code)


# How long a cold-booted workspace is given to answer its first HTTP 200 through
# the plugin. First-boot provisioning (uv sync, npm ci + run build for the
# system_interface frontend) regularly takes 90-180s on a fresh VM or Docker
# host, so this is sized for the slow end of a cold boot rather than the typical
# one. The probe is cheap, so a generous ceiling costs nothing.
#
# Every wait for a cold-booted workspace's interface is sized from this one
# number, so a create and a recovery can never drift into disagreeing about how
# long a cold boot takes.
WORKSPACE_READY_TIMEOUT_SECONDS: Final[float] = 300.0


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
