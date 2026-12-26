# 配置与部署说明

## 命令行参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--host` | `127.0.0.1` | 监听地址。`0.0.0.0` 表示允许局域网或外部访问 |
| `--port` | `8081` | 聊天前端与代理端口 |
| `--upstream` | `http://127.0.0.1:8080` | 上游引擎 HTTP 根地址；结尾的 `/` 或 `/v1` 会被规范化掉；不要把 Ollama、LM Studio、Strata 的原生探测地址写到 `/v1` |
| `--upstream-key` | 空 | 访问上游时附加 `Authorization: Bearer ...` 与 `x-api-key: ...` |
| `--key` | 空 | 前端访问码。不设置且没有密钥文件/环境变量时鉴权关闭 |
| `--key-file` | 同目录 `share.key`（若存在） | 文件整个内容去首尾空白后作为一个访问码 |
| `--help` | — | 查看帮助 |

环境变量：

- `BASALT_KEY`：访问码，等价于 `--key`。
- `CHAT_UPSTREAM_KEY` 或 `BASALT_UPSTREAM_KEY`：上游密钥，等价于 `--upstream-key`。
- 优先级：命令行参数 > 环境变量 > `share.key`。

运行示例：

```bash
python chatsrv.py --host 0.0.0.0 --port 8081 \
  --upstream http://127.0.0.1:8080 --key "replace-with-a-long-random-code"
```

启动成功后终端会显示监听地址、上游地址和 `auth=on|off`。`/health` 返回：

```json
{"ok": true, "upstream": "http://127.0.0.1:8080", "auth": true}
```

## 访问控制

设置访问码后：

- `/health` 保持开放，用于健康检查。
- `/api/model-info`、`/kb/*`、`/tunnel/*`、`/props`、`/v1/props`、`/v1/*` 和首页都需要鉴权。
- 浏览器第一次打开 `/?key=CODE`：校验通过后写入 `basalt_key` Cookie 并 302 到 `/`，地址栏不再保留访问码。
- API 客户端可带 `Authorization: Bearer CODE`、`x-api-key: CODE`，或 URL 查询参数 `?key=CODE`。
- 首页校验失败返回 401 提示页；接口返回 JSON 401。

注意：这是单访问码的前置保护，不是多用户账号系统。不要把带访问码的链接发给不信任的人；局域网监听前请设置访问码；公网分享时尤其注意。

## 上游适配细节

模型发现结果缓存约 2 秒，`/api/model-info?refresh=1` 可强制刷新；页面会定时轮询并在失败后自动恢复。

### Basalt

- 从 `/props`、`/health`、`/v1/models` 识别引擎版本、运行模型、上下文 `n_ctx`、视觉能力和工具/文档能力。
- 支持自动输出预算 `max_tokens: -1`、`stream_options.include_usage: true`、思考档位，以及 Basalt 的 `answer_now`、`logprobs`、`documents` 等扩展。
- 当本机安装了引擎文档并放在 `v*/basalt-v*/docs` 时，知识库自动读取。

### Strata

- 识别线索：`/health.service == "strata"`、`/props.build_info` 以 `Strata <版本>` 开头，或模型 `owned_by` 含 `strata`。
- `/v1/models` 中 `architecture.output_modalities` 只含图片生成等非文本输出的条目会被过滤，不进入聊天模型列表。
- 上下文读取模型条目或 `/props.default_generation_settings.n_ctx`；视觉读取 `modalities.vision` 或架构 `input_modalities`。
- Strata 空闲卸载（`models_autoload:true` 且状态 `unloaded` / `/health.loaded:false`）仍视为就绪，用户发送请求时由引擎自动加载；不把 `unloaded` 当作模型已加载。
- 同 Basalt 一样发送自动输出预算和流式用量字段。
- `/v1/models` 没有公布 `reasoning_effort` 档位时，不显示思考档位，也不发送该字段。
- 仅 Basalt 提供的 `answer_now`、`logprobs`、`documents` 能力不会自动给 Strata 开启。

### Ollama

- `/api/tags` 列出模型，`/api/ps` 识别已运行模型，`/api/show` 补齐上下文、视觉、思考能力。
- 上下文键按模型架构读取（例如 `llama.context_length`、`qwen3.context_length`）。
- 不同 Ollama 版本返回字段可能不同；未公布的值显示为服务端管理。

### LM Studio

- 使用 `/api/v0/models`，读取 `type`（`llm` / `vlm`）、`max_context_length`、`loaded_context_length`、`state`、`quantization` 等。
- 只把聊天/视觉模型呈现在模型选择中；加载中的模型状态会反映在页面。

### 其它 OpenAI 兼容服务

- 主要探测 `/v1/models`，尽量读取 `context_length`、`meta.n_ctx`、`architecture.input_modalities`、`reasoning.supported_efforts` 等可选字段。
- 没有公布的能力不会被假设：不发送 `reasoning_effort`，不发送仅 Basalt/Strata 支持的 `max_tokens: -1` 扩展。
- 页面发出的聊天请求始终是标准 OpenAI Chat Completions 结构；代理转发 `/v1/*` 的 GET/POST，请求体保持不变（流式响应逐块透传）；网关自己的访问码不会转发给上游。

## 输出预算与思考档位

界面移除了手填的「最大输出 tokens」和「历史裁剪余量」。当前逻辑：

- 上游能力 `auto_max_tokens` 为真（目前为 Basalt、Strata）时发送 `"max_tokens": -1`，让引擎按当前上下文剩余空间决定。
- `stream_usage` 为真时发送 `"stream_options": {"include_usage": true}`，尽量获取输入/输出 token 统计。
- 思考档位来自 `/v1/models` 的 `reasoning.supported_efforts`（若提供）。只发送上游公布且在允许值中的档位；没有公布就隐藏胶囊。
- 如果上游仍返回 `finish_reason:"length"` 或中断/报错，回答下方显示「重试」，不会尝试把旧的手填上限调大。

注意：自动预算只给模型可用空间，不保证回答长度；不同引擎如何分配「思考 + 正文」由引擎自身策略决定。

## 本地知识库

实现位于 `chatsrv.py`，仅依赖标准库：

- 按标题层级切分 Markdown，再切成带重叠的片段。
- 分词：英文字母数字与技术词 + 中文相邻二元组（bigram），过滤常见停用词。
- 打分：BM25（`k1=1.4`、`b=0.72`），取前 `k` 条（默认 4，最大 8）。
- 索引只建立一次，进程重启后重建。

索引来源：

1. 若存在 `v*/basalt-v*.*/docs`，取版本号最高的那个目录下所有 `**/*.md`；
2. 否则取本项目 `docs/**/*.md`；
3. 若网关同目录有 `README-使用说明.md`，追加该文件。

界面开启知识库后：

- 仅支持文字输入，图片附件按钮禁用。
- 先把问题发到 `/kb/search?q=...&k=4`；有命中才把这些片段作为系统提示交给模型并要求用 `[编号]` 标注来源。
- 没有命中时不调用模型，直接提示本地手册没有相关内容。
- 回答下方显示「参考来源 · N 段」可展开卡片。
- 知识库开关按会话保存。

它不是语义向量检索，不会理解与文档用词完全无关的问题；可以换一种更贴近文档术语的说法，或关闭知识库直接询问模型。

## 外网分享

外网分享由 `chatsrv.py` 内置的线程安全管理器实现，底层调用本机 `ssh` 客户端：

```text
ssh -T -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes -o ConnectTimeout=15 \
  -R 80:127.0.0.1:8081 nokey@localhost.run
```

行为：

- 界面左下角「外网分享」或 `#tunnel` 深链打开面板；走带鉴权的 `GET /tunnel/status`、`POST /tunnel/start`、`POST /tunnel/stop`。
- 启动最多等待 35 秒读取 `https://<随机子域>.app.lhr.life` 地址；成功状态为 `online`，失败返回 `error` 和可读原因。
- 生成的完整地址会带上当前访问码；若未设置访问码则不带。
- 地址写入同目录 `public-url.txt`，日志写入 `tunnel-web.log`；二者不入库。
- 管理器只在当前进程内有效；服务退出时调用停止并清理；启动时清理遗留的 localhost.run `ssh.exe`。
- 该功能固定转发本机 `127.0.0.1:8081`；如果改了 `--port`，需要同步修改源码或使用其它隧道方案。
- 需要系统已安装 OpenSSH 客户端。Windows 上 `ssh.exe` 通常位于 `System32\OpenSSH`。

注意事项：

- localhost.run 是第三方免费隧道服务，地址每次变化、有速率限制，可能出现 429/断线；失败后可在面板重试。
- 流量经第三方中继，HTTPS 在中继处可见明文，不要通过公共隧道传输敏感资料。
- 出于方便，SSH 使用 `StrictHostKeyChecking=no` 与 `UserKnownHostsFile=NUL`。这正是为了适配临时地址的行为；在更高安全要求的环境可改造为固定主机校验或换成自建隧道。
- 外网仍受访问码保护，但 `/health` 始终开放。请不要把访问码硬编码到公开仓库或截图中。

## 数据存储

- 会话、设置、草稿仅保存在当前浏览器 `localStorage`：主键 `basalt.chat.v2`，草稿键 `basalt.chat.v2.draft.<session-id>`。
- 图片以 data URL 保存；浏览器配额不足时刷新后图片显示占位，文字保留。
- 服务端不保存会话；日志只包含运行日志和错误，不含聊天正文。
- `tests/smoke_test.py` 只启动回环地址上的临时端口，不访问外网。

## 故障排查

| 现象 | 处理 |
|---|---|
| 页面显示上游不可达/加载中 | 确认引擎已启动、端口和 `--upstream` 一致；本机可先访问上游 `/v1/models` 或对应原生接口 |
| 打开页面 401 | 使用访问码链接 `/?key=CODE`，或给 API 请求加对应 Header |
| 模型上下文显示「由服务端管理」 | 上游没有在模型列表/原生探测接口公布上下文；在引擎侧设置，前端无法猜测 |
| 外网分享失败 | 确认 8081 已监听、本机可执行 `ssh.exe`、网络能到 localhost.run；重新打开面板尝试 |
| 知识库无命中 | 确认 `docs/` 下的 `*.md` 存在，或本机 Basalt 引擎文档目录存在；它只检索这些 Markdown |
| 页面样式正常但公式不渲染 | 公式库从 jsDelivr CDN 按需加载；离线时会以原文显示，不影响其它功能 |
| Basalt 与 Strata 同时运行冲突 | 两者默认都可能用 8080；把其中一个换端口，再让网关指向新端口 |
| 端口被占用 | 换 `--port`；外网分享固定代理 8081，因此用它时需让聊天服务监听 8081 |

## 发布到 GitHub 前

已经为本项目准备了 `.gitignore`，会忽略访问密钥、运行日志、本机数据、模型和引擎目录。你仍应在首次推送前检查：

```bash
git status --short
git grep -n -E "your-real-key|/absolute/path/to/private" || true
```

不要提交 `share.key`、`public-url.txt`、`tunnel-web.log`、真实聊天截图、本机 `basalt_config.json` 或任何模型文件。本项目采用根目录 `LICENSE` 中的 MIT License。
