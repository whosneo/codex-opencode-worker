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
