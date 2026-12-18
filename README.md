# Codex OpenCode Worker · Go V2

基于 ccycv/codex-opencode-worker b0812cd 的本地分支。Python 3.9+ 标准库，OpenCode 2.5.1。当前入口为 scripts/worker.py。上游 Node 版本仅留作参考。

在每台机器将本目录置于 ~/Projects/codex-opencode-worker，运行 sh install.sh 注册 MCP 及技能。用 python3 scripts/smoke.py 检查协议，追加 --live 会使用 Go Flash 执行临时写入并续接会话。python3 scripts/test_summary.py 运行离线测试。

在目标主机的 Codex 新会话中使用 $opencode-worker。调用 models 查询两种 Go 模型，delegate 指定 cwd、task、model（flash 或 pro），result 按 id 等待。续接用 delegate 传 session。每个目录仅允许一个活动任务。只限制主模型，Go 超额扣费及 OpenCode 内部行为由其自身配置控制。没有启用 --auto。工作目录不是安全沙箱，仅委派已授权内容。

本机任务存于 ~/.local/state/opencode-worker-v2/<id>/，events 可能包含源代码及命令结果，默认保留，按需清理。单次 CLI 最长等待 30 分钟，超时后需核实后台服务状态。远程机器各用自己的配置、凭据与文件。本版本未自动合并补丁。

卸载时先执行 codex mcp remove opencode-worker，再移除 ~/.agents/skills/opencode-worker 符号链接。
