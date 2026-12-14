# HiAPI for Dify

Give your Dify workflows and agents **image, video and audio generation** through one plugin.
HiAPI is an API gateway for 290+ media models (FLUX, GPT Image, Nano Banana, Seedream,
Seedance, Kling, Veo, Wan, MiniMax, Qwen TTS, ElevenLabs, …) with a single asynchronous
task API — this plugin is the thin Dify client for it.

- One HiAPI API key for every model.
- Tools return the generated **file** (Dify file variable) plus the URL and the HiAPI task id.
- Async by design: `wait` lets a tool return immediately and `get_task` collects the result later.
- Model list and per-model parameters come from the public HiAPI catalog
  (`https://hiapi.ai/docs/models.json`), so new models work without updating the plugin.

![A HiAPI image generated inside a Dify workflow](https://raw.githubusercontent.com/HiAPIAI/hiapi-dify-plugin/main/docs/screenshots/tool-run.jpg)

## Tools

| Tool | What it does | Returns |
| --- | --- | --- |
| **Generate Image** | Text-to-image and image-to-image / editing | image file, image URL, task id |
| **Generate Video** | Text-to-video and image-to-video / reference-to-video | video file, video URL, task id |
| **Generate Audio** | Text-to-speech, sound effects, music | audio file, audio URL, task id |
| **Get Task Result** | Look up a task id: status, and the result once it is ready | status, file(s), URL(s) |

Each tool has a **Model** dropdown with the most used models of that category and a
**Custom model id** field for any other model on [hiapi.ai/models](https://hiapi.ai/models).
Both English and Chinese labels/descriptions are included, and parameters carry LLM
descriptions so an Agent can call the tools on its own.

## Install

### From the plugin package (self-hosted Dify)

1. Download `hiapi-<version>.difypkg` from the [releases page](https://github.com/HiAPIAI/hiapi-dify-plugin/releases).
2. In Dify open **Plugins → Install plugin → Via local package** and pick the file.
3. Open the **HiAPI** provider, paste your API key, click **Save**.
   - Create a key at <https://hiapi.ai/en/dashboard/api-keys>; the balance is visible on the same page.
   - Saving calls `GET /v1/account/balance`, so a wrong key is rejected immediately.

### Remote debugging (plugin development)

```bash
cp .env.example .env          # fill REMOTE_INSTALL_URL / REMOTE_INSTALL_KEY from Dify
pip install -r requirements.txt
python -m main
```

## Configure

| Field | Required | Default | Notes |
| --- | --- | --- | --- |
| HiAPI API Key | yes | – | Stored by Dify as provider credentials, sent only to `api.hiapi.sh` over HTTPS |
| API base URL | no | `https://api.hiapi.sh` | Only change it if HiAPI support asks you to |

![The HiAPI tools installed in Dify](https://raw.githubusercontent.com/HiAPIAI/hiapi-dify-plugin/main/docs/screenshots/plugin-installed.jpg)

![Configuring a HiAPI tool node in a workflow](https://raw.githubusercontent.com/HiAPIAI/hiapi-dify-plugin/main/docs/screenshots/tool-config.jpg)

## Quick start

Add a **Tool** node to a workflow (or a tool to an Agent) and pick a HiAPI tool.

**Image, cheapest model**

| Parameter | Value |
| --- | --- |
| Prompt | `a red apple on a white table, product photo` |
| Model | `FLUX.2 Klein 4B · text-to-image` |
| Wait for the result | on |

**Image editing / image-to-image** — pick an image-to-image model and pass the source image:

| Parameter | Value |
| --- | --- |
| Prompt | `make the background a soft gradient studio backdrop` |
| Model | `FLUX.2 Klein 4B · image-to-image` |
| Image URLs | `https://…/input.jpg` |

**Video** — `Seedance 2.0 Mini` with `Extra parameters` = `{"resolution": "480p", "duration": 5}`.

**Speech** — `Generate Audio`, text `HiAPI makes every media model one API call.`,
model `Qwen Audio 3.1 TTS Flash`.

**Async** — set `Wait for the result` off: the tool returns a task id immediately.
Store it, then call **Get Task Result** with that id (turn its own `Wait` on to block until
the file is ready). Waiting too long is never an error: the task id is returned with
`status_detail: timeout` so a later `get_task` call still collects the result.

## Parameters

Every generation tool takes the same parameters:

| Parameter | Description |
| --- | --- |
| `prompt` / `text` | What to generate (`text` for audio: the sentence to read out, or the prompt for sound-effect/music models) |
| `model` | Dropdown of common models for that category |
| `model_id` | Exact HiAPI model id, overrides `model` — use it for any model not in the dropdown |
| `image_urls` | Reference image URL(s), comma or newline separated (image-to-image, image-to-video) |
| `extra_params` | JSON object merged into the model input, e.g. `{"resolution":"1K","aspect_ratio":"16:9"}` |
| `wait` | Wait for the file (default on) or return the task id (off) |
| `timeout_seconds` | Waiting budget. Default and maximum 540 s, because Dify cancels a plugin call after `PLUGIN_DAEMON_TIMEOUT` (600 s) |

The tool maps `image_urls` to the field the selected model expects (`image_urls`,
`image_input`, `image`, `images`, `first_frame_image`, `start_image_url`,
`reference_image`, …) using the HiAPI model catalog, so the same parameter works
across providers. Models that publish a default for a required field (for example
Seedance's `duration` and `resolution`) get that default filled in automatically,
and `extra_params` still overrides it. Anything model specific goes in
`extra_params` — the accepted fields are listed on each model page on
[hiapi.ai/models](https://hiapi.ai/models) (`/docs/models.json` has the same schema).

## Billing

HiAPI bills every task at the price shown on [hiapi.ai/pricing](https://hiapi.ai/pricing)
(per image, per second of video, per 1,000 characters of speech, …). The plugin adds no
markup and no fee. Two safeguards:

- Each click sends a fresh `Idempotency-Key`; network retries reuse it, so a flaky
  connection cannot bill the same generation twice.
- A task that runs longer than the waiting budget is **not** cancelled — it finishes and
  is billed normally, and its id is returned so you can collect the result.

Check the remaining balance any time with `GET /v1/account/balance`, or on the dashboard.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| “HiAPI API key must be …” / 401 on save | Key is wrong or revoked — create a new one in the dashboard |
| `Model 'x' is a video model, but this tool generates image` | The dropdown and the tool belong to different categories — use the matching tool |
| `Model 'x' is 'offline'` | That model is temporarily unavailable; check hiapi.ai/models |
| `Task … failed: …` | The upstream provider rejected the input (bad size, missing image, content policy). The message is the API's own text |
| `… is still 'handling' after Ns` | Not an error: keep the task id and call **Get Task Result** later |
| Install fails with “plugin … has a bad signature” | A self-hosted Dify verifies signatures by default. Set `FORCE_VERIFYING_SIGNATURE=false` for `plugin_daemon` (or install from the Marketplace, where packages are signed) |
| Dify reports the tool failed after ~10 minutes | Our tool answers at 540 s, but a slow Dify may still cut the call at `PLUGIN_DAEMON_TIMEOUT=600`. Set `wait` off and collect with **Get Task Result**, or raise both `PLUGIN_DAEMON_TIMEOUT` (Dify) and `HIAPI_MAX_WAIT_SECONDS` (plugin env) |

## Environment variables (optional)

Read at runtime, only needed for unusual deployments:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HIAPI_MAX_WAIT_SECONDS` | 540 | Upper bound for one tool call; raise it together with Dify's `PLUGIN_DAEMON_TIMEOUT` |
| `HIAPI_IMAGE_TIMEOUT_SECONDS` / `HIAPI_VIDEO_TIMEOUT_SECONDS` / `HIAPI_AUDIO_TIMEOUT_SECONDS` / `HIAPI_TASK_TIMEOUT_SECONDS` | 540 / 540 / 300 / 540 | Default waiting budget per tool (still clamped by `HIAPI_MAX_WAIT_SECONDS`) |
| `HIAPI_POLL_INTERVAL_SECONDS` | 5 | Task polling interval |
| `HIAPI_MODELS_URL` | `https://hiapi.ai/docs/models.json` | Model catalog source (bundled snapshot is the fallback) |
| `HIAPI_BASE_URL` | `https://api.hiapi.sh` | Default API base URL when the credential leaves it empty |

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest                 # 22 tests, mocked HTTP, no billing
../dify-plugin plugin package .  # build the .difypkg (dify-plugin CLI from the plugin daemon releases)
```

Layout: `provider/` (credentials + validation), `tools/` (YAML schemas + thin classes),
`utils/client.py` (HiAPI client, retries, idempotency, polling, downloads),
`utils/generation.py` (shared submit → poll → return files flow),
`utils/models_catalog.py` (catalog fetch + bundled snapshot fallback),
`resources/models_snapshot.json` (offline snapshot).

## Privacy, license, support

- Privacy: [PRIVACY.md](PRIVACY.md) — the plugin only talks to `api.hiapi.sh` and to HiAPI storage.
- License: [MIT](LICENSE).
- Support: <https://hiapi.ai> · support@hiapi.ai · [API docs](https://hiapi.ai/en/docs)

---

## 中文说明

一个插件把 HiAPI 的 290+ 图片/视频/音频模型接进 Dify 工作流与 Agent，全部走 HiAPI 的
异步任务接口：提交任务 → 轮询 → 返回文件，插件本身不碰计费逻辑。

**安装**：插件市场搜 HiAPI，或「插件 → 安装插件 → 本地安装」选 `.difypkg`；然后在
HiAPI 供应商里填 API Key（在 <https://hiapi.ai/en/dashboard/api-keys> 创建，保存时会调
`/v1/account/balance` 校验）。

**四个工具**：生成图片、生成视频、生成音频、查询任务结果。模型下拉是各分类常用模型，
其他模型填「自定义模型 ID」（id 见 <https://hiapi.ai/models>）。尺寸、时长、分辨率等
模型专属参数填在「额外参数（JSON）」，例如 `{"resolution":"480p","duration":5}`。

**异步**：「等待结果」关掉就立即返回任务号，之后用「查询任务结果」取文件；等待超时不报错，
返回任务号，稍后再查即可。每次点击生成都会带一个幂等的 `Idempotency-Key`，网络重试不会重复扣费。

**计费**：按 HiAPI 官网价格（<https://hiapi.ai/pricing>）按次/按秒/按字符扣费，插件不额外收费。

**支持**：<https://hiapi.ai> · support@hiapi.ai
