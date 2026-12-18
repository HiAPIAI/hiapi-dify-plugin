# HiAPI 中文说明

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
