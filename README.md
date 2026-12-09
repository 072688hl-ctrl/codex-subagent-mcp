# Codex Subagents MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-black?logo=discourse&logoColor=white)](https://linux.do/)

在 **Antigravity（反重力）** 中无感调用本地 Codex CLI，自带 Codex 风格右侧边栏面板；配合 **Magpie** 等多模型路由配置，即可实现由 **Gemini 4 作为主控大脑，按需调用其他模型并行写代码、改界面、做审查** 的开发工作流。

> 本项目完全免费开源（MIT），不内置任何 API Key、中转服务或遥测，需用户自备本地 Codex CLI 与模型配置。

同时支持标准 MCP stdio 协议，可接入 Claude Code、Cursor 及其他 MCP 客户端。

## 效果预览

**Antigravity 完整工作区（左侧插件入口 + 中间 Gemini 4 主对话 + 右侧多项目多子代理侧边栏）**

![Antigravity 完整工作区与 Codex Subagents 侧边栏](assets/preview-workspace.jpg)

**MCP App 子代理对话详情（多标签切换、命令折叠、实时回复、底部切换模型/思考强度/沙箱）**

![Codex Subagents 对话详情与底部控制栏](assets/preview-conversation.jpg)

---

## 核心特性

- **Antigravity 内无感调用 Codex**
  主对话直接委派任务给 Codex 子代理，无需切换终端或手动粘贴上下文。内置 Antigravity MCP App 侧边栏，像原生 Codex 一样实时查看思考过程、终端命令输出、文件变更和代码 Diff，点击变更文件即可直跳 Antigravity 编辑器。
- **随时暂停，保留完整上下文重启**
  运行中可以随时在侧栏点击「中止」或通过 `codex_cancel` 暂停任务。服务会自动持久化当前会话断点、已执行命令、文件改动与中间结论，后续重启或重连后沿同一线程继续推进，不丢失上下文，也不重复劳动。
- **中途无缝切换模型与思考强度**
  任务跑到一半想换更强或更快的模型？直接在侧栏底部切换模型和思考强度（`low / medium / high / xhigh`）即可续跑；运行期间甚至可以提前拟好下一条指令并预选新模型，一键「停并发」直接接力。
- **多项目、多子代理并行管理**
  侧栏按项目目录自动分组，支持后台并行运行多个子代理、多标签页切换并各自保留输入草稿、面板内一键新建 / 重命名 / 搜索 / 删除，以及关闭重开面板后自动恢复上次打开的位置。
- **配合 Magpie，让 Gemini 4 调度任意模型干活开发**
  本 MCP 自动读取 `~/.codex/config.toml` 及其关联的模型目录。只要在本地配合 **Magpie** 接入你的多模型网关与模型列表，就能在 Antigravity 里用 Gemini 4 统筹需求、拆解方案与验收，同时把具体编码、前端实现、架构审计并行派发给其他外部模型落地。
- **默认不人为强杀长任务**
  子代理默认不设强制运行超时，深度思考与大型开发任务不会被中途误杀；遇到上游模型或网络异常时 Codex 自身会停止并保存断点，用户也可随时手动中止。

---

## 典型用法：Antigravity（Gemini 4）+ Magpie + Codex Subagents

1. 在本地完成 Codex CLI 安装，并通过 **Magpie**（或 `~/.codex/config.toml`）配好你想调用的模型目录与凭据；
2. 安装本插件/MCP 到 Antigravity；
3. 在 Antigravity 主对话中直接告诉 Gemini 4，例如：
   - *“把前端改版和后端单测拆成两个后台子代理，分别派给指定模型并行开发。”*
   - *“先暂停这个子代理，换另一个模型接着把剩余测试修完。”*
4. 打开右侧 **Codex Subagents** 面板，即可实时盯进度、点文件进编辑器、随时中止或切模型接管。

---

## 安装

需要 Python 3.10+ 和已可用的 Codex CLI（先确认终端中 `codex --version` 可运行）。内置监视器已预构建，安装时无需 Node.js。[Codex CLI 文档](https://developers.openai.com/codex/cli/)

### 1. Antigravity 一键插件安装（推荐）

确保 `uvx` 和 `codex` 在 `PATH` 中，运行以下命令即可自动注册 MCP 服务、侧边栏监视器与独立数据目录：

```sh
agy plugin install https://github.com/072688hl-ctrl/codex-subagent-mcp
```

本地克隆目录也可执行 `agy plugin install .`。安装后在侧边栏 `+` 菜单打开 **Codex Subagents**，或在对话中调用 `codex_open_monitor`。

### 2. `uvx` / `pipx` 通用 stdio 安装

不依赖仓库克隆，直接从 GitHub 启动或安装：

```sh
uvx --from git+https://github.com/072688hl-ctrl/codex-subagent-mcp codex-subagent-mcp
```

```sh
pipx install git+https://github.com/072688hl-ctrl/codex-subagent-mcp
```

*(服务通过 stdio 等待 MCP 客户端握手，直接运行后终端保持静默属正常现象。)*

### 3. Claude Code、Cursor 与其他 MCP 客户端

使用 `pipx` 安装后，Claude Code 可一行接入：

```sh
claude mcp add --transport stdio codex-subagent -- codex-subagent-mcp
```

Cursor（`.cursor/mcp.json`）或其他使用 `mcpServers` 的客户端：

```json
{
  "mcpServers": {
    "codex-subagent": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/072688hl-ctrl/codex-subagent-mcp",
        "codex-subagent-mcp"
      ]
    }
  }
}
```

| 客户端 | 派发、暂停续跑、切模型、分支、审查 | 实时查看方式 |
| --- | --- | --- |
| Antigravity | 完整 MCP 工具 | 右侧辅助栏 / 全局面板 + 点击文件跳转编辑器 |
| Claude Code | 完整 MCP 工具 | `codex_poll`、`codex_wait` 与历史查询 |
| Cursor | 完整 MCP 工具 | 工具查询（内嵌 UI 取决于客户端对 MCP Apps 支持） |
| 其他 MCP stdio 客户端 | 支持 `tools/call` 即可使用 | 工具查询 |

---

## MCP 工具一览

| 能力 | 工具 | 说明 |
| --- | --- | --- |
| 启动子代理 | `codex_spawn` | 支持角色、上下文文件、图片、`output_schema`、Git worktree 与 `background=True` 并行运行 |
| 续跑 / 切模型 | `codex_send` | 沿原线程继续对话，支持随时切换 `model`、`reasoning_effort` 与 `sandbox`，自动带上中断断点上下文 |
| 思路分叉 | `codex_fork` | 从已有子代理分叉出独立线程，不影响原会话，适合多模型/多方案对比 |
| 代码审查 | `codex_review` | 只读沙箱下执行 `codex exec review`（支持 `uncommitted`、`base`、`commit`） |
| 进度与暂停 | `codex_poll` / `codex_wait` / `codex_cancel` | 查询进度、分批等待或中止任务（支持跨进程中止并保留恢复断点） |
| 模型与历史 | `codex_list_models` / `codex_list_subagents` / `codex_get_subagent` / `codex_delete_subagent` | 发现 Magpie/Codex 配置中的可用模型，管理多项目托管记录 |
| 监视器 | `codex_open_monitor` | 打开或刷新 Antigravity 侧边栏与全局监控面板 |

普通托管会话的轮次摘要、命令预览和中断恢复断点持久化在 `registry.db`（SQLite WAL）。`ephemeral=True` 会向 CLI 传入 `--ephemeral` 且不保存对话历史，仅在 SQLite 中保留脱敏后的运行状态元数据。

---

## 配置环境变量

模型解析顺序：`工具显式参数` → `CODEX_SUBAGENT_DEFAULT_MODEL` → `~/.codex/config.toml` 顶层 `model` → 省略 `-m` 跟随 Codex CLI 默认。

| 环境变量 | 说明与默认值 |
| --- | --- |
| `CODEX_BINARY`、`CODEX_HOME` | 自动定位 CLI；配置与模型目录默认读取 `~/.codex`（兼容 Magpie 配置） |
| `CODEX_SUBAGENT_STATE_DIR` | 状态目录，默认 `~/.codex-subagent-mcp`（Antigravity 插件默认 `${PLUGIN_DATA}`） |
| `CODEX_SUBAGENT_DEFAULT_MODEL`、`CODEX_SUBAGENT_DEFAULT_EFFORT` | 默认模型与推理强度（默认 `medium`） |
| `CODEX_SUBAGENT_DEFAULT_SANDBOX`、`CODEX_SUBAGENT_MAX_SANDBOX` | 默认沙箱 `read-only`，上限默认 `workspace-write`（按需可放开 `danger-full-access`） |
| `CODEX_SUBAGENT_DEFAULT_TIMEOUT` | 可选总超时秒数，默认 `0`（不限制，由模型或用户自行停止） |
| `CODEX_SUBAGENT_IDLE_TIMEOUT` | 可选完全无输出静默超时秒数，默认 `0`（不限制） |
| `CODEX_SUBAGENT_ALLOWED_ROOTS`、`CODEX_SUBAGENT_DEFAULT_ADD_DIRS` | 可选部署路径上限与附加可写目录（Windows 分号分隔，POSIX 冒号分隔） |
| `CODEX_SUBAGENT_ALLOW_NATIVE_SESSIONS` | 设为 `1` 允许按完整 UUID 访问未登记的原生 Codex 会话，默认 `0` |
| `CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES` | 设为 `1` 允许自定义 profile 与受限 CLI 覆盖项，默认 `0` |
| `CODEX_SUBAGENT_UI_HTML` | 开发时指定本地监视器 HTML 路径覆盖内置资源 |

---

## 开发与测试

- 核心模块：`server.py`（并发 MCP 调度与工具）、`codex_runner.py`（CLI 执行与 JSONL 解析）、`state_store.py`（SQLite WAL 与断点持久化）、`mcp_app_bridge.py`（MCP Apps 桥接）、`ui/`（零外部依赖单文件前端）。
- 离线回归测试使用本地 CLI 替身，无需真实模型账号：

```sh
python -m pip install .
python -B test_mcp.py
```

修改前端后重建单文件产物并校验：

```sh
npm ci --prefix ui
npm test --prefix ui
```

构建分发包与校验 Antigravity 插件：

```sh
uv build
agy plugin validate --strict .
```

---

## 社区与致谢

- 感谢 [LINUX DO 社区](https://linux.do/) 的开源分享氛围与技术交流支持，欢迎在社区内交流使用反馈与改进建议。
- 本项目采用 [MIT License](LICENSE) 开源。
