import threading
from functools import partial
from typing import Any

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError
from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber

from imbue.imbue_common.sentry.s3_uploader import DEFAULT_REGION
from imbue.imbue_common.sentry.s3_uploader import S3_UPLOAD_THREAD_COUNT
from imbue.imbue_common.sentry.s3_uploader import UploadOutcome
from imbue.imbue_common.sentry.s3_uploader import _S3Uploader

# must stay under the suite's per-test timeout so a stuck thread fails here, with a useful message
_THREAD_WAIT_TIMEOUT_SECONDS = 5.0


def test_each_upload_thread_gets_its_own_client_and_reuses_it() -> None:
    """Concurrent uploads must never share one S3 client (and therefore one SSLContext).

    Each thread must also reuse its own client, so the isolation does not become a client per upload.
    """
    uploader = _S3Uploader(bucket="unused-test-bucket", region=DEFAULT_REGION)
    # every thread reaches client creation at the same moment, so concurrent creation is exercised
    start_barrier = threading.Barrier(S3_UPLOAD_THREAD_COUNT)
    clients_by_thread: dict[int, tuple[Any, Any]] = {}
    results_lock = threading.Lock()

    def collect_clients() -> None:
        start_barrier.wait(timeout=_THREAD_WAIT_TIMEOUT_SECONDS)
        first_client = uploader._client_for_current_thread()
        second_client = uploader._client_for_current_thread()
        with results_lock:
            clients_by_thread[threading.get_ident()] = (first_client, second_client)

    threads = [threading.Thread(target=collect_clients) for _ in range(S3_UPLOAD_THREAD_COUNT)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=_THREAD_WAIT_TIMEOUT_SECONDS)
        assert not thread.is_alive(), "an upload thread never finished acquiring its client"

    assert len(clients_by_thread) == S3_UPLOAD_THREAD_COUNT

    for first_client, second_client in clients_by_thread.values():
        assert first_client is second_client

    distinct_client_ids = {id(first_client) for first_client, _ in clients_by_thread.values()}
    assert len(distinct_client_ids) == S3_UPLOAD_THREAD_COUNT


def _uploader_on(client: Any) -> _S3Uploader:
    """An uploader whose calling thread already holds ``client``, so ``upload_now`` sends through it."""
    uploader = _S3Uploader(bucket="unused-test-bucket", region=DEFAULT_REGION)
    uploader._thread_client.client = client
    return uploader


def _s3_client_without_retries() -> Any:
    """A client shaped like the uploader's own, minus botocore's internal retries, so a failure surfaces at once."""
    return boto3.Session().client(
        "s3",
        region_name=DEFAULT_REGION,
        config=Config(signature_version=UNSIGNED, retries={"total_max_attempts": 1}),
    )


def _raise_before_sending(error: Exception, **_kwargs: Any) -> None:
    raise error


def test_a_written_object_is_reported_written() -> None:
    client = _s3_client_without_retries()
    with Stubber(client) as stubber:
        stubber.add_response("put_object", {})
        outcome = _uploader_on(client).upload_now("key", b"contents")

    assert outcome == UploadOutcome.WRITTEN


@pytest.mark.parametrize(
    ("http_status", "expected"),
    [
        (500, UploadOutcome.RETRYABLE_FAILURE),
        (503, UploadOutcome.RETRYABLE_FAILURE),
        (408, UploadOutcome.RETRYABLE_FAILURE),
        (429, UploadOutcome.RETRYABLE_FAILURE),
        (400, UploadOutcome.FAILED),
        (403, UploadOutcome.FAILED),
    ],
)
def test_an_s3_error_answer_is_retryable_only_when_the_same_request_may_later_succeed(
    http_status: int, expected: UploadOutcome
) -> None:
    client = _s3_client_without_retries()
    with Stubber(client) as stubber:
        stubber.add_client_error("put_object", http_status_code=http_status)
        outcome = _uploader_on(client).upload_now("key", b"contents")

    assert outcome == expected


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="https://unreachable.invalid"),
        ReadTimeoutError(endpoint_url="https://unreachable.invalid"),
    ],
)
def test_a_request_that_never_got_an_answer_is_retryable(error: Exception) -> None:
    client = _s3_client_without_retries()
    client.meta.events.register("before-send.s3.PutObject", partial(_raise_before_sending, error))

    assert _uploader_on(client).upload_now("key", b"contents") == UploadOutcome.RETRYABLE_FAILURE
