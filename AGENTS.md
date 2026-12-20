# 仓库协作指南

## 代码边界

- 运行目标为 macOS 和 Linux，Python 3.9 以上，仅使用标准库。保留 OpenCode 2.5.1 兼容性。上游的 `scripts/opencode-worker-mcp.js` 是参考实现，实际入口为 `scripts/worker.py`。
- `worker.py` 处理 stdio MCP、任务目录、互斥和重试。修改工具名或参数时同步检查 `scripts/check.py`、`scripts/smoke.py`、`skills/opencode-worker/SKILL.md` 和 README。stdout 只写逐行 JSON-RPC。
- `policy.py` 处理路由和统计，`lifecycle.py` 管理进程，`summary.py` 提取事件。保留两个 Go 主模型白名单，显式选择优先。不要开启自动授权，不要将原始事件、推理文本、环境变量或凭据返回给调用方。
- 启动 CLI 时用参数数组与子进程 cwd。OpenCode 2.5.1 的 run 不支持 --dir。按真实工作目录加锁。取消仅针对该任务新建的进程组，禁止按磁盘上历史 PID 杀进程。

## 开发与验收

优先把相互独立的模块和测试交给 OpenCode，明确文件范围和验收条件。维护调度器时使用已验证的版本启动任务，避免自调用。Codex 审阅修改并独立复测。失败后先检查部分写入，再决定是否续做。

在仓库根目录运行以下命令。

```sh
python3 -B -m unittest discover -s scripts
git diff --check
python3 -B scripts/smoke.py
python3 -B scripts/check.py
```

单元测试必须离线，使用临时目录、假进程或 mock，不读写真实项目和凭据。smoke 需要已配置 OpenCode，check 需要本机 Codex 已注册此服务。仅在获准消耗 Go 额度时运行 `python3 -B scripts/smoke.py --live`，它会在临时目录实际写文件、续接会话。任务状态保存在用户目录，禁止提交日志和部署主机信息。

## 提交与交付

提交格式为 `类型(范围): 中文摘要`，例如 `feat(worker): 增加任务取消接口`。保持上游许可和归属。发布前检查目标远端和提交范围。部署时核对目标现有版本、保留回滚副本并逐机验证。仓库不保存 SSH 别名、绝对私有路径和访问令牌。

## 第三阶段模块

- Python 核心保持标准库兼容。可选的 scripts/sdk.mjs 通过官方 Promise 客户端连接本地共享服务，版本由 package-lock.json 固定。禁止把认证头、会话原文或服务注册文件输出到日志。调整 SDK 时独立验证 CLI 和 SDK 路径。
- control.py 连接批量提交、SSH 和变更审查。remote.py 使用白名单与固定 SSH 命令，任务经 stdin JSON 传递。禁止远端递归转发。batch.py 只并发提交，不能等待整批模型完成才返回。
- isolate.py 以 HEAD 创建 detached 工作树。测试 Git 行为只用临时仓库。保持审查和应用分离，应用前重新计算摘要。不得自动提交、合并或强制清理用户工作树。

SDK 离线测试使用 `node --test scripts/test_sdk.mjs`。实测切换模型或续接前应确认目标目录和服务返回的 providerID、模型 ID 一致。

## 跨机源码同步

sync_jobs.py 保存调度端任务关联，transfer.py 仅传 Git 树，merge.py 用临时索引汇总。保持 sync 显式启用，内部 RPC 不对 MCP 开放。测试需覆盖历史及未跟踪文件排除、冲突无写入、摘要变化拒绝应用。跨机实测使用临时仓库和无敏感信息的样例。

同步快照复用和回收须在同一执行端调度锁内进行。只对临时仓库模拟过期，覆盖未合并改动、失败任务和缓存引用保护，禁止强制移除工作树。

## 低开销协作与验收

默认用 Flash 完成调查、实现、自测和修复，明确各任务的文件范围和验收命令。优先使用 delivery、verify 和 collect，按需读取结果。仅对可重复执行的测试显式启用有限自动修复。不要把敏感数据放入任务或命令参数。

跨机成果先看 gather 摘要，再按文件复核关键逻辑、测试与风险项。大型改动可交给另一主机的全新 Flash 会话独立审查，确保完整差异得到覆盖。审查仅对对应摘要有效，修改后重新验收。应用前检查本地基线，应用后独立复测。不得根据成功状态、测试通过或自动审查单独判定可合并。

## 部署维护

- `scripts/deploy.py` 是独立维护 CLI，复用现有主机配置。`scripts/deploy_target.py` 以 stdin/stdout JSON 接收部署请求，只依赖标准库，方便经 SSH 启动。具体用法见 README 的部署维护部分。
- 部署先核对旧版本和目标改动，再备份、更新和验证。失败恢复当前目标本次触及的文件，保留备份与无关文件。不得清理任务、工作树或快照。
- 部署单元测试只使用临时目录和假进程，覆盖无写入计划、漂移拒绝、受控删除和验证失败回滚。真实部署按用户授权执行。
