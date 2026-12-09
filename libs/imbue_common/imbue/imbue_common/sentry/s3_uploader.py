import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timezone
from enum import auto
from typing import Any

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import HTTPClientError
from loguru import logger
from pydantic import PrivateAttr

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel

EXTRAS_UPLOADED_FILES_KEY = "uploaded_files"

# The specific S3 bucket name (and the environment -> bucket mapping) is project-specific
# config supplied by the caller; this library only takes a concrete bucket name.
DEFAULT_REGION = "us-west-2"
# rather arbitrary but better to err on the side of caution when going from the current unbounded
MAXIMUM_QUEUED_S3_UPLOADS = 50
# How many uploads may be in flight at once. A report's attachment sweep is on the order of ten
# files, so this clears one in a round or two rather than serializing it. Pinned rather than left
# to the pool default (min(32, cpu_count + 4)) because each worker holds its own client and, once it
# has connected, its own copy of the CA bundle -- about 1MB of resident memory per worker.
S3_UPLOAD_THREAD_COUNT = 8


class UploadOutcome(UpperCaseStrEnum):
    """What a confirmed upload came to."""

    WRITTEN = auto()
    # The request never got an answer (no connection, a timeout, a dropped connection), or S3 answered
    # that it could not serve it right now (5xx, 408, 429): the same upload may well land later.
    RETRYABLE_FAILURE = auto()
    # S3 refused the request itself (a 403, an object too large, a malformed request): trying again
    # only repeats the refusal.
    FAILED = auto()
    # There was nothing to upload: the staged file was never written, or was gone by the time it was read.
    NOTHING_TO_UPLOAD = auto()


# The HTTP statuses S3 answers with when the request may succeed if made again.
_RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({408, 429})


def _is_retryable_client_error(error: ClientError) -> bool:
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return isinstance(status, int) and (status >= 500 or status in _RETRYABLE_HTTP_STATUSES)


class _ThreadS3Client(threading.local):
    """Holds the calling thread's S3 client, defaulting to none until that thread creates one."""

    client: Any = None


class _S3Uploader(FrozenModel):
    bucket: str
    region: str
    maximum_concurrency: int = MAXIMUM_QUEUED_S3_UPLOADS

    # One S3 client per upload thread, never shared. A boto3 client owns a single urllib3
    # PoolManager and therefore a single SSLContext, and urllib3 calls load_verify_locations()
    # on that context for every new connection it opens -- which mutates the context's OpenSSL
    # X509_STORE. OpenSSL walks that same store's lookup list *without* holding the store lock
    # while verifying a peer certificate, so a shared client segfaults the whole process when
    # several uploads open their connections at once (openssl/openssl#24480, closed as caller
    # error). A client per thread gives each handshake its own store, with no concurrent writer.
    _thread_client: _ThreadS3Client = PrivateAttr(default_factory=_ThreadS3Client)
    # This uploader's own session, rather than the process-global default one that plain
    # boto3.client() resolves: other modules create clients off that default without any lock, so a
    # lock here could not make it safe. Building a client mutates its session's service-model cache,
    # which is why only client *creation* is serialized; the clients themselves are then used
    # without holding the lock. Sharing one session also keeps that cache warm, so only the first
    # client is expensive to build.
    _session: boto3.Session = PrivateAttr()
    _client_creation_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    # protects access to the thread collections
    _thread_pool: ThreadPoolExecutor = PrivateAttr()
    _thread_limiter: threading.Semaphore = PrivateAttr()

    def model_post_init(self, context) -> None:
        self._session = boto3.Session()
        self._thread_pool = ThreadPoolExecutor(max_workers=S3_UPLOAD_THREAD_COUNT, thread_name_prefix="s3_upload")
        # Unfortunately, there's no safe access to the queue size of the thread pool so calculating that number precisely
        # using a semaphore. Each queued up uploads acquires a single value and returns it only after its thread is done
        # interacting with S3. The value of the semaphore at any given time is the number of available work slots, and
        # it cannot go negative. The semaphore is bounded purely to track that there are no more releases than acquisitions.
        self._thread_limiter = threading.BoundedSemaphore(self.maximum_concurrency)

    def _client_for_current_thread(self) -> Any:
        """Return the calling thread's S3 client, creating it on first use."""
        if self._thread_client.client is None:
            with self._client_creation_lock:
                # NOTE: we use an unsigned client to avoid the need to provide AWS credentials.
                self._thread_client.client = self._session.client(
                    "s3", region_name=self.region, config=Config(signature_version=UNSIGNED)
                )
        return self._thread_client.client

    def _upload_thread(self, key: str, contents: bytes) -> None:
        try:
            logger.debug("Uploading to s3://{}/{}", self.bucket, key)
            # NOTE: we use put_object instead of upload_file because we don't want multipart uploads
            # multipart uploads are not allowed for unsigned clients
            self._client_for_current_thread().put_object(
                Bucket=self.bucket,
                Key=key,
                Body=contents,
            )
            logger.debug("Done uploading to s3://{}/{}", self.bucket, key)
        except Exception as e:
            logger.info("Failed to upload {} to S3: {}", key, e)
            # if re-raised, who would even catch this exception?
        finally:
            self._thread_limiter.release()

    def s3_uri_from_key(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def upload_if_possible(self, key: str, contents: bytes) -> str | None:
        """Returns the S3 URL of the upload or None if the upload is not possible"""
        if not self._thread_limiter.acquire(timeout=0):
            logger.debug(
                "Skipping upload to {key}, maximum concurrent uploads in progress already (limit={limit})",
                key=key,
                limit=self.maximum_concurrency,
            )
            return None

        try:
            self._thread_pool.submit(self._upload_thread, key, contents)
        except Exception as e:
            # we have to release the semaphore since the thread didn't start
            # this shouldn't ever happen but the docs for `.submit` don't promise
            # anything
            self._thread_limiter.release()
            logger.debug("Failed to queue a thread for an upload to {key}: {e}", key=key, e=e)
            return None

        return self.s3_uri_from_key(key)

    def upload_now(self, key: str, contents: bytes) -> UploadOutcome:
        """Write ``contents`` to ``key`` on the calling thread, and say whether it landed and, if not, whether it may later.

        For a caller already off the request path that needs to know the upload landed so it can try
        again (a bug report's background collection): ``upload_if_possible`` only queues the work, and
        a queued upload that fails is logged and gone.
        """
        try:
            self._client_for_current_thread().put_object(Bucket=self.bucket, Key=key, Body=contents)
        except (BotoConnectionError, HTTPClientError) as e:
            logger.warning("Failed to upload {} to S3: {}", key, e)
            return UploadOutcome.RETRYABLE_FAILURE
        except ClientError as e:
            logger.warning("Failed to upload {} to S3: {}", key, e)
            return UploadOutcome.RETRYABLE_FAILURE if _is_retryable_client_error(e) else UploadOutcome.FAILED
        except BotoCoreError as e:
            logger.warning("Failed to upload {} to S3: {}", key, e)
            return UploadOutcome.FAILED
        return UploadOutcome.WRITTEN

    def wait_for_all_uploads(self, timeout: float | None, is_shutting_down: bool) -> bool:
        """Waits for all the uploads that may still be in progress or queued.

        When is_shutting_down is True, the function will block until all uploads are completed and will disable any
        future use of the uploader.

        The is_shutting_down parameter is meant to be overridden only in tests as a way to checkpoint before
        proceeding to schedule more work.
        """
        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + timeout

        # tracks the number of work slots from semaphore that this function already acquired
        # if all self.maximum_concurrency values are collected then we guarantee that no other
        # work is queue or in progress
        n = 0

        # a fast pass to collect available tickets before we start waiting and log messages to the user.
        while self._thread_limiter.acquire(timeout=0):
            n += 1

        while (deadline is None or time.monotonic() < deadline) and n < self.maximum_concurrency:
            if is_shutting_down:
                logger.info(
                    "Please stand by: waiting for remaining uploads to finish! Still uploading: {} reports",
                    self.maximum_concurrency - n,
                )
            timeout = None if deadline is None else deadline - time.monotonic()
            if self._thread_limiter.acquire(timeout=timeout):
                n += 1

        all_done = n == self.maximum_concurrency
        if is_shutting_down:
            # block more work from getting scheduled in case we didn't gobble up all the slots
            # this may also make the semaphore out of sync, as cancelled queued features will not
            # release theirs
            self._thread_pool.shutdown(wait=False, cancel_futures=True)
            if not all_done:
                logger.info(
                    "Failed to upload the S3 reports after timeout reached (timeout={}), {} reports still uploading",
                    timeout,
                    self.maximum_concurrency - n,
                )
        elif n > 0:
            # allow further work
            logger.debug("Letting go of {n} slots", n=n)
            self._thread_limiter.release(n)

        return all_done


# FIXME: move the methods below to error-handling specific module and get rid of this global variable if possible
_S3_UPLOADER: _S3Uploader | None = None


def setup_s3_uploads(bucket: str, region: str = DEFAULT_REGION) -> None:
    """Set up S3 upload settings for the given bucket."""
    global _S3_UPLOADER
    if _S3_UPLOADER is not None:
        logger.debug("S3 upload settings already initialized, skipping setup")
        return
    _S3_UPLOADER = _S3Uploader(bucket=bucket, region=region)


def get_s3_upload_key(key_prefix: str, key_suffix: str) -> str:
    """Get a URL for an S3 upload."""
    key = (
        "_".join(
            [
                key_prefix,
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S"),
                uuid.uuid4().hex,
            ]
        )
        + key_suffix
    )
    return key


def get_s3_upload_url(key: str) -> str | None:
    """Get a URL for an S3 upload."""
    if _S3_UPLOADER is None:
        logger.info("S3 upload settings not initialized. Skipping upload.")
        return None
    return _S3_UPLOADER.s3_uri_from_key(key)


def upload_to_s3_with_key(key: str, contents: bytes) -> str | None:
    """Upload a file to S3 and return the S3 URL. Returns None if upload is not possible."""
    if _S3_UPLOADER is None:
        logger.info("S3 upload settings not initialized. Skipping upload.")
        return None
    return _S3_UPLOADER.upload_if_possible(key, contents)


def upload_to_s3_with_key_now(key: str, contents: bytes) -> UploadOutcome:
    """Upload to S3 on the calling thread (see ``_S3Uploader.upload_now``); FAILED when uploads are not set up."""
    if _S3_UPLOADER is None:
        logger.info("S3 upload settings not initialized. Skipping upload.")
        return UploadOutcome.FAILED
    return _S3_UPLOADER.upload_now(key, contents)


def upload_to_s3(key_prefix: str, key_suffix: str, contents: bytes) -> str | None:
    """Upload a file to S3 in the background."""
    if _S3_UPLOADER is None:
        logger.info("S3 upload settings not initialized. Skipping upload.")
        return None

    key = get_s3_upload_key(key_prefix, key_suffix)
    return upload_to_s3_with_key(key, contents)


def wait_for_s3_uploads(timeout: float | None, is_shutting_down: bool) -> bool | None:
    logger.info("Checking whether S3 uploads are still in progress!")
    if _S3_UPLOADER is None:
        return None

    return _S3_UPLOADER.wait_for_all_uploads(timeout=timeout, is_shutting_down=is_shutting_down)
