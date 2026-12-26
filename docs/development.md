# 开发与接口说明

## 目录结构

```text
local-share/
├─ chatsrv.py                 # Python 标准库 HTTP 网关、鉴权、模型发现、知识库、隧道管理
├─ chat-ui/
│  └─ chat.html               # 单文件前端：内嵌 CSS、JS、Geist 字体与 SVG 图标
├─ docs/
│  ├─ configuration.md        # 配置与部署
│  ├─ development.md          # 本文档
│  └─ images/                 # README 界面预览
├─ examples/
│  └─ basalt_config.example.json
├─ tests/
│  └─ smoke_test.py           # 回环地址、合成上游的零依赖冒烟测试
├─ .gitignore
├─ requirements.txt           # 仅说明零第三方依赖
└─ README.md
```

没有构建步骤、没有 npm 依赖、没有 Python 第三方包。修改 `chat-ui/chat.html` 后刷新浏览器即可（响应 `Cache-Control: no-store`）。修改 `chatsrv.py` 后需要重启 Python 进程。

## chatsrv.py 结构

| 区块 | 作用 |
|---|---|
| 顶部常量 | `ROOT` 取脚本所在目录；`UI_FILE=chat-ui/chat.html`；默认读取 `share.key`；隧道日志与 `public-url.txt` 也位于同目录 |
| 知识库 | `_kb_docs_root` / `_kb_tokens` / `_kb_sections` / `_kb_split` / `_kb_build` / `_kb_search`；进程内缓存，BM25 排序 |
| 隧道管理器 | 全局 `TUNNEL` 状态与 `_tunnel_start` / `_tunnel_stop` / `_tunnel_status` / `_tunnel_reader` / `_tunnel_cleanup_on_boot`；子进程 `ssh` 输出由后台线程读取 |
| 模型发现 | `DISCOVERY` 缓存、`_probe_json`、探测 Basalt/Ollama/LM Studio/Strata/OpenAI 兼容、归一化为 `/api/model-info` |
| 请求处理器 | `Handler` 继承 `ThreadingHTTPServer` 的请求处理，提供静态页、鉴权 JSON、知识库、隧道管理和 `/v1/*` 流式代理 |
| 入口 | `main()` 解析参数、设置 `CONFIG`、启动线程服务器、退出时停止隧道 |

### 鉴权辅助

- `_key_ok` 用 `hmac.compare_digest` 比较访问码。
- `_request_key` 读取 Bearer、`x-api-key` 或查询参数。
- `_cookie_key` 读取浏览器 Cookie `basalt_key`。
- 首页通过 `/?key=...` 换取 Cookie，再 302 到 `/`；前端不把访问码拼进后续 API 请求，而是依赖同源 Cookie。

### 模型发现

所有上游先被归一化成同一个 JSON 描述，再由前端按能力渲染。主要字段：

```json
{
  "ok": true,
  "status": "ready",
  "error": "",
  "generated_at": 0,
  "upstream": "http://127.0.0.1:8080",
  "engine": {"name": "Strata", "version": "0.x", "build": "Strata 0.x", "capabilities": {}},
  "active_model": "model-id",
  "models": [
    {
      "id": "model-id", "context_length": 262144, "vision": true, "video": false,
      "thinking": false, "reasoning": {"supported_efforts": ["low"], "default_effort": "low"},
      "loaded": true, "state": "loaded", "notes": [], "owned_by": "strata"
    }
  ],
  "capabilities": {
    "answer_now": false,
    "logprobs": false,
    "documents": false,
    "auto_max_tokens": true,
    "stream_usage": true,
    "reasoning_efforts": false,
    "vision": true,
    "video": false
  }
}
```

`capabilities` 中：

- `auto_max_tokens`、`stream_usage`：Basalt / Strata 为真。
- `answer_now`：仅 Basalt 的 Basalt 扩展；否则为假。
- `reasoning_efforts`：取决于模型/上游是否公布档位；模型条目中可带 `reasoning` 列表/默认档位。
- `vision`：来自模型架构、`modalities.vision` 或引擎返回。

新增一个引擎时，在模型发现函数中先识别 `engine` 身份，再按需设置上述能力位；不要凭 URL 或模型名臆测未公布的能力。对字段差异做防御式读取（缺失、`null`、类型不符都要能退化）。

### 流式代理

`/v1/` 的 GET/POST 由 `_proxy` 用 `urllib.request` 转发到 `CONFIG["upstream"] + self.path`：

- 流式响应逐块读取并转发，不整体缓冲；请求体完整转发，不在网关侧截断。
- 透传上游 `Content-Type` 和 `X-Request-Id`；对上游不可达返回 502 JSON。
- 上游密钥只加在发往上游的请求中，不会回写给客户端。
- 该网关不是聊天协议转换器：它指望上游已有 OpenAI Chat Completions 兼容路由；原生探测接口只用于发现模型。

## HTTP 路由

设置访问码时，除 `/health` 外全部需要鉴权。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | `{"ok":true,"upstream":"...","auth":true|false}` |
| GET | `/`、`/index.html`、`/chat` | 首页；`?key=` 会设置 Cookie 并 302 到 `/`；无有效凭证返回 401 提示页 |
| GET | `/api/model-info` | 归一化模型发现；`?refresh=1` 强制忽略缓存 |
| GET | `/kb/status` | `{"ok":true,"docs":N,"chunks":N,"chars":N,"root":"..."}` |
| GET | `/kb/search?q=...&k=4` | 返回 `{query,hits,docs,chunks}`；`k` 取 1–8 |
| GET | `/tunnel/status` | 隧道状态 `state: stopped/starting/online/stopping/error`、`url`、`error`、`auth` 等 |
| POST | `/tunnel/start` | 启动反向隧道，最多等待约 35 秒，返回最新状态 |
| POST | `/tunnel/stop` | 停止隧道并清理地址文件 |
| GET/POST | `/v1/*`（及 GET `/props`、`/v1/props`） | 鉴权后转发到上游 |
| OPTIONS | `*` | 返回宽松 CORS 预检（仅本机默认无鉴权或已配置访问码时使用；跨域使用时自行收紧） |

路由错误统一返回 JSON `{"error": {"message": "..."}}` 或 `{"error": "..."}`；具体以代码为准。

## 前端结构（chat-ui/chat.html）

单文件大约 21 万字节，包含：

1. `<style>`：Basalt 暗色余烬主题变量、布局、组件、响应式断点与无障碍偏好。
2. HTML 骨架：侧栏（新对话、搜索、历史列表、模型卡、外网分享入口）、顶栏（模型胶囊、连接状态、菜单、设置）、空态建议卡、聊天流、输入区（附件、思考胶囊、上下文条、知识库、发送/停止）。
3. 弹层：设置抽屉、外网分享面板、菜单、Toast。
4. `<script>`：无框架原生 JS 与少量内联 SVG。

关键实现点（函数名用于搜索定位）：

- **模型同步**：`refreshEngine()`、`pendingProps`、`applyModel()`/能力渲染相关函数；轮询 `/api/model-info`，动态更新 `#mdl` 模型胶囊、`.foot .ver` 引擎版本、`#sBuild`、空态上下文 `#heroCtx`、视觉按钮与采样/思考控件。
- **请求构造**：根据 `caps.auto_max_tokens`、`caps.stream_usage`、公布的 `supported_efforts` 决定是否发送 `max_tokens:-1`、`stream_options.include_usage`、`reasoning_effort`；不向未知上游发送扩展字段。
- **增量消息**：`renderFeed()` 只在切会话/刷新时全量重建；发送与流式更新操作用已保存的 DOM 节点（bubble 主体/思考区/状态/操作行），旧消息节点不重建。
- **停止与重试**：`send()` 持有 `AbortController`；停止进入中断态；`retryLast()` 弹出最后的助手消息并带着原问题/图片重发；带 `notice` 的最后一条助手消息始终有 `.retry-row`。截断仅显示普通「重试」。
- **知识库**：会话级 `s.kb`；`kbIsOn()` / `updateKbUI()`；发送前 `fetch('/kb/search?...')`，命中注入 system 提示，最终渲染 `kbSourcesView()` 来源卡片；兼容旧输入 `/kb ` 前缀自动开启并去掉前缀。
- **草稿**：`draftKey(id)`、`storeDraft(id)`、`readSavedDraft(id)`、`clearSavedDraft(id)`、`restoreDraft()`；按会话 ID 写 `localStorage`，配额不足退化为只保存文字；`pagehide`/输入防抖保存；发送成功清草稿。
- **外网分享**：`tunnelInfo`、`tunnelRender()`、`tunnelRefresh()`、`tunnelSchedule()`、`openTunnel()`、`closeTunnel()`、`bindTunnel()`；打开面板时提高轮询频率，`visibilitychange` 时刷新；模态层用 `inert` 与遮罩隔离。
- **手机布局**：CSS 媒体查询（约 860 px 以下底部 sheet、420/350 px 紧凑断点）；`hover:none` 时删除按钮保持可见。

前端只依赖同源相对路径（`/api/model-info`、`/kb/...`、`/tunnel/...`、`/v1/...`），没有硬编码主机、访问码或模型名。

### 浏览器存储

- `basalt.chat.v2`：会话数组+设置（模型、思考档位等）；加载时忽略/清理旧版已废弃的手填输出上限与裁剪余量。
- `basalt.chat.v2.draft.<session-id>`：每会话草稿 `{text, images}`。
- 历史与设置不上传；清除站点数据即可重置。

### 视觉资源

- Geist / Geist Mono 拉丁可变字体以 base64 内嵌，不请求外部字体服务。
- 公式渲染使用 jsDelivr 的 KaTeX 0.16.11（按需 CDN）；离线时公式退化为原文显示。
- 自用 Basalt 风格，配色变量集中在 `<style>` 顶部；改主题只需改 CSS 变量。

## 测试

仓库只附带 `tests/smoke_test.py`：

```bash
python tests/smoke_test.py
```

它在本机回环随机端口启动一个合成 Strata 上游和网关进程，检查：

- 首页需要访问码、`/health` 开放；
- 正确识别 Strata、版本、上下文、视觉能力和自动预算能力；
- 不暴露仅图片生成模型；
- `/v1/*` 的 JSON 体与选定请求头（Content-Type / Accept 等）透传，客户端访问码不会转发给上游；
- 知识库能索引本仓库的 `docs/*.md` 并通过鉴权查询；
- 浏览器首页/静态资源可读取。

更完整的 UI 自动化（真实 Basalt、模拟 Ollama/LM Studio/OpenAI、Strata、外网隧道面板、手机布局等）是作者本机验收脚本，依赖本地 Chrome、实际引擎端口和私有环境，不包含在本仓库；跨环境复现请以本仓库的零依赖冒烟测试为基线自行扩展。

## 发布清单

维护者提交前建议：

1. `python tests/smoke_test.py` 通过。
2. `python -m py_compile chatsrv.py`（产物在 `__pycache__`，已被忽略）。
3. 搜索工作区，确认没有 `share.key`、真实访问码、真实公网地址、本机局域网 IP、绝对磁盘路径、个人模型名/配置或聊天截图：
   ```bash
   git status --short
   git grep -n -i -E "share\\.key|app\\.lhr\\.life|[A-Z]:\\\\" || true
   ```
4. `docs/images` 中只放脱敏的界面截图。
5. 保持根目录 `LICENSE`（MIT）与版权信息完整；提交贡献即表示同意按该许可证发布。
6. 不要把 `models/`、引擎归档、`.venv/`、`profiles/`、`backups/`、`shots/` 或任何访问日志推送到 GitHub；`.gitignore` 已做基础排除。
