[English](README.md) · 简体中文

# codex-ctl

从终端或编排工具运行、检查和审查本地 Codex 会话。
`codex-ctl` 0.2.0 使用 Python 3.11+ 标准库。认证、模型访问、配置和会话存储由官方 Codex CLI 负责。
本项目面向 0.177 系列，已按 **0.177.4 稳定版 schema** 核对 RPC 消息，无需开启实验性 API。

## 从源码目录安装

先配置好 Codex CLI。在 POSIX 系统的项目根目录选择一种安装方式。

```sh
# pipx
pipx install .

# 已激活的虚拟环境
python -m pip install .

# 直接软链，确保 ~/.local/bin 在 PATH 中
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/codex-ctl" "$HOME/.local/bin/codex-ctl"
```

启动器会解析软链并直接导入 `src/`，使用软链时请保留源码目录。
安装 Python 包后也可用 `python -m codex_ctl`。运行 `codex-ctl --version` 和 `codex-ctl --help` 检查入口。

## 首次审查

以下命令会发起真实 Codex 回合。请在有权检查的项目中执行。

```sh
codex-ctl models
codex-ctl status -C "$PWD" -n 3
id_file="$(mktemp)"
codex-ctl start -C "$PWD" -s read-only --name "测试审查" --save-id "$id_file" \
  "找出测试中遗漏的边界条件，不要修改文件。"
thread_id="$(cat "$id_file")"
codex-ctl read "$thread_id" --turns
codex-ctl send "$thread_id" "你会先测哪个边界条件？"
codex-ctl review "$thread_id" --base main --json
codex-ctl resume-tui "$thread_id"
```

## 命令速查

调用方式为 `codex-ctl [--sock PATH] COMMAND ...`，可用 `codex-ctl COMMAND --help` 查看帮助。
除 `resume-tui` 外，所有命令均支持 `--json` 和 `-q/--quiet`。

| 命令 | 作用 |
| --- | --- |
| `status [-n N] [-C DIR] [--search TERM] [--archived]` | 显示 daemon 状态和按更新时间倒序排列的会话，默认 10 条。可按目录、关键词筛选，用 `--archived` 查看已归档会话。 |
| `models [--all]` | 获取全部分页，显示模型 ID、默认模型标记、默认及可选思考强度和描述。`--all` 包含隐藏模型。JSON 使用 `models` 数组。 |
| `start [PROMPT]` | 默认在当前目录创建会话并执行首轮。 |
| `send ID [--via rpc\|queue] [--compact-at RATIO] [PROMPT]` | 续发任务，两种通道默认均等待结果。RPC 可按上下文窗口水位在回合开始前压缩。省略 `-C` 时保留会话目录。 |
| `queue ID [--wait] [PROMPT]` | 通过 `codex queue` 投递，默认投递即返回。可用精确的会话名投递，跟踪结果时请用 ID。 |
| `fork ID [--last-turn TURN_ID] [PROMPT]` | 复制历史，可指定最后保留的回合。省略提示词时输出新 ID，或返回含 `threadId`、`forkedFrom` 和 `thread` 的 JSON。提供提示词时在新会话执行首轮。 |
| `review [ID] [--new] [--compact-at RATIO] [-C DIR] [-m MODEL]` | 在指定会话执行审查。省略 ID 或指定 `--new` 时新建只读会话，审批策略为 `never`，目录默认为当前目录。 |
| `compact ID [--timeout SECONDS]` | 恢复会话，等待压缩完成通知或压缩项完成。成功时 JSON 包含值为 `compacted` 的 `status` 和 `elapsedSec`。 |
| `revert ID --before-turn TURN_ID` | 在分页会话中截断持久化回合历史，移除指定回合及其后续回合。服务端会拒绝旧式非分页会话。请先核对 ID。工作区文件不会变更。 |
| `read ID [--turns] [--last-assistant]` | 读取元数据，包括可用的思考强度。回合列表显示耗时、各类条目数量与错误。JSON 默认返回会话，`--last-assistant` 返回含 `text` 的结果。 |
| `interrupt ID TURN_ID` | 请求中断 daemon 正在执行的指定回合。 |
| `steer ID TURN_ID [-i IMAGE] [PROMPT]` | 向 daemon 正在执行的指定回合追加文本和可选图片。回合 ID 过期时请求失败。 |
| `resume-tui ID [-C DIR] [--no-approve-for-me]` | 用 `codex resume` 替换当前进程，默认传入 `--approve-for-me`。 |

审查目标互斥。默认的 `--uncommitted` 涵盖暂存、未暂存和未跟踪的改动。
也可选择 `--base BRANCH`、`--commit SHA [--title TITLE]` 或 `--custom TEXT`。
审查会等待回合完成。没有最终助手答复时，使用退出审查模式时返回的报告。

## 提示词和 RPC 参数

可以提供一个位置参数，或使用 `-f FILE` 读取 UTF-8 文件、`-f -`、位置参数 `-` 或管道 stdin。
用 `--` 分隔以连字符开头的提示词。不带提示词的 `fork ID` 始终只复制会话元数据。
用位置参数 `-` 或 `-f -` 显式读取管道，即使打开的管道已有内容，裸 `fork` 也不会读取或等待 stdin。

```sh
codex-ctl start -- "- 检查输入边界。"
codex-ctl send "$thread_id" --stream -- "--- Markdown"
codex-ctl fork "$thread_id" --name "备选方案" --save-id "$id_file"
codex-ctl start -s read-only -i diagram.png --output-schema answer.json \
  --summary concise "描述这张图。"
```

`start` 和 `fork` 支持 `--name NAME`、`--save-id FILE` 和 `--ephemeral`。
ID 在首轮开始前写入文件。临时会话适用于一次性任务，后续可能无法恢复。

`start`、RPC `send` 和 `fork` 支持以下覆盖项。

| 参数 | 作用 |
| --- | --- |
| `-C/--cwd DIR`、`-m/--model MODEL`、`--developer-instructions TEXT` | 覆盖会话目录、模型或开发者指令。 |
| `-s/--sandbox`、`-a/--approval-policy`、`--approvals-reviewer` | `start` 默认使用 `workspace-write`、`on-request` 和 `auto_review`。`send` 和 `fork` 继承原会话设置。`--approve-for-me` 按新建会话的默认值补齐缺项，显式参数优先。 |
| `--effort VALUE`、`--summary auto\|concise\|detailed\|none` | 设置回合思考强度和推理摘要格式。可用 `models` 查询可选强度。 |
| `-i/--image PATH_OR_URL` | 可重复指定，在文本后附加本地文件、HTTP(S) 地址或 data URL。本地文件必须存在。`steer` 同样支持。 |
| `--output-schema FILE` | 读取 UTF-8 JSON 对象，约束最终答复的结构。 |
| `--add-dir DIR`、`--network-access` | 给 workspace-write 沙箱增加可写根目录，路径转为绝对路径，或开启网络。可重复指定 `--add-dir`。只读沙箱可单独开启网络。 |

在 `fork` 上使用回合参数时请提供提示词。授予写入或网络权限前请检查范围。
到达本客户端的交互审批、权限及 MCP 输入请求会被拒绝。

## 通信和等待

- 默认每次 RPC 调用启动独立的 `codex app-server --stdio`。用 `--sock PATH` 选择
  `codex app-server proxy --sock PATH`。查询自定义 socket 时，`status` 报告握手结果，
  成功显示 `reachable` 和 `userAgent`，失败显示 `unreachable`。
  本地 stdio 拒绝 `--no-wait`，常驻代理可接受该选项。
  `--auto-sock` 或 `CODEX_CTL_AUTO_SOCKET` 可选择复用已存在的默认 socket 文件，
  找不到文件时继续使用 stdio。
- `interrupt` 和 `steer` 需要连接拥有该回合的 daemon。优先使用显式指定的 socket，
  否则检查默认 socket 文件。要中断本地 stdio 回合，请给控制器进程发送 SIGINT 或 SIGTERM。
- `start`、`send`、`queue --wait`、带提示词的 `fork` 和 `review` 均支持按秒设置
  `--timeout`、`--idle-timeout`、`--heartbeat`。RPC 等待包含收到回合确认之前的时间。
  目标会话通知会刷新空闲计时。超时或收到信号时会请求中断已知的活动 RPC 回合。
  如服务器在超时中断生效前已完成回合，则保留成功结果。
- RPC 回合命令还支持 `--timeout-grace`。总时限到达时，若助手正在持续输出文本且没有
  活动命令或工具，可在宽限时段内继续等待答复。输出停滞或开始新工作会结束宽限，
  空闲时限和信号仍然生效。
- RPC `send` 和恢复已有会话的 `review` 支持 `--compact-at`，比例范围为 `(0, 1]`。
  最新 rollout 或恢复响应中的上下文比例达到水位时，会在新回合开始前完成压缩。
  预压缩失败会停止本次请求。队列投递不支持此参数。
- 队列转交提示词和显式提供的 `-C`。模型、思考强度、沙箱和审批策略由执行端决定。
  `send --via queue` 拒绝 RPC 专用参数，包括图片、输出 schema、额外目录、网络权限、
  开发者指令、摘要和事件文件。使用 `--no-wait` 可投递即返回。
  等待时从投递前的文件偏移量开始读取本地 rollout 新记录，允许新文件在 0.5 秒内出现。
  避免向同一会话并发投递。超时或收到信号只会停止等待，执行端仍可继续运行。

## 结果和诊断

普通模式成功时输出最终答复，`--stream` 实时输出助手文本。
`--json` 优先，stdout 始终写入一个 JSON 对象，包括输入无效、RPC 失败、超时或中断的情况。
错误结果包含值为 `false` 的 `ok`、`status`、`error` 及已知的会话 ID、回合 ID 和信号编号。
即使已有部分输出也要检查退出码。SIGINT 和 SIGTERM 对应 130 和 143。
未指定 JSON 时，即使启用 `-q` 也会在 stderr 报告错误。

进度写入 stderr，包括心跳中的活动命令和工具、文件改动、计划、搜索、子代理活动、自动审批、
警告、模型切换、压缩和 token 用量。`-q` 可关闭进度。等待结果按情况提供 `elapsedSec`、
`usage` 和 `signal`。RPC 回合另有 `compacted` 和 `filesChanged`。
RPC 回合结果含 `retries`，用于统计上游可重试错误通知。

在 `start`、RPC `send`、带提示词的 `fork` 和 `review` 中，`--events-file FILE` 会以
JSONL 追加目标会话的通知，每行一个含 `method` 和 `params` 的对象。
事件、命令日志、提示词、rollout 和 JSON 输出可能包含敏感内容。请保存在公共仓库外，分享前检查。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CODEX_CTL_BIN` | `codex` | 可执行文件名或路径，不带额外参数 |
| `CODEX_CTL_MODEL` | 未设置 | 仅覆盖 `start` 的模型 |
| `CODEX_CTL_EFFORT` | 未设置 | 仅覆盖 `start` 的思考强度 |
| `CODEX_CTL_TIMEOUT` | `1800` | 等待总时限，单位为秒 |
| `CODEX_CTL_TIMEOUT_GRACE` | `120` | 活动助手文本流可延长的最大秒数，设为 0 可关闭 |
| `CODEX_CTL_IDLE_TIMEOUT` | `600` | 最大空闲秒数 |
| `CODEX_CTL_HEARTBEAT` | `60` | 安静等待时的心跳间隔秒数 |
| `CODEX_CTL_SOCKET` | `~/.codex/app-server-control/app-server-control.sock` | 控制活动回合时使用的默认 socket，供状态查询参考 |
| `CODEX_CTL_AUTO_SOCKET` | `false` | 默认 socket 文件存在时自动复用。真值为 `1`、`true`、`yes` 或 `on` |
| `CODEX_CTL_COMPACT_AT` | 未设置 | RPC `send` 和恢复会话 `review` 的默认上下文水位，范围为 `(0, 1]` |
| `CODEX_CTL_SESSIONS_ROOT` | `~/.codex/sessions` | 本地 rollout 根目录 |

空值回退到默认值。设为 0 可关闭对应计时器。
仅在解析使用相应计时器的命令及其帮助时，无效整数和负数才会触发警告并使用默认值。
未覆盖的选项由 Codex 读取自身配置。

## 编排和离线验证

[编排 Skill](skills/codex-ctl/SKILL.md) 指导调用方独立审查 diff 并复跑验证。
将整个目录复制或软链至所选的技能搜索路径。Codex 需要显式调用 `$codex-ctl`。

测试只使用合成数据和伪 app-server 子进程，无需模型、网络、真实 Codex 可执行文件或个人会话目录。
内置协议检查始终执行。若要比对官方 schema，将 `CODEX_CTL_SCHEMA_DIR` 指向现有稳定版导出目录，
其中应含 `ClientRequest.json`、`ServerRequest.json`、`ServerNotification.json`、
`ClientNotification.json`、`v1/` 和 `v2/`。

```sh
python3 -B -m unittest discover -v -s tests
CODEX_CTL_SCHEMA_DIR="$SCHEMA_DIR" python3 -B -m unittest discover -v -s tests -p "test_schema_contract.py"
python3 -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py
```

参见[更新记录](CHANGELOG.md)和 [MIT 许可证](LICENSE)。
