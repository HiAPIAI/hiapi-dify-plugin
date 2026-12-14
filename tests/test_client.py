"""Tests use a fake HTTP session: no network, no real HiAPI calls."""

from __future__ import annotations

import io
import json

import pytest
import requests
from urllib3.response import HTTPResponse

from utils.client import (
    DuplicateRequestError,
    HiAPIClient,
    HiAPIError,
    IdempotencyConflictError,
    TaskFailedError,
    TaskTimeoutError,
)
from utils.generation import build_inputs, choose_image_field, parse_json_object, parse_url_list
from utils.models_catalog import ModelsCatalog


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, content=b""):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self._content = content
        self.closed = False

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, chunk_size=1024):
        for index in range(0, len(self._content), chunk_size):
            yield self._content[index : index + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    """Answers with queued responses and records every call."""

    def __init__(self, *answers):
        self.headers = {}
        self.calls = []
        self._answers = list(answers)

    def _answer(self, method, url, kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self._answers:
            raise AssertionError(f"unexpected extra request {method} {url}")
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)


def task_body(status, *, task_id="tk-1", output=None, error=None):
    data = {"taskId": task_id, "status": status, "model": "m"}
    if output is not None:
        data["output"] = output
    if error is not None:
        data["error"] = error
    return {"code": 200, "data": data, "message": "success"}


def client_with(*answers, poll_interval=0.001):
    session = FakeSession(*answers)
    client = HiAPIClient("test-key", session=session, poll_interval=poll_interval)
    return client, session


def test_submit_poll_and_return_outputs():
    success = task_body(
        "success",
        output=[
            {
                "artifactId": "1",
                "type": "image",
                "url": "https://temp.hiapi.sh/x/a.jpg",
                "expireAt": 1,
            }
        ],
    )
    client, session = client_with(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-1"}}),
        FakeResponse(200, task_body("queued")),
        FakeResponse(200, task_body("handling")),
        FakeResponse(200, success),
    )

    task_id = client.create_task("m", {"prompt": "x"})
    data = client.wait(task_id, timeout=5)

    assert task_id == "tk-1"
    assert [item["url"] for item in client.output_items(data)] == [
        "https://temp.hiapi.sh/x/a.jpg"
    ]
    assert session.calls[0]["json"] == {"model": "m", "input": {"prompt": "x"}, "storage": "temp"}
    assert session.calls[0]["headers"]["Idempotency-Key"]
    assert session.calls[1]["url"].endswith("/v1/tasks/tk-1")


def test_failed_task_reports_api_error_text():
    client, _ = client_with(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-9"}}),
        FakeResponse(
            200,
            task_body(
                "fail",
                task_id="tk-9",
                error={"code": "MODEL_BUSY", "message": "channel overloaded"},
            ),
        ),
    )
    task_id = client.create_task("m", {"prompt": "x"})
    with pytest.raises(TaskFailedError) as info:
        client.wait(task_id, timeout=5)
    assert "tk-9" in str(info.value)
    assert "channel overloaded" in str(info.value)
    assert "MODEL_BUSY" in str(info.value)


def test_timeout_keeps_task_id_and_status():
    client, _ = client_with(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-7"}}),
        *[FakeResponse(200, task_body("handling", task_id="tk-7"))] * 10,
        poll_interval=0.02,
    )
    task_id = client.create_task("m", {"prompt": "x"})
    with pytest.raises(TaskTimeoutError) as info:
        client.wait(task_id, timeout=0.05)
    assert info.value.task_id == "tk-7"
    assert info.value.status == "handling"
    assert "tk-7" in str(info.value)


def test_duplicate_in_flight_409_is_retried_with_same_key():
    client, session = client_with(
        FakeResponse(409, {"code": 409, "message": "request in progress"}),
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-2"}}),
    )
    task_id = client.create_task("m", {"prompt": "x"})
    assert task_id == "tk-2"
    keys = {call["headers"]["Idempotency-Key"] for call in session.calls}
    assert len(keys) == 1


def test_persistent_409_is_reported_clearly():
    client, session = client_with(
        *[FakeResponse(409, {"code": 409, "message": "request in progress"})] * 4
    )
    with pytest.raises(DuplicateRequestError) as info:
        client.create_task("m", {"prompt": "x"})
    assert len(session.calls) == 4
    assert "Idempotency-Key" in str(info.value)


def test_idempotency_conflict_422_is_not_retried():
    client, session = client_with(
        FakeResponse(422, {"code": 422, "message": "idempotency key reused"})
    )
    with pytest.raises(IdempotencyConflictError) as info:
        client.create_task("m", {"prompt": "x"})
    assert len(session.calls) == 1
    assert "idempotency key reused" in str(info.value)


def test_network_retry_reuses_the_same_idempotency_key():
    client, session = client_with(
        requests.ConnectionError("boom"),
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-3"}}),
    )
    task_id = client.create_task("m", {"prompt": "x"})
    assert task_id == "tk-3"
    assert len(session.calls) == 2
    assert (
        session.calls[0]["headers"]["Idempotency-Key"]
        == session.calls[1]["headers"]["Idempotency-Key"]
    )
    assert session.calls[0]["json"] == session.calls[1]["json"]


def test_ambiguous_submit_failure_warns_about_billing():
    client, _ = client_with(
        requests.ConnectionError("boom"),
        requests.Timeout("slow"),
        requests.ConnectionError("down"),
    )
    with pytest.raises(HiAPIError) as info:
        client.create_task("m", {"prompt": "x"})
    message = str(info.value)
    # It must not tell the user/LLM to simply retry: the task may already exist.
    assert "Do not resubmit blindly" in message
    assert "get_task" in message
    assert "Idempotency-Key" not in message


def test_oversized_file_is_not_buffered():
    """A 256 MB plugin budget cannot hold a big video: report the URL instead."""
    session = requests.Session()
    adapter = CapturingAdapter(body=b"x" * 2048)
    session.mount("https://", adapter)
    client = HiAPIClient("secret-key", session=session)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("utils.client.MAX_DOWNLOAD_BYTES", 1024)
    try:
        outcome = client.download("https://temp.hiapi.sh/big.mp4")
        assert not outcome.ok and outcome.reason == "too_large"
    finally:
        monkeypatch.undo()


def test_rejected_key_raises_auth_error():
    from utils.client import AuthError

    client, _ = client_with(FakeResponse(401, {"code": 401, "message": "invalid key"}))
    with pytest.raises(AuthError):
        client.check_credentials()


class CapturingAdapter(requests.adapters.BaseAdapter):
    """A real requests adapter that records the prepared request it receives."""

    def __init__(self, body=b"img", content_type="image/png"):
        super().__init__()
        self.body = body
        self.content_type = content_type
        self.requests = []

    def send(self, request, **kwargs):  # noqa: ANN001, ANN003
        self.requests.append(request)
        response = requests.Response()
        response.status_code = 200
        response.headers = requests.structures.CaseInsensitiveDict(
            {"Content-Type": self.content_type}
        )
        response.raw = HTTPResponse(
            body=io.BytesIO(self.body), preload_content=False, status=200
        )
        response.request = request
        return response

    def close(self):
        pass


def test_session_carries_no_authorization_default():
    """requests merges session headers into every request, so the key must not be one."""
    client = HiAPIClient("secret-key")
    prepared = client.session.prepare_request(
        requests.Request("GET", "https://cdn.example.com/a/b.png")
    )
    assert "Authorization" not in prepared.headers

    api_request = client.session.prepare_request(
        requests.Request("GET", f"{client.base_url}/v1/tasks/tk-1")
    )
    assert "Authorization" not in api_request.headers  # only added per call


def test_download_never_carries_the_key():
    """Result files are public URLs: no Authorization, whatever the host."""
    session = requests.Session()
    adapter = CapturingAdapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    client = HiAPIClient("secret-key", session=session)

    outcome = client.download("https://temp.hiapi.sh/a/b.png")
    assert outcome.ok and outcome.blob == b"img" and outcome.mime_type == "image/png"

    for url in [
        "https://temp.hiapi.sh/a/b.png",
        "https://cdn.example.com/a/b.png",
        "http://temp.hiapi.sh/a/b.png",
        "https://hiapi.sh.evil.example/a.png",
    ]:
        client.download(url)
        request = adapter.requests[-1]
        assert "Authorization" not in request.headers, url
        assert "authorization" not in {key.lower() for key in request.headers}

    prepared = session.prepare_request(
        requests.Request("GET", "https://cdn.example.com/a/c.png")
    )
    assert "Authorization" not in prepared.headers


def snapshot_file(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "known-model",
                        "category": "image",
                        "availability": "online",
                        "protocol": "tasks",
                        "input": [{"name": "prompt", "required": True}],
                    }
                ]
            }
        )
    )
    return path


def test_catalog_falls_back_to_snapshot_when_the_fetch_fails(tmp_path):
    def broken(url):
        raise requests.ConnectionError("offline")

    catalog = ModelsCatalog(
        snapshot_path=snapshot_file(tmp_path), fetcher=broken, ttl=0
    )
    assert catalog.lookup("known-model")["category"] == "image"
    assert catalog.source == "snapshot"


def test_catalog_uses_live_models_when_reachable(tmp_path):
    def fetcher(url):
        assert url.startswith("https://hiapi.ai/docs/models.json")
        return {"models": [{"id": "fresh-model", "category": "video", "input": []}]}

    catalog = ModelsCatalog(snapshot_path=snapshot_file(tmp_path), fetcher=fetcher)
    assert catalog.lookup("fresh-model")["category"] == "video"
    assert catalog.lookup("known-model") is None
    assert catalog.source == "remote"


def test_bundled_snapshot_contains_the_documented_models():
    catalog = ModelsCatalog(fetcher=lambda url: (_ for _ in ()).throw(RuntimeError))
    for model_id in (
        "flux-2-klein-4b/text-to-image",
        "gpt-image-2.5-flare@pro",
        "nano-banana-2",
        "seedance-2.0-mini",
        "qwen-audio-3.1-tts-flash",
    ):
        spec = catalog.lookup(model_id)
        assert spec, model_id
        assert spec["availability"] == "online"


def test_image_field_mapping_follows_the_model_schema():
    assert choose_image_field({"input": [{"name": "image_input"}]}, 2) == ("image_input", True)
    assert choose_image_field({"input": [{"name": "first_frame_url"}]}, 1, "video") == (
        "first_frame_url",
        False,
    )
    # A single reference image means "first frame" on video models ...
    video_spec = {"input": [{"name": "first_frame_url"}, {"name": "reference_image_urls"}]}
    assert choose_image_field(video_spec, 1, "video") == ("first_frame_url", False)
    # ... but several references have to go to the list field.
    assert choose_image_field(video_spec, 2, "video") == ("reference_image_urls", True)
    assert choose_image_field(None, 2) == ("image_urls", True)


def test_build_inputs_maps_urls_extra_params_and_audio_text_field():
    spec = {
        "input": [
            {"name": "prompt"},
            {"name": "first_frame_url"},
            {"name": "reference_image_urls"},
        ]
    }
    single = build_inputs(
        "video",
        {
            "prompt": "a cat",
            "image_urls": "https://a/1.png",
            "extra_params": '{"duration": 5, "resolution": "480p"}',
        },
        spec,
        "a cat",
    )
    assert single == {
        "prompt": "a cat",
        "first_frame_url": "https://a/1.png",
        "duration": 5,
        "resolution": "480p",
    }

    several = build_inputs(
        "video",
        {"prompt": "a cat", "image_urls": "https://a/1.png\nhttps://a/2.png"},
        spec,
        "a cat",
    )
    assert several == {
        "prompt": "a cat",
        "reference_image_urls": ["https://a/1.png", "https://a/2.png"],
    }

    audio_spec = {"input": [{"name": "prompt"}, {"name": "voice"}]}
    assert build_inputs("audio", {"text": "hello"}, audio_spec, "hello") == {
        "prompt": "hello"
    }
    assert build_inputs("audio", {"text": "hello"}, None, "hello") == {"text": "hello"}


def test_parse_helpers_explain_bad_input():
    assert parse_url_list(" a.png , b.png \n c.png ") == ["a.png", "b.png", "c.png"]
    assert parse_url_list('["a.png","b.png"]') == ["a.png", "b.png"]
    assert parse_json_object("") == {}
    with pytest.raises(ValueError, match="extra_params"):
        parse_json_object("{not json")
    with pytest.raises(ValueError, match="JSON object"):
        parse_json_object("[1,2]")



def test_exhausted_5xx_also_warns_about_a_possible_task():
    client, _ = client_with(*[FakeResponse(504, {"code": 504, "message": "gateway"})] * 3)
    with pytest.raises(HiAPIError) as info:
        client.create_task("m", {"prompt": "x"})
    message = str(info.value)
    assert "HTTP 504" in message
    assert "Do not resubmit blindly" in message


def test_base_url_must_be_https():
    from utils.client import HiAPIError, validate_base_url

    assert validate_base_url("https://api.hiapi.sh") == "https://api.hiapi.sh"
    assert validate_base_url("http://localhost:8000") == "http://localhost:8000"
    for bad in ("http://api.hiapi.sh", "ftp://api.hiapi.sh", "api.hiapi.sh", ""):
        with pytest.raises(HiAPIError, match="https"):
            validate_base_url(bad)
    with pytest.raises(HiAPIError, match="https"):
        HiAPIClient("k", base_url="http://api.hiapi.sh")


def test_bad_extra_params_explains_the_problem():
    with pytest.raises(ValueError, match=r"\(got list\)"):
        parse_json_object("[1, 2]")
