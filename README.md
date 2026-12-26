# Local Share

**单文件前端 + 零第三方依赖网关：把本地大模型变成随时可用的网页聊天界面。**

把本地推理引擎的 OpenAI 兼容接口接到一个统一、好用的聊天界面：自动识别当前引擎和模型，跟随模型切换，支持流式思考、识图、本地知识库、会话草稿、停止/重试、手机布局与网页内管理外网分享。

支持自动发现：

- **Basalt**
- **Strata**
- **Ollama**
- **LM Studio**
- 任意 **OpenAI 兼容**本地服务

> 本仓库只包含 Web 前端与代理网关，**不包含**推理引擎二进制、模型权重或任何访问密钥。引擎与模型请按各自项目的说明单独安装。

![桌面端界面](docs/images/home-desktop.png)

<p align="center"><img src="docs/images/home-mobile.png" alt="手机端界面" width="300"></p>

## 功能

### 自动识别，不写死模型

- 后端探测上游能力，浏览器定时读取 `/api/model-info`。
- 顶栏模型胶囊、模型卡、空态提示、上下文长度、识图按钮、思考档位、采样字段和版本号全部动态更新。
- 上游切换已加载模型后自动跟随；页面内也可手动选择当前网关列出的模型。
- 上游加载中或暂时不可达时自动重试探测，草稿不丢。

| 上游 | 默认地址 | 识别线索 | 特性适配 |
|---|---|---|---|
| Basalt | `http://127.0.0.1:8080` | `/props`、`/health`、`/v1/models` | 自动输出预算、流式用量、思考档位、视觉、Basalt 扩展能力 |
| Strata | 常为 `http://127.0.0.1:8080` | `/health` 的 `service:"strata"`、`/props`、`/v1/models` 的 `owned_by:"strata"` | 自动输出预算、流式用量、视觉、空闲卸载仍可继续请求；过滤仅供图片生成的模型；不启用 Basalt 专属能力 |
| Ollama | `http://127.0.0.1:11434` | `/api/tags`、`/api/ps`、`/api/show` | 运行模型上下文、视觉与思考能力 |
| LM Studio | `http://127.0.0.1:1234` | `/api/v0/models` | 加载状态、上下文、模型类型 |
| OpenAI 兼容 | 你的服务地址 | `/v1/models` | 仅使用服务端实际公布的能力字段 |

### 聊天体验

- 流式回复、Markdown、表格、代码块复制。
- 思考过程单独折叠显示；可停止生成，也可在支持的模型上跳过思考。
- 思考强度只显示上游公布的英文档位（例如 Basalt 的 `xhigh` / `high` / `low` / `none`）；未公布的模型隐藏选择器，请求不带 `reasoning_effort`。
- 消息**增量更新**，流式输出时不重绘整段历史。
- 停止、断流、截断或失败后提供**直接重试**入口；截断后点「重试」即可按自动预算继续重发。
- 多会话历史、标题搜索、删除、Markdown 导出。
- **分会话草稿**：切换会话或刷新后恢复该会话未发送的文字和图片。
- 最后一条用户消息可编辑回填。

### 图像输入

- 选图、粘贴截图或拖入输入区；OpenAI 标准 `image_url` data URL。
- 自动等比缩放，长边最多 1600 px；大图转 JPEG 并保持白底。
- 单条最多 4 张，单张小于 30 MB。
- 纯文本模型或未启用视觉的模型自动禁用图片附件。

### 自动输出预算

- 不再手填输出上限。
- 对 **Basalt / Strata**，每次请求发送 `max_tokens: -1`，由引擎使用当前上下文剩余的全部空间（思考与正文共用）。
- 其它未声明支持该扩展的上游不发送 `max_tokens`，使用服务端自己的默认策略。
- 历史裁剪默认开启，内部仅保留少量安全估算余量。

### 本地知识库

- 纯标准库 BM25 检索，不调用外部服务、不需要嵌入模型。
- 知识库开启时，浏览器只把检索到的片段交给当前模型回答，并显示参考来源。
- 自动索引以下 Markdown：
  - `v*/basalt-v*/docs/**/*.md`（安装了 Basalt 引擎文档时，取最新版本）
  - 否则使用本项目 `docs/**/*.md`
  - 同目录存在 `README-使用说明.md` 时也会加入
- 知识库模式仅支持文字；找不到相关资料时不会调用模型，直接提示换个说法或关闭知识库。

### 访问控制与手机布局

- 可设置访问码保护界面、模型信息、知识库、隧道管理与 `/v1/*` 代理；`/health` 保持开放用于健康检查。
- 支持 `Authorization: Bearer`、`x-api-key` 或 `?key=`；浏览器用 `/?key=CODE` 换取 Cookie，并把访问码从地址栏移除。
- 手机端：侧栏抽屉、底部弹层、全屏聊天区、输入框 16 px 防自动放大、触控友好的删除和重试按钮。
- 历史、设置和草稿只保存在当前浏览器的 `localStorage`，不上传服务器。

### 网页内外网分享（可选）

- 侧栏左下角「外网分享」打开面板，一键启动 / 关闭。
- 网关用本机 OpenSSH 建立到 `localhost.run` 的临时反向隧道，把 **8081** 临时映射到公网。
- 页面自动轮询状态、复制链接、显示失败原因。
- 停止网关时自动清理隧道；启动时清理遗留隧道和陈旧路径文件。
- 适用条件与注意事项见 [docs/configuration.md](docs/configuration.md#外网分享)。

#### 外网分享界面

桌面端外网分享面板：状态点亮为「外网已开启」，显示临时公网地址，并提供复制链接与关闭分享入口。

![桌面端外网分享面板](docs/images/share-desktop.png)

<p align="center"><img src="docs/images/share-mobile.png" alt="手机端外网分享面板" width="300"></p>

<p align="center"><sub>手机端底部弹层 · 临时公网地址与访问码已脱敏，仅作界面展示</sub></p>

## 快速开始

要求：Python **3.10+**（在 3.12 实测），现代浏览器。`chatsrv.py` 只使用 Python 标准库，无需安装依赖。

```bash
git clone https://github.com/Cloudy0309/local-share.git
cd local-share

# 假设本地引擎已经在 http://127.0.0.1:8080 提供 API
python chatsrv.py --host 127.0.0.1 --port 8081 --upstream http://127.0.0.1:8080
```

打开 <http://127.0.0.1:8081/>。

### 局域网或公网使用：设置访问码

```bash
python chatsrv.py --host 0.0.0.0 --port 8081 \
  --upstream http://127.0.0.1:8080 \
  --key "请替换成足够长的随机访问码"
```

然后打开 `http://<本机局域网IP>:8081/?key=你的访问码`。

也可以用环境变量或密钥文件：

```bash
# 环境变量
export BASALT_KEY="your-long-access-code"           # PowerShell: $env:BASALT_KEY="..."
python chatsrv.py --host 0.0.0.0 --port 8081

# 或密钥文件（整个文件去除首尾空白后作为一个访问码）
python chatsrv.py --host 0.0.0.0 --port 8081 --key-file ./share.key
```

> 未设置访问码时鉴权关闭，仅适合完全可信的本机环境。`share.key`、`public-url.txt` 和日志均已写入 `.gitignore`，不要提交到仓库。

### 连接不同上游

```bash
# Ollama
python chatsrv.py --upstream http://127.0.0.1:11434

# LM Studio
python chatsrv.py --upstream http://127.0.0.1:1234

# 其它 OpenAI 兼容服务（带不带 /v1 均可，取决于上游根路径；主要探测项为 /v1/models）
python chatsrv.py --upstream http://127.0.0.1:8000

# 上游也需要 API Key
python chatsrv.py --upstream http://127.0.0.1:8000 --upstream-key upstream-secret
```

Strata 与 Basalt 默认都可能监听 `8080`。两者同时运行时，请修改其中一个引擎的端口，再把 `--upstream` 指向实际端口。

## 配置示例

`examples/basalt_config.example.json` 是一份脱敏后的 Basalt 引擎配置示例，仅用于说明字段；其中不含模型权重、固定机器路径或访问密钥。请按你的 Basalt 版本、显卡和模型文件位置调整。

网页网关自身不读取该文件；它是给本地 Basalt 引擎 `serve --config ...` 用的。

## 测试

自带一个零依赖冒烟测试，用合成上游验证鉴权、自动识别、代理、图片模型过滤和知识库：

```bash
python tests/smoke_test.py
```

它不会访问网络，不会启动真实引擎，也不读取本机密钥。

## 文档

- [配置与部署说明](docs/configuration.md)：CLI 参数、环境变量、上游适配、访问控制、外网分享、知识库和常见问题。
- [开发与接口说明](docs/development.md)：目录结构、HTTP 路由、模型发现返回、前端结构、样式与扩展点。
- 本机部署脚本（`serve-console.ps1`、`tunnel-console.ps1`、`启动.cmd` 等）不随仓库分发：它们含本机 Basalt 引擎目录、模型和本机密钥，只用于作者的 Windows 机器。

## 已验证范围

- **Basalt v0.11.0** 真实实例：自动识别、流式思考、视觉输入、256K 上下文、知识库、自动输出预算与界面回归。
- **Strata / Ollama / LM Studio / OpenAI 兼容**：使用按其服务端协议构造的本地模拟上游做自动化验收；未在本仓库测试真实模型推理。不同版本的字段可能有差异，欢迎提交兼容性改进。
- Windows 是主要使用环境；网关与前端本身只依赖 Python 标准库和浏览器，未在其它系统上做过完整实机验证。

## 说明

- 界面品牌为作者自用样式；本仓库是前端与网关层，不冒充 Basalt 或 Strata 官方项目。
- Basalt、Strata、Ollama、LM Studio 的名称和权利归各自项目所有。
- 外网分享依赖第三方临时隧道服务，可用性、限速和域名由该服务决定。

## 许可证

本项目采用 [MIT License](LICENSE) 开源，版权所有 © 2026 Cloudy0309。
