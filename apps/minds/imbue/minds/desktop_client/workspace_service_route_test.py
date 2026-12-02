from pathlib import Path

import httpx2
import pytest

from imbue.minds.desktop_client.testing import scripted_workspace_probe_server
from imbue.minds.desktop_client.testing import write_forward_ca_for_test
from imbue.minds.desktop_client.workspace_service_route import make_workspace_probe_client
from imbue.minds.desktop_client.workspace_service_route import probe_workspace_through_plugin
from imbue.mngr.primitives import AgentId


def test_probe_workspace_through_plugin_targets_root_path() -> None:
    """The probe hits ``/``, carrying the agent vhost in the Host header.

    Probing ``/`` deliberately decouples readiness from any particular app
    running inside the machine: a 200 only confirms that some web server is
    answering on the inner port, with no assumption about which routes it
    implements.
    """
    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, text="ok")

    workspace_id = AgentId.generate()
    with httpx2.Client(transport=httpx2.MockTransport(_capture)) as client:
        outcome = probe_workspace_through_plugin(
            probe_client=client, mngr_forward_port=18999, workspace_id=str(workspace_id)
        )

    assert outcome.is_ready
    assert outcome.summary == "HTTP 200"
    assert len(captured) == 1
    assert captured[0].url.path == "/"
    # The workspace vhost rides the Host header, not the URL host, so the
    # probe does not depend on ``*.localhost`` resolution. It is the
    # agent-keyed canonical origin: the plugin only redirects or refuses the
    # legacy host-keyed vhosts, so probing those could never see a 200.
    assert captured[0].headers["host"] == f"{workspace_id}.localhost"


def test_probe_workspace_through_plugin_surfaces_non_200_status() -> None:
    """A non-200 from the probed route surfaces as that status (not None / not 200).

    When the inner port answers but not with a 200 (e.g. a 503 while the server
    is still warming up), the probe returns that status so the caller's
    ``== 200`` check treats the machine as unready and the background loop
    records a probe failure, driving the agent toward STUCK.
    """

    def _capture(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(503, text="Service Unavailable")

    with httpx2.Client(transport=httpx2.MockTransport(_capture)) as client:
        outcome = probe_workspace_through_plugin(
            probe_client=client, mngr_forward_port=18999, workspace_id=str(AgentId.generate())
        )

    assert not outcome.is_ready
    assert outcome.status_code == 503
    assert outcome.summary == "HTTP 503"


@pytest.mark.parametrize(
    "raised, expected_summary",
    [
        (httpx2.ConnectError("[Errno 61] Connection refused"), "ConnectError: [Errno 61] Connection refused"),
        # httpx2 raises its timeouts and read errors with an empty message, so
        # the class name is the whole of what there is to report.
        (httpx2.ReadTimeout(""), "ReadTimeout"),
    ],
    ids=("refused", "timed-out"),
)
def test_probe_workspace_through_plugin_names_the_transport_failure(raised: Exception, expected_summary: str) -> None:
    """A probe that never got a response reports which failure it was, not a bare None.

    The readiness wait and the probe loop both discard everything but "was it a
    200", so this summary is the only place the reason a probe keeps failing
    can be read from -- a refused connection, a timeout and a 503 each point at
    a different component.
    """

    def _fail(request: httpx2.Request) -> httpx2.Response:
        raise raised

    with httpx2.Client(transport=httpx2.MockTransport(_fail)) as client:
        outcome = probe_workspace_through_plugin(
            probe_client=client, mngr_forward_port=18999, workspace_id=str(AgentId.generate())
        )

    assert not outcome.is_ready
    assert outcome.status_code is None
    assert outcome.summary == expected_summary


def test_probe_client_refuses_a_proxy_signed_by_another_ca(tmp_path: Path) -> None:
    """The probe client trusts the CA at its path and nothing else, so an impostor on the port gets no cookie.

    The preauth cookie the client carries is accepted by the plugin as the
    owner, which is what makes verifying the proxy matter even on loopback.
    """
    other_ca_cert_path = tmp_path / "other-ca.pem"
    write_forward_ca_for_test(other_ca_cert_path)
    with scripted_workspace_probe_server(ca_cert_path=tmp_path / "forward-ca.pem", not_ready_count=0) as port:
        with make_workspace_probe_client(
            preauth_cookie="any-preauth", probe_timeout_seconds=5.0, ca_cert_path=other_ca_cert_path
        ) as client:
            outcome = probe_workspace_through_plugin(
                probe_client=client, mngr_forward_port=port, workspace_id=str(AgentId.generate())
            )

    assert not outcome.is_ready
    assert outcome.status_code is None
    assert "CERTIFICATE_VERIFY_FAILED" in outcome.summary, outcome.summary


def test_probe_workspace_uses_https_scheme() -> None:
    """The loopback probe dials https, matching the TLS + HTTP/2 proxy.

    The probe must hit the same transport the proxy speaks; a mismatch would
    make every readiness probe fail the TLS handshake (or hit a closed http
    port).
    """
    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, text="ok")

    with httpx2.Client(transport=httpx2.MockTransport(_capture)) as client:
        probe_workspace_through_plugin(
            probe_client=client, mngr_forward_port=18999, workspace_id=str(AgentId.generate())
        )

    assert captured[0].url.scheme == "https"
    assert captured[0].url.host == "127.0.0.1"
