# Codex Subagents

把本机 Codex CLI 接入 MCP 客户端。你可以把一项任务交给后台会话，在主对话里继续工作，稍后取回结果，也可以沿同一线程追问、创建分支或审查 Git 改动。Antigravity 提供一个显示进度、历史对话和命令输出的监视器。

## 安装

需要 Python 3.10+ 和已完成认证的 Codex CLI。先在终端确认 `codex --version` 和一次普通 Codex 会话能正常运行。服务通过 stdio 等待客户端请求，启动后终端保持安静属于正常行为。[Codex CLI 安装说明](https://developers.openai.com/codex/cli/)

直接从 GitHub 远程一键运行或安装（无需手动克隆，也无需安装 Node.js）：

```sh
uvx --from git+https://github.com/072688hl-ctrl/codex-subagent-mcp codex-subagent-mcp
```

```sh
pipx install git+https://github.com/072688hl-ctrl/codex-subagent-mcp
```

如果已经克隆到本地，也可以在仓库根目录执行 `uvx --from . codex-subagent-mcp` 或 `pipx install .`。`pipx` 安装后，客户端直接启动 `codex-subagent-mcp` 即可。附带的监视器已经预构建，安装时无需 Node.js。

### Antigravity 插件

确保 Antigravity 能从 `PATH` 找到 `uvx` 和 Codex。在包含本插件的 Marketplace 条目中点击 **Install**，或在本地仓库根目录运行以下命令。插件自动注册 MCP 服务，并使用 Antigravity 分配的持久数据目录。[Antigravity 插件文档](https://antigravity.google/docs/plugins/)

```sh
agy plugin install https://github.com/072688hl-ctrl/codex-subagent-mcp
```

本地克隆目录也可执行 `agy plugin install .`。

打开 **Codex Subagents** 面板，或在对话里调用 `codex_open_monitor`。右侧辅助栏和全局视图共享运行记录。

### Claude Code、Cursor 与其他 stdio 客户端

使用 `pipx` 安装后，可用一条命令注册 Claude Code。

```sh
claude mcp add --transport stdio codex-subagent -- codex-subagent-mcp
```

Cursor 可将以下内容写入项目的 `.cursor/mcp.json`。使用 `mcpServers` 的其他客户端采用相同配置。若使用 `uvx` 免安装运行，把 `command` 改为 `uvx`，把 `args` 改为 `["--from", "git+https://github.com/072688hl-ctrl/codex-subagent-mcp", "codex-subagent-mcp"]`。[Cursor MCP 文档](https://cursor.com/docs/context/mcp) · [Claude Code MCP 文档](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "codex-subagent": {
      "command": "codex-subagent-mcp",
      "args": []
    }
  }
}
```

| 客户端 | 执行、续聊、分支、审查 | 查看进度 |
| --- | --- | --- |
| Antigravity | MCP 工具 | 辅助栏、全局监视器或工具查询 |
| Claude Code | MCP 工具 | `codex_poll`、`codex_wait` 和会话历史 |
| Cursor | MCP 工具 | 工具查询。嵌入式界面取决于客户端版本 |
| 通用 MCP stdio 客户端 | 支持 `tools/call` 即可执行 | 工具查询。渲染 HTML 资源需要 MCP Apps 支持 |

## 使用

| 任务 | 工具及行为 |
| --- | --- |
| 启动 | `codex_spawn(prompt, cwd=..., background=True)` 返回 `run_id`。可传入角色、上下文文件、图片和 `output_schema`。 |
| 查看与停止 | `codex_poll`、`codex_wait` 在启动任务的服务进程中查询结果。`codex_cancel` 也能请求共享同一 SQLite 库的另一个进程取消任务。取消等待请求会结束本次等待，后台任务仍可继续。 |
| 继续与分支 | `codex_send` 沿原线程续聊，`codex_fork` 创建独立线程。非临时会话中断后，返回的 `resumable` 表示能否通过 `subagent_id` 继续。 |
| 审查 | `codex_review` 使用只读沙箱。`uncommitted`、`base`、`commit` 最多选一个。审查已有 worktree 时传入其 `cwd`。 |
| 模型与记录 | `codex_list_models` 读取用户配置引用的模型目录。`codex_list_subagents`、`codex_get_subagent`、`codex_delete_subagent` 管理历史，删除原生 Codex 会话需要显式启用对应参数。 |
| 监视器 | `codex_open_monitor` 打开面板。面板通过 `codex_ui_snapshot`、`codex_ui_subagent_detail`、`codex_ui_resolve_file`、`codex_ui_state` 和 `codex_ui_rename_subagent` 查看进度、翻页、定位文件和保存偏好。 |

普通会话的轮次摘要、命令预览和中断恢复上下文保存在 `registry.db`。`ephemeral=True` 会传递 CLI 的 `--ephemeral`，同时跳过托管对话历史。SQLite 仍记录该次运行的标识、所属进程、状态和时间等运行元数据。前台调用能取得当轮输出。监视器保留正在运行的任务和最近 100 条结束记录。

## 配置

模型按工具参数、`CODEX_SUBAGENT_DEFAULT_MODEL`、Codex `config.toml` 的顶层 `model` 依次选择。三者均为空时，服务省略 `-m`，由 Codex CLI 自行选择。

| 环境变量 | 默认值或用途 |
| --- | --- |
| `CODEX_BINARY`、`CODEX_HOME` | 自动寻找 CLI。配置与原生会话默认来自 `~/.codex`。 |
| `CODEX_SUBAGENT_STATE_DIR` | `~/.codex-subagent-mcp`。同一主机上需要共享监视器和取消请求的服务应使用同一目录。插件默认使用 `${PLUGIN_DATA}`。 |
| `CODEX_SUBAGENT_DEFAULT_MODEL`、`CODEX_SUBAGENT_DEFAULT_EFFORT` | 可指定模型，默认推理强度为 `medium`。 |
| `CODEX_SUBAGENT_DEFAULT_SANDBOX`、`CODEX_SUBAGENT_MAX_SANDBOX` | 分别为 `read-only` 和 `workspace-write`。 |
| `CODEX_SUBAGENT_DEFAULT_TIMEOUT` | 单次运行默认总超时 1800 秒（30 分钟）。 |
| `CODEX_SUBAGENT_IDLE_TIMEOUT` | 进程完全无输出时的静默超时，默认 600 秒（设 `0` 关闭）。 |
| `CODEX_SUBAGENT_ALLOWED_ROOTS` | 可选的部署路径上限。缺省时使用调用自身的路径约束，显式空值表示允许列表为空。 |
| `CODEX_SUBAGENT_DEFAULT_ADD_DIRS` | `workspace-write` 的附加目录。两类目录列表均使用系统路径分隔符，Windows 使用分号，POSIX 使用冒号。 |
| `CODEX_SUBAGENT_MAX_INLINE_BYTES`、`CODEX_SUBAGENT_MAX_TOTAL_INLINE_BYTES` | 内联文件默认单文件 32768 字节、每次交接合计 131072 字节。 |
| `CODEX_SUBAGENT_ALLOW_NATIVE_SESSIONS` | `1` 允许通过完整 UUID 访问未登记的原生会话，默认 `0`。 |
| `CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES` | `1` 允许自定义 profile 和受限的 CLI 配置覆盖，默认 `0`。 |
| `CODEX_SUBAGENT_UI_HTML` | 用指定 HTML 文件覆盖内置监视器，适合本地前端开发。 |

## 开发

`server.py` 注册工具、调度任务并处理 stdio 取消。`codex_runner.py` 构建 CLI 参数、解析 JSONL 并回收子进程。`state_store.py` 管理 SQLite 和原生会话读取。`mcp_app_bridge.py` 提供 MCP Apps 元数据及内置 HTML 资源。

在已激活的虚拟环境中，从仓库根目录运行以下命令。离线测试启动本地 CLI 替身和真实 MCP 服务，无需模型账号。

```sh
python -m pip install .
python -B test_mcp.py
python -u -B server.py
```

修改前端后运行 `npm ci --prefix ui` 和 `npm run build --prefix ui`，并提交生成的 `ui/dist/monitor.html`。使用 `uv build` 生成 sdist 和 wheel。验证插件清单可运行 `agy plugin validate --strict .`。

测试旧 SDK 时使用 `python -m pip install ".[mcp12]"`。MCP 1.2.0 依赖 Pydantic 2.14 已移除的接口，这个安装选项会选取兼容版本。
