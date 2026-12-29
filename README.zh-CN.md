[English](README.md) · 简体中文

# codex-ctl

让 Codex 执行任务，审查改动，再把修改意见发回同一会话。
`codex-ctl` 通过官方 Codex CLI 的 app-server 控制本地会话，运行时仅使用 Python 3.11+ 标准库。
模型访问、认证和会话存储由 Codex 负责。

## 如何选择命令

`codex exec` 适合脚本执行，也支持 `exec resume` 和 JSON 事件。
脚本或上层 Agent 需要连续多轮审查和返工时，可以用 `codex-ctl` 管理整个会话。

| 需求 | `codex exec` | `codex-ctl` |
| --- | --- | --- |
| 续跑 | 用 `exec resume` 恢复已保存的会话 | 创建时保存 ID，用 `send` 续发，或交给常驻 daemon 排队执行 |
| 非 TTY 审批 | 配置执行策略 | 交给 Codex 审查，显式拒绝仍需人工交互的请求，避免等待输入 |
| 发现卡顿 | 在调用方设置时限 | 分开控制总超时、空闲超时，心跳显示已用时间、空闲时间和当前命令 |
| 观察进度 | 处理 CLI 输出或 JSON 事件 | 从 stderr 查看命令、压缩、模型改路、自动审批与 token 用量 |
| 人机交接 | 通过 `codex resume` 打开会话 | 检查回合后，直接用原 ID 执行 `resume-tui` |

复用会话能保留上下文，让温热的提示词前缀有机会命中缓存。实际命中取决于模型、服务商和间隔时间。
默认的 RPC 命令每次启动独立的 stdio 进程。需要脱离调用方继续运行时，可以向常驻 daemon 投递任务。

## 从源码目录安装

准备 **Codex CLI 0.177 或更高版本**，完成本地配置，确认 Python 版本至少为 3.11。
在 POSIX 系统的项目根目录选择一种方式。

```sh
# pipx
pipx install .

# 已激活的虚拟环境
python -m pip install .

# 直接软链，确保 ~/.local/bin 在 PATH 中
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/codex-ctl" "$HOME/.local/bin/codex-ctl"
```

启动脚本会解析软链并直接导入 `src/`，使用软链时请保留源码目录。
安装 Python 包后也可用 `python -m codex_ctl`。运行 `codex-ctl --version` 和 `codex-ctl --help` 检查入口。

## 快速上手

以下示例中的 `start` 和 `send` 会按本地配置发起真实 Codex 回合。

```sh
codex-ctl status -n 3
id_file="$(mktemp)"
codex-ctl start -C "$PWD" --name "测试审查" --save-id "$id_file" \
  -s read-only "找出测试中遗漏的边界条件，不要修改文件。"
thread_id="$(cat "$id_file")"
codex-ctl read "$thread_id" --turns
codex-ctl send "$thread_id" "如果只能加一条测试，你会先加哪一条？"
codex-ctl read "$thread_id" --last-assistant
codex-ctl resume-tui "$thread_id"
```

长任务可以用 `-f spec.txt`、`-f -`、位置参数 `-` 或管道输入。
`--json` 输出单个机器可读结果，`--stream` 实时输出助手文本，不同消息之间隔一个空行。
两者同时指定时 `--json` 优先。普通模式成功时输出最终答复。失败时 stdout 可能保留部分文本，
调用方应检查退出码，并查看 stderr 或 JSON 结果中的错误。

## 命令速查

```text
codex-ctl [--sock PATH] COMMAND ...
codex-ctl --version
```

| 命令 | 作用 |
| --- | --- |
| `status [-n N] [--json]` | 显示本地 daemon 版本和最近会话，按更新时间倒序排列，默认 10 条。 |
| `start [--name NAME] [--save-id FILE] [PROMPT]` | 默认在当前目录新建会话，在执行首轮前保存指定的 ID 文件。 |
| `send ID [--via rpc\|queue] [PROMPT]` | 续发任务，两种通道默认均等待结果。省略 `-C` 时保留会话目录。 |
| `queue ID [--wait] [PROMPT]` | 调用 `codex queue --resume`，默认投递即返回。可用精确的会话名投递，跟踪结果时请用 ID。 |
| `read ID [--turns] [--last-assistant] [--json]` | 读取会话元数据，可附带回合列表，或仅输出最后一条非空助手消息。 |
| `interrupt ID TURN_ID` | 请求中断指定回合。 |
| `resume-tui ID [-C DIR] [--no-approve-for-me]` | 用 `codex resume` 替换当前进程，默认传入 `--approve-for-me`。 |

- **通信方式**　RPC 默认使用 `codex app-server --stdio`。在子命令之前指定 `--sock PATH` 可改走
  `codex app-server proxy --sock PATH`。本地 stdio 进程退出会终止回合，因此拒绝 `--no-wait`。
  后台任务建议使用 `queue` 或 `send ID --via queue --no-wait`。常驻 socket 代理也接受 `--no-wait`。
- **参数覆盖**　`start` 和 RPC `send` 支持 `-m/--model`、`--effort`、`-C/--cwd`、
  `-s/--sandbox`、`-a/--approval-policy` 和 `--approvals-reviewer`。新会话默认使用
  `workspace-write`、`on-request` 和 `auto_review`。`send` 继承原会话设置。
  `--approve-for-me` 按新会话默认值补齐未指定的三项策略，显式参数优先。
  委派前请确认沙箱和审批范围。仍发到本客户端的交互请求会被拒绝。
- **等待控制**　`--timeout` 和 `--idle-timeout` 以秒计。目标会话的任何通知都会刷新 RPC 空闲计时。
  `--heartbeat` 在 RPC 长时间无进度日志时报告状态，`-q/--quiet` 可抑制进度。
  超时、SIGINT 和 SIGTERM 会请求 `turn/interrupt` 中断运行中的 RPC 回合。两个信号的退出码分别为 130 和 143。
- **队列跟踪**　队列只转交提示词和显式提供的 `-C`，模型、思考强度和审查策略由执行端决定。
  等待模式只读取投递前文件位置之后新增的 JSONL 记录，需要本地存在文件名含会话 ID 的 rollout。
  避免向同一个会话并发投递。队列超时只会停止等待，daemon 仍可继续执行。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CODEX_CTL_BIN` | `codex` | 可执行文件名或路径，不带额外参数 |
| `CODEX_CTL_MODEL` | 未设置 | `start` 的模型，省略时继承 Codex |
| `CODEX_CTL_EFFORT` | 未设置 | `start` 的思考强度，省略时继承 Codex |
| `CODEX_CTL_TIMEOUT` | `1800` | 等待总时限，单位为秒 |
| `CODEX_CTL_IDLE_TIMEOUT` | `600` | 最大空闲秒数 |
| `CODEX_CTL_HEARTBEAT` | `60` | RPC 无进度日志时的心跳间隔秒数 |
| `CODEX_CTL_SESSIONS_ROOT` | `~/.codex/sessions` | 本地 rollout 根目录 |

空值回退到默认值。时间设为 0 可关闭对应计时器。无效整数或负数会触发警告并使用默认值。
未覆盖模型和思考强度时，Codex 读取自己的配置，通常位于 `~/.codex/config.toml`。
daemon 状态查询默认使用 `~/.codex/app-server-control/app-server-control.sock`。

## 编排 Skill

让上层 Agent 读取 [skills/codex-ctl](skills/codex-ctl/SKILL.md)，或将整个目录放入其技能搜索路径。
以 Claude Code 为例，先确认 `codex-ctl` 已在 PATH 中且目标位置空闲，再从项目根目录建立软链。

```sh
mkdir -p "$HOME/.claude/skills"
ln -s "$PWD/skills/codex-ctl" "$HOME/.claude/skills/codex-ctl"
```

该 Skill 要求编排方独立检查 diff 并复跑验证。Codex 元数据禁止隐式调用，仍可显式指定 `$codex-ctl`。

## 协议兼容与离线验证

app-server 协议仍处于实验阶段，目标版本为 Codex CLI **>=0.177**。
测试用合成数据和真实伪服务器子进程覆盖两代审批响应、空权限、MCP 拒绝、token 用量、
通信故障与信号处理，无需安装 Codex 或提供模型凭据。
更新协议支持时，用本地 CLI 离线导出的官方 Schema 核对测试数据。

```sh
python -B -m unittest discover -v -s tests
python -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py

# 可选，用已安装的 Codex CLI 离线导出 Schema
codex app-server generate-json-schema --experimental --out build/schema
```

提示词、命令日志、rollout 和 JSON 输出可能含敏感内容，分享前请检查。
参见[更新记录](CHANGELOG.md)和 [MIT 许可证](LICENSE)。
