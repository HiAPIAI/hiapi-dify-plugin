"""Shared "submit -> poll -> return files" flow for the generate_* tools.

The three generation tools differ only by category (image / video / audio), so
the whole flow lives here and each tool YAML/class stays a thin wrapper.

Behaviour that matters to users:

* ``wait=true`` (default) polls every 5 s and returns the generated file(s).
* ``wait=false`` returns the task id immediately; ``get_task`` collects later.
* Running out of waiting budget is **not** a failure: the task keeps running on
  HiAPI (and is billed), so the tool reports the task id instead of raising.
* A task that ends with ``status=fail`` raises, because nothing can be saved.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Generator
from typing import Any
from urllib.parse import urlparse

from dify_plugin.entities.tool import ToolInvokeMessage

from utils.client import (
    HiAPIClient,
    HiAPIError,
    TaskFailedError,
    TaskTimeoutError,
    env_float,
)
from utils.models_catalog import ModelsCatalog, get_catalog

# Waiting budgets (seconds) before the tool hands the task id back to the user.
# Dify aborts a plugin call after PLUGIN_DAEMON_TIMEOUT (600 s by default), so a
# tool must answer inside that window; anything longer is collected with
# get_task instead of being waited on.
DEFAULT_WAIT_SECONDS = {"image": 540, "video": 540, "audio": 300, "task": 540}
DEFAULT_MAX_WAIT_SECONDS = 540
TIMEOUT_ENV = {
    "image": "HIAPI_IMAGE_TIMEOUT_SECONDS",
    "video": "HIAPI_VIDEO_TIMEOUT_SECONDS",
    "audio": "HIAPI_AUDIO_TIMEOUT_SECONDS",
    "task": "HIAPI_TASK_TIMEOUT_SECONDS",
}

# Tool parameter that carries the prompt text for each category.
PROMPT_PARAM = {"image": "prompt", "video": "prompt", "audio": "text"}

# Image input field candidates, most specific first. A single reference image on
# a video model means "first frame"; on an image model it means "source image".
IMAGE_FIELD_CANDIDATES = {
    "image": (
        ("image_urls", True),
        ("image_input", True),
        ("image_url", False),
        ("reference_image_urls", True),
        ("reference_image_url", False),
        ("input_image_url", False),
    ),
    "video": (
        ("first_frame_url", False),
        ("image_urls", True),
        ("image_input", True),
        ("image_url", False),
        ("reference_image_urls", True),
        ("reference_image_url", False),
    ),
}
LIST_IMAGE_FIELDS = ("image_urls", "image_input", "reference_image_urls")

MIME_BY_EXTENSION = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}

EXTENSION_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
}


# --------------------------------------------------------------------- parsing
def parse_url_list(raw: Any) -> list[str]:
    """Accept a JSON array, a comma/newline separated string, or a list."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        values = [str(item) for item in raw]
    else:
        text = str(raw).strip()
        if not text:
            return []
        values = []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValueError(
                    "image_urls looks like a JSON array but could not be parsed:"
                    f" {exc}"
                ) from exc
            if not isinstance(parsed, list):
                raise ValueError("image_urls must be a JSON array or a list of URLs.")
            values = [str(item) for item in parsed]
        else:
            for chunk in text.replace("\n", ",").split(","):
                values.append(chunk)
    return [value.strip() for value in values if value and value.strip()]


def parse_json_object(raw: Any, field: str = "extra_params") -> dict[str, Any]:
    """Parse the free-form JSON object parameter."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw).strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValueError(
            f"{field} must be a JSON object such as "
            '{"resolution": "1K"}; it could not be parsed: '
            f"{exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ValueError(
            f"{field} must be a JSON object such as "
            '{"resolution": "1K"} (got {type(parsed).__name__}).'
        )
    return parsed


def max_wait_seconds() -> float:
    """Upper bound for a single tool call (Dify's plugin timeout is 600 s)."""
    return env_float("HIAPI_MAX_WAIT_SECONDS", DEFAULT_MAX_WAIT_SECONDS)


def resolve_timeout(
    category: str, params: dict[str, Any], default: float | None = None
) -> float:
    """Per-call waiting budget, clamped so Dify does not abort the call first."""
    value = None
    raw = params.get("timeout_seconds")
    if raw not in (None, ""):
        try:
            candidate = float(raw)
            if candidate > 0:
                value = candidate
        except (TypeError, ValueError):
            value = None
    if value is None:
        if default is not None:
            value = default
        else:
            value = env_float(
                TIMEOUT_ENV.get(category, ""),
                DEFAULT_WAIT_SECONDS.get(category, DEFAULT_MAX_WAIT_SECONDS),
            )
    return min(value, max_wait_seconds())


# ---------------------------------------------------------------- model schema
def prompt_field(category: str, spec: dict[str, Any] | None) -> str:
    names = ModelsCatalog.input_names(spec)
    if category == "audio":
        if names:
            if "text" in names:
                return "text"
            if "prompt" in names:
                return "prompt"
        return "text"
    if names and "prompt" not in names:
        return "text" if "text" in names else "prompt"
    return "prompt"


def choose_image_field(
    spec: dict[str, Any] | None, count: int, category: str = "image"
) -> tuple[str, bool]:
    """Pick the model's image input field. Returns ``(name, accepts_list)``."""
    names = set(ModelsCatalog.input_names(spec))
    if names:
        candidates = IMAGE_FIELD_CANDIDATES.get(category, IMAGE_FIELD_CANDIDATES["image"])
        if count > 1:
            # Several references: only a list field can hold them all.
            candidates = tuple(c for c in candidates if c[0] in LIST_IMAGE_FIELDS)
        for field, accepts_list in candidates:
            if field in names:
                return field, accepts_list
    # Unknown model (brand new id not in the catalog): HiAPI's common convention.
    return "image_urls", True


def validate_model(
    catalog: ModelsCatalog, model_id: str, category: str
) -> dict[str, Any] | None:
    """Best-effort catalog check. Unknown ids are passed through to the API."""
    spec = catalog.lookup(model_id)
    if not spec:
        return None
    availability = spec.get("availability")
    if availability and availability != "online":
        raise ValueError(
            f"Model '{model_id}' is '{availability}' on HiAPI right now. Pick"
            " another model or check https://hiapi.ai/models."
        )
    protocol = spec.get("protocol")
    if protocol and protocol != "tasks":
        raise ValueError(
            f"Model '{model_id}' is a '{protocol}' model; these tools only run"
            " asynchronous task models (protocol: tasks)."
        )
    actual = spec.get("category")
    if actual and actual != category:
        raise ValueError(
            f"Model '{model_id}' is a {actual} model, but this tool generates"
            f" {category}. Use the matching tool."
        )
    return spec


# ---------------------------------------------------------------- input build
def build_inputs(
    category: str,
    params: dict[str, Any],
    spec: dict[str, Any] | None,
    prompt_text: str,
) -> dict[str, Any]:
    inputs: dict[str, Any] = {prompt_field(category, spec): prompt_text}

    if category in ("image", "video"):
        urls = parse_url_list(params.get("image_urls"))
        if urls:
            field, accepts_list = choose_image_field(spec, len(urls), category)
            inputs[field] = urls if accepts_list else urls[0]

    extra = parse_json_object(params.get("extra_params"))
    inputs.update(extra)
    return inputs


# ------------------------------------------------------------------- messages
def _extension_from_url(url: str) -> str:
    path = urlparse(url).path
    _, ext = os.path.splitext(path)
    return ext.lower()


def _filename(url: str, mime: str, category: str) -> str:
    import uuid as _uuid

    ext = _extension_from_url(url) or EXTENSION_BY_MIME.get(mime, "")
    if not ext:
        ext = {"image": ".png", "video": ".mp4", "audio": ".mp3"}.get(category, "")
    return f"hiapi-{category}-{_uuid.uuid4().hex[:8]}{ext}"


def _summary(
    task_id: str, model_id: str, status: str, outputs: list[dict[str, Any]]
) -> str:
    lines = [
        f"HiAPI task {task_id} ({model_id}) finished with status '{status}'.",
    ]
    for item in outputs:
        lines.append(f"- {item.get('url')}")
    return "\n".join(lines)


def emit_outputs(
    tool: Any,
    category: str,
    client: HiAPIClient,
    data: dict[str, Any],
    model_id: str,
    task_id: str,
) -> Generator[ToolInvokeMessage, None, None]:
    """Yield the generated files, their URLs and a machine-readable summary."""
    outputs = client.output_items(data)
    files: list[dict[str, Any]] = []

    for item in outputs:
        url = str(item.get("url"))
        kind = str(item.get("type") or category)
        downloaded = client.download(url)
        if downloaded is not None:
            blob, mime = downloaded
            filename = _filename(url, mime, category)
            files.append({"url": url, "mime_type": mime, "filename": filename})
            yield tool.create_blob_message(
                blob,
                meta={"mime_type": mime, "filename": filename, "type": kind},
            )
        else:
            files.append({"url": url})
        if kind == "image":
            yield tool.create_image_message(url)

    status = str(data.get("status") or "success")
    yield tool.create_text_message(_summary(task_id, model_id, status, outputs))
    yield tool.create_json_message(
        {
            "task_id": task_id,
            "model": model_id,
            "status": status,
            "status_detail": "completed",
            "urls": [item.get("url") for item in outputs],
            "files": files,
            "outputs": outputs,
            "expire_at": [
                item.get("expireAt") for item in outputs if item.get("expireAt")
            ],
            "storage": data.get("storage"),
        }
    )


# ------------------------------------------------------------------ execution
def execute_generation(
    tool: Any, category: str, params: dict[str, Any]
) -> Generator[ToolInvokeMessage, None, None]:
    credentials = getattr(tool.runtime, "credentials", {}) or {}
    client = HiAPIClient(
        credentials.get("hiapi_api_key"),
        base_url=(credentials.get("base_url") or "").strip() or None,
    )
    catalog = get_catalog()

    prompt_text = str(params.get(PROMPT_PARAM[category]) or "").strip()
    if not prompt_text:
        raise ValueError(
            "The prompt is required"
            + (" (describe the image/video to generate)." if category != "audio" else " (the text to read out).")
        )

    model_id = str(params.get("model_id") or "").strip() or str(
        params.get("model") or ""
    ).strip()
    if not model_id:
        raise ValueError("Pick a model (or type a model id in 'Custom model id').")

    try:
        spec = validate_model(catalog, model_id, category)
        inputs = build_inputs(category, params, spec, prompt_text)
    except ValueError:
        raise
    except Exception:
        # A broken catalog must never block generation.
        inputs = build_inputs(category, params, None, prompt_text)

    # One key per user click; retries inside create_task reuse it, so a broken
    # connection cannot bill the same generation twice.
    task_id = client.create_task(
        model_id, inputs, idempotency_key=str(uuid.uuid4())
    )

    wait = params.get("wait")
    wait = True if wait is None else bool(wait)
    if not wait:
        yield tool.create_text_message(
            f"HiAPI task {task_id} was created with model '{model_id}' and is"
            " running in the background. Call the get_task tool with this task"
            " id to collect the result."
        )
        yield tool.create_json_message(
            {
                "task_id": task_id,
                "model": model_id,
                "status": "queued",
                "status_detail": "submitted",
                "urls": [],
                "input": inputs,
            }
        )
        return

    timeout = resolve_timeout(category, params)
    started = time.monotonic()
    try:
        data = client.wait(task_id, timeout)
    except TaskTimeoutError as exc:
        yield tool.create_text_message(
            f"{exc} The task was created {int(time.monotonic() - started)}s ago."
        )
        yield tool.create_json_message(
            {
                "task_id": task_id,
                "model": model_id,
                "status": exc.status,
                "status_detail": "timeout",
                "urls": [],
                "input": inputs,
                "waited_seconds": int(time.monotonic() - started),
            }
        )
        return
    except TaskFailedError as exc:
        raise ValueError(str(exc)) from exc
    except HiAPIError as exc:
        raise ValueError(
            f"{exc} (task id: {task_id} - keep it, the task may still be"
            " running; the get_task tool can collect it later)"
        ) from exc

    yield from emit_outputs(tool, category, client, data, model_id, task_id)


def run_task_lookup(
    tool: Any, params: dict[str, Any]
) -> Generator[ToolInvokeMessage, None, None]:
    """``get_task`` tool: report the current state, and the files once ready."""
    credentials = getattr(tool.runtime, "credentials", {}) or {}
    client = HiAPIClient(
        credentials.get("hiapi_api_key"),
        base_url=(credentials.get("base_url") or "").strip() or None,
    )

    task_id = str(params.get("task_id") or "").strip()
    if not task_id:
        raise ValueError(
            "The task id is required, e.g. tk-hiapi-01M9SM1CCQTX7DJ2RXTJ416RYD."
        )

    wait = bool(params.get("wait"))
    timeout = resolve_timeout("task", params, default=600)
    started = time.monotonic()

    try:
        data = client.wait(task_id, timeout) if wait else client.get_task(task_id)
    except TaskTimeoutError as exc:
        data = {"taskId": task_id, "status": exc.status}
        yield tool.create_text_message(str(exc))
        yield tool.create_json_message(
            {
                "task_id": task_id,
                "status": exc.status,
                "status_detail": "timeout",
                "urls": [],
                "waited_seconds": int(time.monotonic() - started),
            }
        )
        return
    except TaskFailedError as exc:
        raise ValueError(str(exc)) from exc
    except HiAPIError as exc:
        raise ValueError(str(exc)) from exc

    status = str(data.get("status") or "unknown").lower()
    model_id = str(data.get("model") or "")

    if status in ("success",) and client.output_items(data):
        yield from emit_outputs(tool, "file", client, data, model_id, task_id)
        return

    outputs = client.output_items(data)
    yield tool.create_text_message(
        f"HiAPI task {task_id}" + (f" ({model_id})" if model_id else "") +
        f" is '{data.get('status')}'." +
        ("\n" + "\n".join(f"- {item.get('url')}" for item in outputs) if outputs else "")
    )
    yield tool.create_json_message(
        {
            "task_id": task_id,
            "model": model_id,
            "status": data.get("status"),
            "status_detail": "running" if status not in ("fail", "failed") else "failed",
            "urls": [item.get("url") for item in outputs],
            "outputs": outputs,
            "error": data.get("error"),
        }
    )
