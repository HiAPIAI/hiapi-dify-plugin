"""End-to-end tool flow with a fake transport: no network, no billing."""

from __future__ import annotations

import time

import pytest

import utils.generation as generation
from utils.client import HiAPIClient
from utils.models_catalog import ModelsCatalog

from test_client import FakeResponse, FakeSession, task_body


class FakeTool:
    """Captures the messages a Dify tool would emit."""

    def __init__(self, credentials=None):
        self.messages = []
        self.runtime = type(
            "Runtime",
            (),
            {
                "credentials": (
                    {"hiapi_api_key": "test-key"} if credentials is None else credentials
                )
            },
        )()

    def create_text_message(self, text):
        message = ("text", text)
        self.messages.append(message)
        return message

    def create_json_message(self, payload):
        message = ("json", payload)
        self.messages.append(message)
        return message

    def create_blob_message(self, blob, meta=None):
        message = ("blob", blob, meta)
        self.messages.append(message)
        return message

    def create_image_message(self, url):
        message = ("image", url)
        self.messages.append(message)
        return message


@pytest.fixture
def catalog(monkeypatch):
    catalog = ModelsCatalog(
        fetcher=lambda url: {
            "models": [
                {
                    "id": "img-model",
                    "category": "image",
                    "availability": "online",
                    "protocol": "tasks",
                    "input": [{"name": "prompt", "required": True}],
                }
            ]
        }
    )
    monkeypatch.setattr(generation, "get_catalog", lambda: catalog)
    return catalog


@pytest.fixture
def transport(monkeypatch):
    def factory(*answers):
        session = FakeSession(*answers)
        monkeypatch.setattr(
            generation,
            "HiAPIClient",
            lambda key, base_url=None: HiAPIClient(
                key, base_url=base_url, session=session, poll_interval=0.001
            ),
        )
        return session

    return factory


def test_wait_true_returns_the_file_url_and_task_id(catalog, transport):
    success = task_body(
        "success",
        task_id="tk-42",
        output=[
            {
                "artifactId": "1",
                "type": "image",
                "url": "https://temp.hiapi.sh/x/out.jpg",
                "expireAt": 1,
            }
        ],
    )
    transport(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-42"}}),
        FakeResponse(200, success),
        FakeResponse(200, content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"}),
    )

    tool = FakeTool()
    params = {"prompt": "a cat", "model": "img-model", "wait": True}
    list(generation.execute_generation(tool, "image", params))

    kinds = [message[0] for message in tool.messages]
    # The file arrives once, as a blob; no duplicate preview message.
    assert kinds == ["blob", "text", "json"]
    blob = tool.messages[0]
    assert blob[1] == b"jpeg-bytes"
    assert blob[2]["mime_type"] == "image/jpeg"
    payload = tool.messages[-1][1]
    assert payload["task_id"] == "tk-42"
    assert payload["urls"] == ["https://temp.hiapi.sh/x/out.jpg"]
    assert payload["status"] == "success"


def test_wait_false_returns_the_task_id_without_polling(catalog, transport):
    session = transport(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-43"}})
    )
    tool = FakeTool()
    list(
        generation.execute_generation(
            tool, "image", {"prompt": "a cat", "model": "img-model", "wait": False}
        )
    )

    assert len(session.calls) == 1  # only the submit
    payload = tool.messages[-1][1]
    assert payload["task_id"] == "tk-43"
    assert payload["status_detail"] == "submitted"


def test_timeout_returns_the_task_id_instead_of_an_error(catalog, transport, monkeypatch):
    monkeypatch.setattr(generation, "DOWNLOAD_RESERVE_SECONDS", 0.0)
    transport(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-44"}}),
        *[FakeResponse(200, task_body("handling", task_id="tk-44"))] * 10,
    )
    tool = FakeTool()
    list(
        generation.execute_generation(
            tool,
            "image",
            {"prompt": "a cat", "model": "img-model", "timeout_seconds": 0.05},
        )
    )
    payload = tool.messages[-1][1]
    assert payload["task_id"] == "tk-44"
    assert payload["status_detail"] == "timeout"


def test_category_mismatch_is_explained_before_any_request(catalog, transport):
    session = transport()
    tool = FakeTool()
    with pytest.raises(ValueError, match="image model"):
        list(generation.execute_generation(tool, "video", {"prompt": "a cat", "model": "img-model"}))
    assert session.calls == []


def test_missing_credentials_fail_fast(transport):
    transport()
    tool = FakeTool(credentials={})
    with pytest.raises(Exception, match="API key"):
        list(
        generation.execute_generation(tool, "image", {"prompt": "a cat", "model": "img-model"})
    )


def test_get_task_reports_running_status(catalog, transport):
    transport(FakeResponse(200, task_body("handling", task_id="tk-45")))
    tool = FakeTool()
    list(generation.run_task_lookup(tool, {"task_id": "tk-45"}))
    payload = tool.messages[-1][1]
    assert payload["status"] == "handling"
    assert payload["status_detail"] == "running"


def test_wait_budget_stays_below_difys_plugin_timeout(monkeypatch):
    """Dify aborts a plugin call after 600 s, so a tool must answer sooner."""
    monkeypatch.delenv("HIAPI_MAX_WAIT_SECONDS", raising=False)
    assert generation.resolve_timeout("image", {}) <= 540
    assert generation.resolve_timeout("video", {}) <= 540
    assert generation.resolve_timeout("task", {}) <= 540
    # An explicit request is clamped too, unless the deployment raises the cap.
    assert generation.resolve_timeout("video", {"timeout_seconds": 1800}) == 540
    monkeypatch.setenv("HIAPI_MAX_WAIT_SECONDS", "1500")
    assert generation.resolve_timeout("video", {"timeout_seconds": 1800}) == 1500
    assert generation.resolve_timeout("image", {"timeout_seconds": 120}) == 120


def test_get_task_honours_its_own_timeout_env(monkeypatch):
    """HIAPI_TASK_TIMEOUT_SECONDS must reach get_task, not be shadowed by a default."""
    monkeypatch.delenv("HIAPI_MAX_WAIT_SECONDS", raising=False)
    monkeypatch.setenv("HIAPI_TASK_TIMEOUT_SECONDS", "120")

    seen = {}

    class StubClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self, task_id, timeout):
            seen["timeout"] = timeout
            return {"taskId": task_id, "status": "handling", "model": "m"}

        def get_task(self, task_id):
            return {"taskId": task_id, "status": "handling", "model": "m"}

        @staticmethod
        def output_items(data):
            return []

    monkeypatch.setattr(generation, "DOWNLOAD_RESERVE_SECONDS", 0.0)
    monkeypatch.setattr(generation, "HiAPIClient", StubClient)
    tool = FakeTool()
    list(generation.run_task_lookup(tool, {"task_id": "tk-1", "wait": True}))
    assert 119.0 < seen["timeout"] <= 120.0
    assert generation.resolve_timeout("task", {}) == 120


def snapshot_catalog(tmp_path=None):
    """Catalog backed by the bundled snapshot (no network)."""

    def offline(url):
        raise RuntimeError("offline")

    return ModelsCatalog(fetcher=offline)


@pytest.mark.parametrize(
    ("model_id", "urls", "expected"),
    [
        # field `image`, type listed as "unknown" in models.json
        ("seedream-5.0-flash", ["https://a/1.png"], {"image": "https://a/1.png"}),
        # field `images` (string[])
        (
            "ideogram-v4.6/image-to-image",
            ["https://a/1.png", "https://a/2.png"],
            {"images": ["https://a/1.png", "https://a/2.png"]},
        ),
        ("flux-1-kontext-max", ["https://a/1.png"], {"input_image": "https://a/1.png"}),
        ("flux-1-fill-pro", ["https://a/1.png"], {"image": "https://a/1.png"}),
        # video models: a single picture is the first frame, not a list field
        ("happywan/image-to-video", ["https://a/1.png"], {"start_image_url": "https://a/1.png"}),
        (
            "minimax-h3-lite/image-to-video",
            ["https://a/1.png"],
            {"first_frame_image": "https://a/1.png"},
        ),
        # reference-to-video takes an array under `reference_image`
        (
            "happyhorse-1.1/reference-to-video",
            ["https://a/1.png", "https://a/2.png"],
            {"reference_image": ["https://a/1.png", "https://a/2.png"]},
        ),
    ],
)
def test_image_fields_follow_the_real_catalog(model_id, urls, expected):
    catalog = snapshot_catalog()
    spec = catalog.lookup(model_id)
    assert spec, f"{model_id} missing from the bundled snapshot"

    inputs = generation.build_inputs(
        spec["category"], {"image_urls": "\n".join(urls)}, spec, "prompt"
    )
    for field, value in expected.items():
        assert inputs[field] == value
    for field in inputs:
        assert "video" not in field and "audio" not in field


def test_models_outside_the_dropdown_map_images_correctly():
    """The dropdown is a shortlist; any catalog model must still map correctly."""
    catalog = snapshot_catalog()
    mapped = 0
    for model_id in (
        "gpt-image-2/image-to-image",
        "nano-banana-3",
        "flux-3-video",
        "happyhorse-1.1/reference-to-video",
        "seedream-5.0-flash",
    ):
        spec = catalog.lookup(model_id)
        assert spec, model_id
        inputs = generation.build_inputs(
            spec["category"], {"image_urls": "https://a/1.png"}, spec, "prompt"
        )
        image_inputs = {
            key: value
            for key, value in inputs.items()
            if key not in ("prompt", "text") and isinstance(value, (str, list))
        }
        assert image_inputs, model_id
        mapped += 1
    assert mapped == 5


def test_several_images_on_a_single_image_model_are_rejected():
    catalog = snapshot_catalog()
    for model_id in ("veo-3.1-fast/image-to-video", "recraft/creative-upscale"):
        spec = catalog.lookup(model_id)
        assert spec, model_id
        with pytest.raises(ValueError) as info:
            generation.build_inputs(
                spec["category"], {"image_urls": "https://a/1.png\nhttps://a/2.png"}, spec, "p"
            )
        assert model_id in str(info.value)
        assert "single reference image" in str(info.value)


def test_reference_images_on_a_text_only_model_are_rejected():
    catalog = snapshot_catalog()
    spec = catalog.lookup("flux-2-klein-4b/text-to-image")
    with pytest.raises(ValueError, match="does not take reference images"):
        generation.build_inputs("image", {"image_urls": "https://a/1.png"}, spec, "p")


def test_first_and_last_frame_models_get_both_frames():
    catalog = snapshot_catalog()
    spec = catalog.lookup("minimax-h3-lite/image-to-video")
    two = generation.build_inputs(
        "video", {"image_urls": "https://a/first.png\nhttps://a/last.png"}, spec, "p"
    )
    assert two == {
        "prompt": "p",
        "first_frame_image": "https://a/first.png",
        "last_frame_image": "https://a/last.png",
    }
    one = generation.build_inputs("video", {"image_urls": "https://a/first.png"}, spec, "p")
    assert one == {"prompt": "p", "first_frame_image": "https://a/first.png"}


def test_oversized_result_returns_a_link_not_an_error(catalog, transport, monkeypatch):
    monkeypatch.setattr(generation, "MAX_DOWNLOAD_BYTES", 1024)
    monkeypatch.setattr("utils.client.MAX_DOWNLOAD_BYTES", 1024)
    transport(
        FakeResponse(200, {"code": 200, "data": {"taskId": "tk-50"}}),
        FakeResponse(
            200,
            task_body(
                "success",
                task_id="tk-50",
                output=[{"type": "video", "url": "https://temp.hiapi.sh/big.mp4"}],
            ),
        ),
        FakeResponse(200, content=b"x" * 4096, headers={"Content-Type": "video/mp4"}),
    )
    tool = FakeTool()
    list(
        generation.execute_generation(
            tool, "video", {"prompt": "a wave", "model_id": "any-video-id", "wait": True}
        )
    )
    kinds = [message[0] for message in tool.messages]
    # one text explains the inline limit, one is the usual summary
    assert kinds == ["text", "text", "json"]
    assert "1 KB" in tool.messages[0][1]
    payload = tool.messages[-1][1]
    assert payload["files"] == [
        {"url": "https://temp.hiapi.sh/big.mp4", "inline": False, "reason": "too_large"}
    ]


def test_wait_budget_leaves_room_for_submit_and_download(catalog, monkeypatch):
    """The whole call must fit in Dify's window, not just the polling loop."""
    seen = {}

    class StubClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def create_task(self, model, inputs, idempotency_key=None):
            time.sleep(0.05)  # pretend the submit took a moment
            return "tk-60"

        def wait(self, task_id, timeout):
            seen["wait"] = timeout
            return {"taskId": task_id, "status": "success", "output": []}

        @staticmethod
        def output_items(data):
            return []

    monkeypatch.setattr(generation, "HiAPIClient", StubClient)
    monkeypatch.setattr(generation, "DOWNLOAD_RESERVE_SECONDS", 30.0)
    monkeypatch.setattr(generation, "get_catalog", lambda: ModelsCatalog(fetcher=lambda url: {"models": []}))
    tool = FakeTool()
    list(
        generation.execute_generation(
            tool, "image", {"prompt": "x", "model_id": "m", "timeout_seconds": 100}
        )
    )
    # 100 s budget - 30 s download reserve - submit time
    assert 69.0 < seen["wait"] <= 70.0


def test_required_fields_with_defaults_are_filled():
    catalog = snapshot_catalog()

    seedance = catalog.lookup("seedance-2.0-mini")
    inputs = generation.build_inputs("video", {"prompt": "a wave"}, seedance, "a wave")
    assert inputs["duration"] == seedance_default(seedance, "duration")
    assert inputs["resolution"] == seedance_default(seedance, "resolution")

    # An explicit extra parameter still wins over the schema default.
    override = generation.build_inputs(
        "video",
        {"prompt": "a wave", "extra_params": '{"resolution": "480p"}'},
        seedance,
        "a wave",
    )
    assert override["resolution"] == "480p"

    tts = catalog.lookup("qwen-audio-3.0-tts-flash")
    audio = generation.build_inputs("audio", {"text": "hi"}, tts, "hi")
    assert audio["voice"] == seedance_default(tts, "voice")

    lite = catalog.lookup("Nano-Banana-2-Lite")
    image = generation.build_inputs("image", {"prompt": "a cat"}, lite, "a cat")
    assert image["aspect_ratio"] == seedance_default(lite, "aspect_ratio")


def seedance_default(spec, name):
    for item in spec["input"]:
        if item["name"] == name:
            return item["default"]
    raise AssertionError(name)


def test_output_filenames_always_carry_a_usable_extension():
    cases = [
        ("https://temp.hiapi.sh/x/abc-0", "image/png", "image", ".png"),
        ("https://temp.hiapi.sh/x/abc-0", "video/mp4", "video", ".mp4"),
        ("https://temp.hiapi.sh/x/abc-0", "audio/wav", "audio", ".wav"),
        ("https://temp.hiapi.sh/x/abc-0.wav", "application/octet-stream", "audio", ".wav"),
        ("https://temp.hiapi.sh/x/abc-0", "", "audio", ".mp3"),
        ("https://temp.hiapi.sh/x/abc-0", "", "file", ""),
    ]
    for url, mime, kind, expected in cases:
        name = generation.output_filename(url, mime, kind)
        assert name.endswith(expected), (url, mime, kind, name)
        assert name.startswith(f"hiapi-{kind}-")


def test_get_task_without_wait_explains_a_failed_task(catalog, transport):
    transport(
        FakeResponse(
            200,
            task_body(
                "fail",
                task_id="tk-70",
                error={"code": "BAD_INPUT", "message": "image too small"},
            ),
        )
    )
    tool = FakeTool()
    list(generation.run_task_lookup(tool, {"task_id": "tk-70"}))
    text = tool.messages[0][1]
    assert "tk-70" in text and "image too small" in text and "BAD_INPUT" in text
    assert tool.messages[-1][1]["status_detail"] == "failed"
