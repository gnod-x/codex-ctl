# codex-ctl 开发契约

本项目通过官方 Codex CLI 的 app-server JSON-RPC 管理本地会话。源码启动器、Python 模块和安装后的入口共用 `codex_ctl.cli:main`。
所有公共帮助、诊断和进度日志使用英文。双语 README、更新记录和配套 Skill 同步描述可见行为。

## 边界

- 支持 Python 3.11 及以上版本。运行时和测试只用标准库。`setuptools` 仅用作 PEP 517 构建后端。模型调用、认证、配置和会话存储由用户安装的 Codex CLI 负责。
- `config.py` 集中处理环境变量，计时器和压缩水位按需求值。环境中的模型及思考强度只给 `start` 提供默认值。`start` 和新建的 `review` 默认用当前目录，`send`、`fork`、`queue` 和已有会话上的审查仅在显式指定 `-C` 时改变目录。
- `rpc.py` 负责子进程、请求和双向消息分派。EOF 必须唤醒所有等待者。`tracker.py` 用同一把锁保护回合状态。`runner.py` 负责回合、压缩和本地 rollout 的等待、中断与结果。`cli.py` 负责参数、命令调度、输出和退出码。
- 公共仓只使用合成测试数据与通用示例。禁止写入个人目录、内网地址、私有服务标识、实际模型配置、凭据、会话记录、生产日志和机器专属脚本。测试临时目录和诊断文件放在仓库外。发布前扫描全部文件和隐藏目录，私有值检查清单留在仓库外。

## 命令与协议

- 最低目标为 Codex CLI 0.177，0.2.0 按 0.177.4 稳定版 schema 核对，无需 `experimentalApi`。变更字段时用现成稳定版导出核对方法、必填项、嵌套属性、枚举和回包，另测通知乱序与版本兼容。
- `models` 处理分页。`status` 对自定义 socket 报告实际握手结果。`read` 可读取回合和最后答复。`start`、RPC `send`、带提示词的 `fork` 和 `review` 必须先订阅，再发起回合并绑定返回的 ID。`--events-file` 只追加目标会话的通知。
- RPC 回合只在最近有 `item/agentMessage/delta` 且没有活动命令或工具时延长总时限。宽限最多为配置秒数，且增量距今不得超过 15 秒或宽限时长中的较小值。空闲时限和信号优先生效。结果报告上游 `willRetry` 次数。
- `send` 和恢复已有会话的 `review` 可按 `--compact-at` 水位读取最新 rollout 用量，并在回合前等待压缩。优先采用 rollout，再看恢复响应。失败时不得启动该回合。队列模式拒绝此 RPC 选项。
- `compact` 等待压缩完成事件，`revert` 从指定回合前截断历史。`interrupt` 与 `steer` 只通过 daemon socket 操作活动回合。本地 stdio 进程独占回合，禁止 `--no-wait`。`send --via queue` 拒绝 RPC 专用选项。队列等待超时或中断只停止观察。
- 默认 RPC 保持 stdio。仅在 `--auto-sock` 或 `CODEX_CTL_AUTO_SOCKET` 开启且默认 socket 文件存在时复用 daemon proxy，文件缺失时回退 stdio。
- 正常结束优先输出最终答复或审查报告，异常时保留更完整的分段文本。stdout 用于结果，进度写入 stderr。`--json` 覆盖流式输出，错误、信号和超时也必须返回单个 JSON 对象。禁止因静默、流式输出或已有部分文本而吞掉失败原因。
- 按请求方法分别拒绝新旧审批、权限请求及 MCP 交互。未知方法返回 JSON-RPC 错误。禁止自动批准或等待终端输入。检查通知参数顶层的 `willRetry`，成功回合不得携带过期错误。

## 验证与发布

修改协议时同步更新 `tests/fake_app_server.py`、行为测试和 `tests/test_schema_contract.py`。
离线测试使用真实伪服务器子进程，禁止调用真实 Codex、外部模型或网络，禁止读取真实用户会话。单独的真实只读冒烟需要明确授权。

在项目根目录执行离线门禁。未设置 `CODEX_CTL_SCHEMA_DIR` 时内置契约检查仍运行，只跳过外部文件比对。
附加核对时将 `SCHEMA_DIR` 设为已有官方稳定版导出目录。

```sh
python3 -B -m unittest discover -v -s tests
CODEX_CTL_SCHEMA_DIR="$SCHEMA_DIR" python3 -B -m unittest discover -v -s tests -p "test_schema_contract.py"
python3 -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py
```

打包验证使用预装构建后端的临时虚拟环境。在源码目录执行 `python -m pip install --no-index --no-build-isolation --no-deps .`，离开源码目录检查 `codex-ctl --version`、`codex-ctl --help` 和 `python -B -m codex_ctl --version`。

- CI 覆盖 Python 3.11、3.12 和 3.13。保留真实信号、超时竞态、并发请求、EOF、非交互审批、队列及软链启动回归。验证后移除本次生成的缓存与构建目录。
- `pyproject.toml`、`__version__`、初始化握手和更新记录须保持一致。配套 Skill 保留显式调用策略。
- 只在用户明确授权时初始化版本库、提交、创建远端、推送、发布、安装全局入口或切换本机配置。
