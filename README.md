# Codex OpenCode Worker · Go V2

让 Codex 将执行工作交给当前主机的 OpenCode Go，取回摘要和用量。基于 [ccycv/codex-opencode-worker](https://github.com/ccycv/codex-opencode-worker) 的 Python 分支，保留 MIT 许可。当前入口为 `scripts/worker.py`。

## 安装与验证

需要 Python 3.9+、Codex CLI 和已登录 Go 的 OpenCode 2.5.1。macOS 使用 /Applications/OpenCode.app 内置 CLI，Linux 使用 ~/.opencode/bin/opencode。每台主机独立安装。

```sh
git clone https://github.com/whosneo/codex-opencode-worker.git ~/Projects/codex-opencode-worker
cd ~/Projects/codex-opencode-worker
sh install.sh
python3 -B -m unittest discover -s scripts
python3 -B scripts/smoke.py
python3 -B scripts/check.py
```

安装脚本注册全局 MCP 和技能链接。已有同名配置不会自动覆盖。打开新的 Codex 会话，要求使用 OpenCode 委派工作。带 `--live` 的 smoke 验证会调用 Go，在临时目录写文件并续接会话。

## 调度流程

| 工具 | 参数和行为 |
|---|---|
| models | 查询主机可见的 Go Flash 和 Pro |
| delegate | 传绝对路径 cwd、任务 task，返回任务 id 和实际选择的模型。model 默认 auto，支持 flash 或 pro |
| result | 传 id 和可选 wait（0 至 25 秒）。running 时继续查询。最终返回最多 1500 字符回答、session、工具次数和 Token 明细 |
| cancel | 传 id 请求停止本任务的 CLI 进程组，随后用 result 确认终态。已写文件不会回滚，需另核实共享服务中是否有残留执行 |
| usage | 按模型统计本机任务，支持 day（本机起始日期 YYYY-MM-DD）和 cwd（绝对路径）交集过滤。只统计同时具备元数据和有效结果及用量字段的记录，不推算账单 |

例如让 Codex 在当前项目用 Flash 补测试，验收后用同一 session 纠正失败用例，最后查今天该项目的用量。自动模式按中英文关键词判定，架构、并发、复杂排错倾向 Pro，其余用 Flash。显式模型优先。

重试前检查工作目录和运行状态。用 delegate 传原 cwd、新 task 和 retry（上次失败任务 id）。接受 failed、timeout、interrupted。普通失败有 session 时续接，超时和中断另开会话。auto 对连续两次失败的重试链升级到 Pro，已用 Pro 则保持。不会自动重放写操作。retry 和 session 互斥。

## 运行边界

每个真实目录同时允许一项工作，冲突返回 busy。单次 CLI 限时 30 分钟。工作目录不提供安全隔离。只委派获准交给 Go 的内容。主模型限制在 opencode-go/deepseek-v4.1-flash 和 opencode-go/deepseek-v4-pro。服务商超额扣费和 OpenCode 内部行为仍受各自配置控制。

任务文件保存在 ~/.local/state/opencode-worker-v2/ 下。events 可能包含代码和命令结果，默认保留，清理会影响统计。取消或超时后核实实际修改再继续。卸载时运行 `codex mcp remove opencode-worker` 并移除安装脚本创建的技能链接。
