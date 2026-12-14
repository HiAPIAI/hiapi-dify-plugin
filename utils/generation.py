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
    MAX_DOWNLOAD_BYTES,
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
# Part of the call budget kept for pulling the result files after the task ends.
DOWNLOAD_RESERVE_SECONDS = 45.0
MIN_DOWNLOAD_SECONDS = 5.0
DEFAULT_MAX_WAIT_SECONDS = 540
TIMEOUT_ENV = {
    "image": "HIAPI_IMAGE_TIMEOUT_SECONDS",
    "video": "HIAPI_VIDEO_TIMEOUT_SECONDS",
    "audio": "HIAPI_AUDIO_TIMEOUT_SECONDS",
    "task": "HIAPI_TASK_TIMEOUT_SECONDS",
}

# Tool parameter that carries the prompt text for each category.
PROMPT_PARAM = {"image": "prompt", "video": "prompt", "audio": "text"}

# Reference-image input fields, most specific first, mirroring the HiAPI
# ComfyUI node's catalog (py/hiapi_catalog.py) so both clients agree. The field
# names come from the live models.json; a model that appears later is matched by
# the name heuristic in ``is_image_field`` instead.
IMAGE_FIELD_CANDIDATES = (
    "image_urls",
    "image_input",
    "input_urls",  # gpt-image-2/image-to-image ("1 to 16 reference images")
    "image_url",
    "images",  # ideogram-v4.6/image-to-image, flux-3-video
    "image",  # seedream-5.0-flash, flux-1-fill-pro, grok-imagine-image-2.0
    "input_image",  # flux-1-kontext-max
    "first_frame_url",
    "first_frame_image",  # minimax-h3-lite/image-to-video
    "last_frame_url",
    "last_frame_image",
    "start_image_url",  # happywan/image-to-video
    "end_image_url",
    "reference_image_urls",
    "reference_image_url",
    "reference_image",  # happyhorse-1.1/reference-to-video (string[])
    "image_prompt",  # flux-1.1-pro: BFL's image prompting input is an image URL
    "mask_url",
    "mask",
    "markup_url",
    "init_image_url",
    "person_image_url",
    "product_image_url",
    "model_image",
    "garment_image",
    "style_image",
    "subject_image",
)
# Names that look like image inputs but carry a prompt, an enum or a count.
IMAGE_FIELD_EXCLUDE = frozenset(
    {"image_size", "image_quality", "num_images", "images_per_prompt", "reference_image_strength"}
)
# models.json types: arrays and plain strings; some entries are "unknown".
LIST_FIELD_TYPES = frozenset({"string[]", "array", "array[string]", "array[file]"})
SCALAR_FIELD_TYPES = frozenset({"string", "unknown", ""})
IMAGE_NAME_TOKENS = ("image", "mask", "markup")
IMAGE_NAME_SUFFIXES = ("_url", "_urls", "_image", "_images")
# Fields that mean "the first frame"; a single reference image on a video model
# belongs there, not in a generic list field.
FIRST_FRAME_FIELDS = (
    "first_frame_url",
    "first_frame_image",
    "start_image_url",
    "image_url",
)
LAST_FRAME_FIELDS = ("last_frame_url", "last_frame_image", "end_image_url")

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
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mp4": ".m4a",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
}
DEFAULT_EXTENSION_BY_KIND = {"image": ".png", "video": ".mp4", "audio": ".mp3"}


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
            f'{{"resolution": "1K"}} (got {type(parsed).__name__}).'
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


def is_image_field(name: str, field_type: str) -> bool:
    """True only for inputs that really take a picture URL."""
    name = str(name or "")
    if not name or name in IMAGE_FIELD_EXCLUDE:
        return False
    if field_type not in LIST_FIELD_TYPES and field_type not in SCALAR_FIELD_TYPES:
        return False
    if name in IMAGE_FIELD_CANDIDATES:
        return True
    return any(token in name for token in IMAGE_NAME_TOKENS) and name.endswith(
        IMAGE_NAME_SUFFIXES
    )


# List-looking names, used when a model entry has no usable type ("unknown").
LIST_IMAGE_FIELD_NAMES = frozenset(
    {
        "image_urls",
        "images",
        "image_input",
        "input_urls",
        "reference_image_urls",
        "reference_image",
    }
)


def is_list_field(name: str, field_type: str) -> bool:
    if field_type in LIST_FIELD_TYPES:
        return True
    if field_type not in SCALAR_FIELD_TYPES:
        return False
    return name in LIST_IMAGE_FIELD_NAMES or name.endswith(("_urls", "_images"))


def image_input_fields(spec: dict[str, Any] | None) -> list[tuple[str, bool]]:
    """Image inputs of a model as ``(name, accepts_list)``, most specific first."""
    if not spec:
        return []
    typed = {
        str(item.get("name")): str(item.get("type") or "unknown")
        for item in spec.get("input") or []
        if item.get("name")
    }
    ordered = [name for name in IMAGE_FIELD_CANDIDATES if name in typed]
    # Future model with a field name we do not know yet.
    ordered += [
        name
        for name in typed
        if name not in ordered and is_image_field(name, typed[name])
    ]
    return [
        (name, is_list_field(name, typed[name]))
        for name in ordered
        if is_image_field(name, typed[name])
    ]


def choose_image_field(
    spec: dict[str, Any] | None, count: int, category: str = "image"
) -> tuple[str, bool]:
    """Pick the model's image input field. Returns ``(name, accepts_list)``."""
    fields = image_input_fields(spec)
    if fields:
        if category == "video" and count == 1:
            # One picture for a video model means the first frame.
            for wanted in FIRST_FRAME_FIELDS:
                for name, accepts_list in fields:
                    if name == wanted:
                        return name, accepts_list
        if count > 1:
            for name, accepts_list in fields:
                if accepts_list:
                    return name, True
        return fields[0]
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
def image_assignments(
    spec: dict[str, Any] | None,
    urls: list[str],
    category: str,
    model_id: str,
) -> dict[str, Any]:
    """Map reference image URLs onto the fields of the selected model.

    A model without a list field takes one picture only: passing several is a
    user mistake, and sending them to a field the model does not have would be
    a confusing 422 later, so it is rejected here with an explicit message.
    """
    if not urls:
        return {}
    if spec is None:
        # Unknown (brand new) model id: HiAPI's convention for image input.
        return {"image_urls": urls}

    fields = image_input_fields(spec)
    if not fields:
        raise ValueError(
            f"Model '{model_id}' does not take reference images. Remove"
            " 'Image URLs' or pick an image-to-image / image-to-video model."
        )
    if len(urls) == 1:
        field, accepts_list = choose_image_field(spec, 1, category)
        return {field: urls if accepts_list else urls[0]}

    for name, accepts_list in fields:
        if accepts_list:
            return {name: urls}

    available = {name for name, _ in fields}
    first = next((name for name in FIRST_FRAME_FIELDS if name in available), None)
    last = next((name for name in LAST_FRAME_FIELDS if name in available), None)
    if len(urls) == 2 and first and last:
        # seedance-style "first frame + last frame" models.
        return {first: urls[0], last: urls[1]}

    raise ValueError(
        f"Model '{model_id}' accepts a single reference image"
        f" ({', '.join(sorted(available))}), but {len(urls)} URLs were given."
        " Pass one URL or choose a model with a multi-image field."
    )


def apply_schema_defaults(spec: dict[str, Any] | None, inputs: dict[str, Any]) -> None:
    """Fill required fields that the model itself documents a default for.

    The catalog marks e.g. seedance's ``duration``/``resolution`` as required even
    though the model publishes a default, so a bare prompt would otherwise be
    rejected for a missing field.
    """
    if not spec:
        return
    for item in spec.get("input") or []:
        name = str(item.get("name") or "")
        if not name or name in inputs or not item.get("required"):
            continue
        default = item.get("default")
        if default is not None:
            inputs[name] = default


def build_inputs(
    category: str,
    params: dict[str, Any],
    spec: dict[str, Any] | None,
    prompt_text: str,
) -> dict[str, Any]:
    inputs: dict[str, Any] = {prompt_field(category, spec): prompt_text}
    model_id = str((spec or {}).get("id") or "the selected model")

    if category in ("image", "video"):
        urls = parse_url_list(params.get("image_urls"))
        inputs.update(image_assignments(spec, urls, category, model_id))

    apply_schema_defaults(spec, inputs)

    extra = parse_json_object(params.get("extra_params"))
    inputs.update(extra)
    return inputs


# ------------------------------------------------------------------- messages
def human_size(num_bytes: int) -> str:
    """Short human readable size for user facing messages."""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.0f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes} bytes"


def _extension_from_url(url: str) -> str:
    path = urlparse(url).path
    _, ext = os.path.splitext(path)
    return ext.lower()


def output_filename(url: str, mime: str, kind: str) -> str:
    """A filename with an extension Dify can preview (kind comes from the API)."""
    import uuid as _uuid

    ext = (
        _extension_from_url(url)
        or EXTENSION_BY_MIME.get((mime or "").split(";")[0].strip().lower(), "")
        or DEFAULT_EXTENSION_BY_KIND.get(kind, "")
    )
    return f"hiapi-{kind or 'file'}-{_uuid.uuid4().hex[:8]}{ext}"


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
    deadline: float | None = None,
) -> Generator[ToolInvokeMessage, None, None]:
    """Yield the generated files, their URLs and a machine-readable summary."""
    outputs = client.output_items(data)
    files: list[dict[str, Any]] = []

    for item in outputs:
        url = str(item.get("url"))
        kind = str(item.get("type") or category)
        remaining = None if deadline is None else deadline - time.monotonic()
        outcome = client.download(
            url, timeout=None if remaining is None else max(MIN_DOWNLOAD_SECONDS, remaining)
        )
        if outcome.ok:
            filename = output_filename(url, outcome.mime_type, kind)
            files.append(
                {
                    "url": url,
                    "mime_type": outcome.mime_type,
                    "filename": filename,
                }
            )
            yield tool.create_blob_message(
                outcome.blob,
                meta={"mime_type": outcome.mime_type, "filename": filename, "type": kind},
            )
        else:
            files.append({"url": url, "inline": False, "reason": outcome.reason or "failed"})
            if outcome.reason == "too_large":
                yield tool.create_text_message(
                    f"The generated {kind} is larger than the"
                    f" {human_size(MAX_DOWNLOAD_BYTES)} inline limit, so it is"
                    f" returned as a link instead of a file: {url}"
                )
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

    # The budget covers the whole call (submit + polling + download), because
    # Dify measures the same window when it enforces PLUGIN_DAEMON_TIMEOUT.
    budget = resolve_timeout(category, params)
    started = time.monotonic()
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

    deadline = started + budget
    remaining = deadline - time.monotonic() - DOWNLOAD_RESERVE_SECONDS
    try:
        data = client.wait(task_id, max(0.0, remaining))
    except TaskTimeoutError as exc:
        yield tool.create_text_message(
            f"{exc} The task was created {int(time.monotonic() - started)}s ago."
            " Do not call this tool again (that would bill a second task): use"
            " get_task with this task id."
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

    yield from emit_outputs(
        tool, category, client, data, model_id, task_id, deadline=deadline
    )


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
    budget = resolve_timeout("task", params)
    started = time.monotonic()
    deadline = started + budget

    try:
        if wait:
            remaining = deadline - time.monotonic() - DOWNLOAD_RESERVE_SECONDS
            data = client.wait(task_id, max(0.0, remaining))
        else:
            data = client.get_task(task_id)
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
        yield from emit_outputs(
            tool, "file", client, data, model_id, task_id, deadline=deadline
        )
        return

    outputs = client.output_items(data)
    summary = (
        f"HiAPI task {task_id}"
        + (f" ({model_id})" if model_id else "")
        + f" is '{data.get('status')}'."
    )
    if status in ("fail", "failed", "error", "cancelled", "canceled"):
        # Same wording as wait=true, so a failed task explains itself here too.
        summary = client.failure_message(data, task_id)
    elif outputs:
        summary += "\n" + "\n".join(f"- {item.get('url')}" for item in outputs)
    yield tool.create_text_message(summary)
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
