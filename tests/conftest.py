import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    """Keep the retry paths in tests instant."""
    monkeypatch.setattr("utils.client.RETRY_BASE_DELAY", 0.01)
