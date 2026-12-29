# codex-ctl 开发契约

本项目通过官方 Codex CLI 的 app-server JSON-RPC 管理本地会话。源码启动器、Python 模块和安装后的命令行入口共用 `codex_ctl.cli:main`。所有公共帮助、诊断和进度日志使用英文。双语 README 同步描述可见行为。

## 边界

- 支持 Python 3.11 及以上版本。运行时和测试只用标准库。`setuptools` 仅用作 PEP 517 构建后端。模型调用、认证、配置和会话存储由用户安装的 Codex CLI 负责。
- `config.py` 集中处理环境变量。未指定模型及思考强度时交给 Codex 继承。`start` 默认使用当前目录，`send` 和 `queue` 仅在显式指定 `-C` 时改变会话目录。
- `rpc.py` 管理进程、请求和双向消息分派。EOF 必须唤醒所有等待者。`tracker.py` 用同一把锁保护回合状态。`runner.py` 处理等待、中断和本地 rollout。`cli.py` 负责参数、命令调度、输出和退出码。
- 正常结束优先输出最终答复，异常时保留更完整的分段文本。stdout 用于结果，进度写入 stderr。禁止因关闭进度、流式输出或已有部分文本而吞掉失败原因。禁止在本地 stdio 回合中使用 `--no-wait`。
- 公共仓只使用合成测试数据与通用示例。禁止写入个人目录、内网地址、私有服务标识、实际模型配置、凭据、会话记录、生产日志和机器专属脚本。发布前扫描全部文件和隐藏目录，私有值检查清单留在仓库外。

## 协议对齐

- 最低目标为 Codex CLI 0.177。协议仍处于实验阶段。变更字段时用 `codex app-server generate-json-schema --experimental --out build/schema` 离线核对本机官方 Schema，检查必填项、枚举、事件顺序和多版本兼容。
- 按请求方法分别拒绝新旧审批、权限请求及 MCP 交互。未知方法返回 JSON-RPC 错误。禁止自动批准或等待终端输入。检查通知参数顶层的 `willRetry`，成功回合不得携带过期错误。
- 修改协议时同步更新 `tests/fake_app_server.py` 和行为测试。测试必须启动真实伪服务器子进程，禁止调用外部模型或访问真实用户会话。单独进行真实只读冒烟需要明确授权。

## 验证与发布

在项目根目录执行离线门禁。打包验证使用预装构建后端的临时虚拟环境，并在源码目录之外检查安装入口。

```sh
python -B -m unittest discover -v -s tests
python -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py
python -m pip install --no-index --no-build-isolation --no-deps .
codex-ctl --version
codex-ctl --help
```

- CI 覆盖 Python 3.11、3.12 和 3.13。保留真实信号、超时、并发请求、EOF、非交互审批、队列和软链启动回归。验证后移除本次生成的缓存与构建目录。
- `pyproject.toml`、`__version__`、初始化握手和更新记录须保持一致。维护双语文档与配套 Skill，保留显式调用策略。
- 只在用户明确授权时初始化版本库、提交、创建远端、推送、发布、安装全局入口或切换本机配置。
