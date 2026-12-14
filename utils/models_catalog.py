"""HiAPI model catalog.

``https://hiapi.ai/docs/models.json`` is public (no key) and describes every
model: ``category``, ``availability``, ``protocol`` and the ``input`` schema.
The plugin uses it to

* reject a model that does not exist / is offline / is not a task model,
* pick the right input field names (``image_urls`` vs ``image_input`` vs
  ``first_frame_url``, ``text`` vs ``prompt``), so the same tool works across
  providers without hard-coding every model.

The network is not always reachable, so a snapshot of the same document is
bundled with the plugin and used whenever the live fetch fails. A catalog miss
never blocks a generation: unknown (brand new) model ids are passed through to
the API unchanged.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

MODELS_URL = os.environ.get("HIAPI_MODELS_URL") or "https://hiapi.ai/docs/models.json"
SNAPSHOT_PATH = (
    Path(__file__).resolve().parent.parent / "resources" / "models_snapshot.json"
)
CACHE_TTL_SECONDS = 1800
FETCH_TIMEOUT_SECONDS = 10

_LOCK = threading.Lock()
_CATALOG: "ModelsCatalog | None" = None


class ModelsCatalog:
    """Cached catalog of HiAPI models, with a bundled snapshot fallback."""

    def __init__(
        self,
        url: str = MODELS_URL,
        snapshot_path: Path = SNAPSHOT_PATH,
        *,
        fetcher: Callable[[str], list[dict[str, Any]]] | None = None,
        ttl: float = CACHE_TTL_SECONDS,
    ):
        self.url = url
        self.snapshot_path = snapshot_path
        self.ttl = ttl
        self._fetcher = fetcher
        self._models: dict[str, dict[str, Any]] | None = None
        self._loaded_at = 0.0
        self._source = "none"

    # ---------------------------------------------------------------- public
    @property
    def source(self) -> str:
        """``remote``, ``snapshot`` or ``none`` (nothing could be loaded)."""
        return self._source

    def models(self) -> dict[str, dict[str, Any]]:
        with _LOCK:
            stale = (time.monotonic() - self._loaded_at) > self.ttl
            if self._models is not None and not stale:
                return self._models
            models = self._load_remote()
            if models is not None:
                self._models, self._source = models, "remote"
                self._loaded_at = time.monotonic()
            elif self._models is None:
                snapshot = self._load_snapshot()
                self._models = snapshot or {}
                self._source = "snapshot" if snapshot else "none"
                self._loaded_at = time.monotonic()
            return self._models

    def lookup(self, model_id: str) -> dict[str, Any] | None:
        model_id = (model_id or "").strip()
        if not model_id:
            return None
        return self.models().get(model_id)

    def by_category(self, category: str) -> list[dict[str, Any]]:
        return [
            model
            for model in self.models().values()
            if model.get("category") == category
            and model.get("availability") == "online"
        ]

    @staticmethod
    def input_names(spec: dict[str, Any] | None) -> list[str]:
        if not spec:
            return []
        return [str(item.get("name")) for item in spec.get("input") or []]

    # --------------------------------------------------------------- loading
    def _load_remote(self) -> dict[str, dict[str, Any]] | None:
        try:
            if self._fetcher is not None:
                raw = self._fetcher(self.url)
            else:
                response = requests.get(self.url, timeout=FETCH_TIMEOUT_SECONDS)
                response.raise_for_status()
                raw = response.json()
        except Exception:  # network, JSON, timeouts: all fall back to snapshot
            return None
        return self._index(raw)

    def _load_snapshot(self) -> dict[str, dict[str, Any]] | None:
        try:
            raw = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return self._index(raw)

    @staticmethod
    def _index(raw: Any) -> dict[str, dict[str, Any]] | None:
        if isinstance(raw, dict):
            raw = raw.get("models")
        if not isinstance(raw, list):
            return None
        models: dict[str, dict[str, Any]] = {}
        for model in raw:
            if isinstance(model, dict) and model.get("id"):
                models[str(model["id"])] = model
        return models or None


def get_catalog() -> ModelsCatalog:
    """Process-wide catalog (one fetch per TTL, shared by every invocation)."""
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = ModelsCatalog()
    return _CATALOG
