"""HiAPI REST client used by the Dify tools.

Only documented endpoints are used:

* ``POST /v1/tasks``            create an asynchronous media task
* ``GET /v1/tasks/{task_id}``   read a task (status + outputs)
* ``GET /v1/account/balance``   cheap authenticated call for credential checks

HiAPI answers with the envelope ``{"code": 200, "data": ..., "message": ...}``;
anything else is surfaced with the platform message so users read an actionable
sentence instead of a bare HTTP status.

Billing safety: every generation sends a freshly generated ``Idempotency-Key``.
Retries for that same generation reuse the key, so a retried submit is answered
with the original task instead of charging twice.
"""

from __future__ import annotations

import os
import platform
import re
import time
import uuid
from pathlib import Path
from typing import Any, NamedTuple

import requests

DEFAULT_BASE_URL = "https://api.hiapi.sh"
DEFAULT_POLL_INTERVAL_SECONDS = 5.0

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 30
SUBMIT_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 120
# manifest.yaml grants 256 MB; Python + SDK + the catalog snapshot already use a
# large part of it, and a blob is copied several times on its way to Dify, so the
# inline limit stays small. Larger results are returned as a URL instead.
MAX_DOWNLOAD_BYTES = 24 * 1024 * 1024

# One extra attempt per ambiguous submit failure (network error / 5xx).
CREATE_RETRIES = 2
# A 409 means "same idempotency key still in flight"; wait for it to settle.
DUPLICATE_RETRIES = 3
# Read-only polls tolerate transient errors.
POLL_RETRIES = 2
RETRY_BASE_DELAY = 1.5
TRANSIENT_HTTP_STATUSES = (429, 500, 502, 503, 504)

SUCCESS_STATUSES = ("success",)
FAILURE_STATUSES = ("fail", "failed", "error", "cancelled", "canceled")


class DownloadOutcome(NamedTuple):
    """Result of fetching a generated file.

    ``blob`` is ``None`` when the file could not be inlined; ``reason`` then says
    why (``too_large`` or ``failed``) so the caller can explain it instead of
    failing the whole call.
    """

    blob: bytes | None
    mime_type: str
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.blob is not None


class HiAPIError(Exception):
    """Any failure reported by the HiAPI API or by the transport."""


class AuthError(HiAPIError):
    """The API key was rejected."""


class TaskNotFoundError(HiAPIError):
    """The task id does not exist (or expired)."""


class TaskFailedError(HiAPIError):
    """The task finished with status ``fail``."""


class TaskTimeoutError(HiAPIError):
    """The task is still running after the waiting budget ran out."""

    def __init__(self, message: str, task_id: str, status: str):
        super().__init__(message)
        self.task_id = task_id
        self.status = status


class DuplicateRequestError(HiAPIError):
    """A request with the same idempotency key is still being processed."""


class IdempotencyConflictError(HiAPIError):
    """The same idempotency key was already used with a different body."""


def plugin_version() -> str:
    """Read the plugin version from ``manifest.yaml`` (best effort)."""
    try:
        manifest = Path(__file__).resolve().parent.parent / "manifest.yaml"
        match = re.search(
            r"^version:\s*(\S+)", manifest.read_text(encoding="utf-8"), re.MULTILINE
        )
        if match:
            return match.group(1)
    except OSError:
        pass
    return "unknown"


def _client_os() -> str:
    system = platform.system().lower()
    return "win32" if system == "windows" else (system or "unknown")


ALLOWED_DEBUG_BASE_URLS = ("http://localhost", "http://127.0.0.1", "http://[::1]")


def validate_base_url(url: str) -> str:
    """Refuse anything that would send the API key over plain text.

    The credential is a free text field, so a typo (``http://…``) must not leak
    the key. ``http://localhost`` / ``http://127.0.0.1`` stay allowed for local
    testing against a HiAPI-compatible stub.
    """
    parsed = requests.utils.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return url
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return url
    raise HiAPIError(
        f"The API base URL must be https (got '{url}'). Use"
        " https://api.hiapi.sh unless HiAPI support gave you another endpoint."
    )


def env_float(name: str, default: float) -> float:
    """Read a positive float from the environment, ignoring junk values."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class HiAPIClient:
    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        *,
        session: requests.Session | None = None,
        poll_interval: float | None = None,
    ):
        api_key = (api_key or "").strip()
        if not api_key:
            raise AuthError("HiAPI API key is required.")
        self.api_key = api_key
        self.base_url = validate_base_url(
            (base_url or os.environ.get("HIAPI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        )
        self.session = session or requests.Session()
        # The API key is *not* a session default header: requests merges session
        # headers into every request, so a session default would also travel to
        # third-party result URLs. It is attached per request instead (below).
        self.session.headers.update(
            {"User-Agent": f"hiapi-dify-plugin/{plugin_version()} ({_client_os()})"}
        )
        self.poll_interval = poll_interval or env_float(
            "HIAPI_POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL_SECONDS
        )

    @property
    def auth_headers(self) -> dict[str, str]:
        """Headers for calls to the HiAPI API itself (never a session default)."""
        return {"Authorization": f"Bearer {self.api_key}"}

    # ------------------------------------------------------------------ HTTP
    def _unwrap(self, response: requests.Response, context: str) -> Any:
        try:
            body = response.json()
        except ValueError:
            body = None

        message = ""
        code = None
        if isinstance(body, dict):
            message = str(body.get("message") or body.get("error") or "")
            code = body.get("code")

        if response.status_code in (401, 403):
            raise AuthError(
                f"{context} was rejected (HTTP {response.status_code})."
                f" Check the HiAPI API key. {message}".strip()
            )
        if response.status_code == 404:
            raise TaskNotFoundError(
                message or f"{context} failed: HTTP 404 (not found)."
            )
        if not response.ok:
            raise HiAPIError(
                f"{context} failed: HTTP {response.status_code}"
                + (f" - {message}" if message else ".")
            )

        if isinstance(body, dict) and code is not None and str(code) != "200":
            raise HiAPIError(message or f"{context} returned code {code}.")
        if isinstance(body, dict) and "data" in body:
            return body.get("data")
        return body

    def check_credentials(self) -> dict[str, Any]:
        """Cheap authenticated call; raises :class:`AuthError` on a bad key."""
        response = self.session.get(
            f"{self.base_url}/v1/account/balance",
            headers=self.auth_headers,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
        )
        data = self._unwrap(response, "Checking the HiAPI API key")
        return data if isinstance(data, dict) else {}

    def create_task(
        self,
        model: str,
        inputs: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        storage: str = "temp",
        callback_url: str | None = None,
    ) -> str:
        """Submit a task and return its id.

        ``idempotency_key`` must be stable across retries of the same user
        action: HiAPI then replays the original task instead of billing again.
        """
        key = idempotency_key or str(uuid.uuid4())
        payload: dict[str, Any] = {
            "model": model,
            "input": inputs,
            "storage": storage or "temp",
        }
        if callback_url:
            payload["callback"] = {"url": callback_url}

        context = f"Creating a task with model '{model}'"
        url = f"{self.base_url}/v1/tasks"
        last_error = ""
        attempt = 0
        duplicate_attempts = 0
        while True:
            try:
                response = self.session.post(
                    url,
                    json=payload,
                    headers={**self.auth_headers, "Idempotency-Key": key},
                    timeout=(CONNECT_TIMEOUT, SUBMIT_TIMEOUT),
                )
            except requests.RequestException as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < CREATE_RETRIES:
                    attempt += 1
                    time.sleep(RETRY_BASE_DELAY * attempt)
                    continue
                raise HiAPIError(
                    f"{context} failed with no confirmed response"
                    f" ({last_error}). A task may already have been created. Do"
                    " not resubmit blindly: open the HiAPI dashboard"
                    " (https://hiapi.ai/en/dashboard) and check the recent"
                    " tasks, or collect an existing task with get_task."
                ) from exc

            if response.status_code == 409:
                duplicate_attempts += 1
                if duplicate_attempts <= DUPLICATE_RETRIES:
                    time.sleep(RETRY_BASE_DELAY * duplicate_attempts)
                    continue
                raise DuplicateRequestError(
                    f"{context}: HiAPI reports that a request with the same"
                    " Idempotency-Key is still being processed. Please try again"
                    " in a moment."
                )
            if response.status_code == 422:
                message = ""
                try:
                    message = str((response.json() or {}).get("message") or "")
                except ValueError:
                    pass
                raise IdempotencyConflictError(
                    f"{context}: the Idempotency-Key {key} was already used with"
                    f" a different request body. {message}".strip()
                )
            if response.status_code in TRANSIENT_HTTP_STATUSES:
                last_error = f"HTTP {response.status_code}"
                if attempt < CREATE_RETRIES:
                    attempt += 1
                    time.sleep(RETRY_BASE_DELAY * attempt)
                    continue
                # A gateway 5xx after retries is as ambiguous as a dropped
                # connection: the task may exist, so warn before a resubmit.
                raise HiAPIError(
                    f"{context} failed: {last_error} after {attempt + 1}"
                    f" attempts. A task may already have been created. Do not"
                    " resubmit blindly: check the recent tasks on the HiAPI"
                    " dashboard (https://hiapi.ai/en/dashboard), or collect an"
                    " existing task with get_task."
                )

            data = self._unwrap(response, context)
            task_id = (data or {}).get("taskId") or (data or {}).get("task_id")
            if not task_id:
                raise HiAPIError(
                    f"{context}: HiAPI did not return a taskId"
                    f" ({data!r}). No task was created."
                )
            return str(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        """Read a task, tolerating short transient failures (read-only)."""
        task_id = (task_id or "").strip()
        if not task_id:
            raise HiAPIError("A task id is required.")
        context = f"Fetching task {task_id}"
        url = f"{self.base_url}/v1/tasks/{task_id}"
        last_error = ""
        for attempt in range(POLL_RETRIES + 1):
            try:
                response = self.session.get(
                    url,
                    headers=self.auth_headers,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
                if response.status_code not in TRANSIENT_HTTP_STATUSES:
                    data = self._unwrap(response, context)
                    return data if isinstance(data, dict) else {}
                last_error = f"HTTP {response.status_code}"
            except requests.RequestException as exc:
                last_error = type(exc).__name__
            if attempt < POLL_RETRIES:
                time.sleep(RETRY_BASE_DELAY * (attempt + 1))
        raise HiAPIError(
            f"{context} failed after {POLL_RETRIES + 1} attempts ({last_error})."
            " The task keeps running on HiAPI; call get_task again with the"
            f" same task id ({task_id})."
        )

    # ------------------------------------------------------------------ poll
    def wait(
        self,
        task_id: str,
        timeout: float,
        *,
        interval: float | None = None,
    ) -> dict[str, Any]:
        """Poll until the task succeeds, fails, or ``timeout`` seconds elapse."""
        interval = max(0.1, interval or self.poll_interval)
        deadline = time.monotonic() + max(0.0, timeout)
        status = "unknown"
        while True:
            data = self.get_task(task_id)
            status = str((data or {}).get("status") or "unknown").lower()
            if status in SUCCESS_STATUSES:
                return data
            if status in FAILURE_STATUSES:
                raise TaskFailedError(self.failure_message(data, task_id))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TaskTimeoutError(
                    f"Task {task_id} is still '{status}' after"
                    f" {int(timeout)}s of waiting. The task keeps running on"
                    " HiAPI and will be billed normally; call get_task with the"
                    f" task id {task_id} later to collect the result.",
                    task_id=task_id,
                    status=status,
                )
            time.sleep(min(interval, remaining))

    @staticmethod
    def failure_message(data: dict[str, Any], task_id: str) -> str:
        error = (data or {}).get("error") or {}
        if isinstance(error, dict):
            code = error.get("code")
            text = error.get("message")
            detail = f"{text} [{code}]" if text and code else (text or code)
        else:
            detail = str(error)
        message = (data or {}).get("message")
        if not detail and isinstance(message, str) and message.lower() != "success":
            detail = message
        return (
            f"Task {task_id} failed"
            + (f": {detail}" if detail else "")
            + ". Nothing else was charged by the plugin; check the HiAPI"
            " dashboard for this task id."
        )

    # -------------------------------------------------------------- outputs
    @staticmethod
    def output_items(data: dict[str, Any]) -> list[dict[str, Any]]:
        output = (data or {}).get("output") or []
        items: list[dict[str, Any]] = []
        for item in output:
            if isinstance(item, str):
                items.append({"url": item})
            elif isinstance(item, dict) and item.get("url"):
                items.append(item)
        return items

    def download(self, url: str, timeout: float | None = None) -> DownloadOutcome:
        """Fetch a result file into memory, bounded by ``MAX_DOWNLOAD_BYTES``.

        Result files are public storage URLs, so this request never carries the
        API key - not even for hiapi.sh hosts. The key only ever goes to the API
        base URL (``self.auth_headers`` is attached per API call). The session
        itself has no Authorization default, so anonymous here means anonymous.

        Never raises: a too large or broken file comes back with ``blob=None``
        and a reason, and the caller returns the URL instead.
        """
        try:
            response = self.session.get(
                url,
                timeout=(
                    CONNECT_TIMEOUT,
                    max(1.0, min(DOWNLOAD_TIMEOUT, timeout or DOWNLOAD_TIMEOUT)),
                ),
                stream=True,
            )
        except requests.RequestException:
            return DownloadOutcome(None, "", "failed")
        try:
            if not response.ok:
                return DownloadOutcome(None, "", "failed")
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                return DownloadOutcome(None, mime or "application/octet-stream", "too_large")
            buffer = bytearray()
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                buffer.extend(chunk)
                if len(buffer) > MAX_DOWNLOAD_BYTES:
                    # Stop downloading an oversized file instead of buffering it.
                    return DownloadOutcome(
                        None, mime or "application/octet-stream", "too_large"
                    )
        except requests.RequestException:
            return DownloadOutcome(None, "", "failed")
        finally:
            response.close()
        if not buffer:
            return DownloadOutcome(None, "", "failed")
        return DownloadOutcome(bytes(buffer), mime or "application/octet-stream")
