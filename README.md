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
| delegate | 传绝对路径 cwd、任务 task，返回任务 id 和实际选择的模型。model 默认 auto 且始终使用 Flash，显式 pro 兼容；可选 delivery（完整交付模式）、verify（argv 数组）、verify_timeout（秒，默认 120，最大 600）和 max_repairs（整数 0 至 2，默认 0） |
| result | 传 id 和可选 wait（0 至 25 秒）。running 时继续查询。最终返回最多 1500 字符回答、session、工具次数、Token 明细、model_status 和可选 verification 证据 |
| collect | 传 1 至 16 项 jobs（每项 id 和可选 host）、可选 wait（0 至 25 秒）与 known（上次 states）。返回紧凑状态、交付摘要和 states，known 匹配的未变化项不重复返回 |
| cancel | 传 id 请求停止本任务的 CLI 进程组，随后用 result 确认终态。已写文件不会回滚，需另核实共享服务中是否有残留执行 |
| usage | 按模型统计本机任务，支持 day（本机起始日期 YYYY-MM-DD）和 cwd（绝对路径）交集过滤。只统计同时具备元数据和有效结果及用量字段的记录，不推算账单 |

例如让 Codex 在当前项目用 Flash 补测试，验收后用同一 session 纠正失败用例，最后查今天该项目的用量。auto 始终选择 Flash，不再按任务关键词或重试次数自动升级；需要 Pro 时显式传 `model: "pro"`。

重试前检查工作目录和运行状态。用 delegate 传原 cwd、新 task 和 retry（上次失败任务 id）。接受 failed、timeout、interrupted。普通失败有 session 时续接，超时和中断另开会话。auto 重试仍用 Flash，不自动升级；显式传 `model: "pro"` 才使用 Pro。不会自动重放写操作。retry 和 session 互斥。

## 运行边界

每个真实目录同时允许一项工作，冲突返回 busy。单次 CLI 限时 30 分钟。工作目录不提供安全隔离。摘要、补丁和提示不保证脱敏；只委派获准交给 Go 的内容，勿传敏感数据。主模型限制在 opencode-go/deepseek-v4.1-flash 和 opencode-go/deepseek-v4-pro。服务商超额扣费和 OpenCode 内部行为仍受各自配置控制。

任务文件保存在 ~/.local/state/opencode-worker-v2/ 下。events 可能包含代码和命令结果，默认保留，清理会影响统计。取消或超时后核实实际修改再继续。卸载时运行 `codex mcp remove opencode-worker` 并移除安装脚本创建的技能链接。

## 0.4 版的隔离、调度和 SDK

默认使用本机 CLI。可选的 SDK 后端使用 Node.js 22+ 和锁定版本的官方 `@opencode/client`。在仓库根目录运行 `npm ci --ignore-scripts`，确保 OpenCode 共享服务已启动，委派时传 `backend: "sdk"`。SDK 不可用时返回错误，不自动换渠道。用 `python3 -B scripts/smoke.py --live --sdk` 验证。CLI 仍只需要 Python 标准库。

主机配置位于各自的 `~/.config/opencode-worker/settings.json`。例如调度端可以写入 `{"hosts":"build-a,build-b"}`，执行端可设置 `node` 为 Node 可执行文件绝对路径。环境变量 OPENCODE_WORKER_HOSTS、OPENCODE_WORKER_NODE 优先。重开 MCP 服务使配置生效。远端需要已信任、免交互的 SSH 连接和同版本项目，默认不允许远程调度。

1. 调用 `hosts` 查看目标。在 `models`、`delegate`、`result`、`cancel`、`usage` 和 `review` 中使用同一个 host。路径、状态、凭据、补丁及用量都属于目标主机。SSH 异常后先核实是否已启动，避免重复委派。
2. 单任务传 `isolate: true`，或用 `parallel` 传入一至四项 tasks。每项提供 cwd 和 task，可选 host、model、backend 及 delegate 的 delivery、verify、verify_timeout、max_repairs、sync 参数。并行提交按输入顺序返回句柄或错误，强制隔离，不接受 session 和 retry。每个 Git 根目录需要已有提交且受跟踪文件干净。基于 HEAD 创建独立工作树，原目录未跟踪文件不会复制。隔离工作树不是权限或安全沙箱。
3. 对每个句柄轮询 result。完成后用 `review` 传 id 查看变更，按 next 继续传 offset（字节）。摘要可能涉及源代码。核对所有变化和测试结果后，才可在同一主机显式传入 apply_sha256 应用该补丁。若补丁已变、原 HEAD 不符或原目录受跟踪文件有改动，将拒绝应用。此操作不提交。多份补丁需分别审查和处理冲突，可在返回的工作树中自行整合。
4. 隔离任务保留工作树，位于 `~/.codex/worktrees/<任务ID>/<项目名>`。失败后直接检查工作树，需要继续时可对该路径发起普通任务。完成审查并妥善保存修改后用 git worktree remove 清理，避免强制删除。任务记录不会因此删除。

## 从本机分发源码并汇总补丁（0.5）

在调度端调用 `parallel`，每项指定 `sync: true` 和 SSH 白名单中的目标。此时 cwd 指向**调度端**的 Git 根目录。也可在单个 `delegate` 中使用。省略 sync 时仍使用目标机路径。

```json
{"tasks":[
  {"host":"build-a","cwd":"/path/to/project","sync":true,"task":"补充解析器测试"},
  {"host":"build-b","cwd":"/path/to/project","sync":true,"task":"更新使用文档"}
]}
```

- 只在受信任的主机之间使用。每项自动同步干净 HEAD 的文件树，包括已提交的敏感文件。不会发送旧提交、未跟踪文件、本机 Git 配置或依赖缓存。子模块不支持，LFS 仅传 Git 中的指针。单次 pack 和单份返回补丁各限 32 MiB。分发前确认所有文件可交给目标主机和 Go。
- 远端在 `~/.local/state/opencode-worker-v2/sources` 下新建独立仓库，创建临时根提交，再使用隔离工作树。返回的 source_base 是调度端 HEAD。首次完整传输，独立快照不持续跟踪本机变化。记录保留供排查，副本受下文清理规则约束，审查完成并保存成果后再清理对应工作树及副本。
- 用各自的 host 和 id 查询 result。全部 completed 后在调度端调用 `gather`，例如 `{"ids":["任务ID一","任务ID二"]}`。一次选择同一目录和提交的 1 至 4 个同步任务，按顺序在临时索引试合并。冲突时分别查看单项，调整后重新汇总。普通 review 仍针对执行端；gather 的筛选、分页、审查和应用模式见 0.11。
- 审查与应用见 0.11；两者都需要联网访问各执行端，请先检查新增文件、二进制文件及可执行脚本。

## 增量同步（0.6）

继续使用 `sync: true`。首次按目标主机和本机项目路径记录树摘要。后续仅传当前树相对上次树新增的 Git 对象，包括修改后的完整文件对象。删除和重命名由新树表示。同一提交也会返回独立的工作树。缓存只用于减少网络传输，不同源码树仍需重建快照。0.7 起按下述规则回收历史副本。

任务句柄的 `sync_mode` 为 full、incremental、fallback 或 resume，`pack_bytes` 统计本次发送的原始 Git 包字节数，含回退重发，不含 Base64 和 SSH 开销。本机缺少上次树时直接全量。远端在启动任务前明确报告缓存失效时最多回退一次，SSH 异常不重放。32 MiB 限制按每个网络包计算，回退时全量包也受此限制。

## 快照复用和回收（0.7）

同步到同一主机时，如果上次快照的 Git 树与本次一致且完整、干净，执行端直接复用仓库，每个任务仍创建独立工作树。句柄的 snapshot_reused 表示是否复用。工作树共享 Git 对象和引用，只委派给可信任务。请勿在任务中提交或操作其他工作树。

执行端在同步时检查回收周期，正常情况下两次扫描至少间隔 24 小时。cleanup 返回本轮移除的工作树、快照数量，未扫描时为 null。只处理有任务记录的同步副本，普通仓库和任务日志不在范围内。

- 成功结束至少 7 天才考虑用 Git 非强制移除干净工作树。未完成、失败、有改动、未跟踪或忽略文件、额外提交等情况保留。即使 gather 已应用，只要远端仍有改动也保留。需要长期保留的工作树可使用 git worktree lock。
- 至少 28 天且已无关联工作树、没有缓存指针引用、通过独立仓库检查的旧快照才可回收。每个项目的最新缓存保留。没有新同步时不会触发清理。不要在快照内另存资料。

## 自动归档会话（0.8）

CLI 和 SDK 任务成功完成后，worker 自动归档本工具新建的 OpenCode 会话。续接这类会话时先恢复，成功后再次归档。任务记录保存 archive_owned 用于确认归属。用户指定的已有会话及升级前缺少归属记录的会话保留原状态。失败、中断任务保留以便排查。

归档通过官方客户端执行，需要 Node.js 22+ 和项目锁定的 @opencode/client。缺少依赖或服务异常会在结果 archive 字段返回失败，已完成的开发结果仍保留。恢复失败会停止续接并返回失败，避免在状态不明确时继续执行。归档与源码补丁审查独立，工作树继续遵守原有保留规则。

用 python3 -B scripts/smoke.py --live --archive 验证 CLI 的创建、归档、恢复和续接，用 --sdk 追加验证 SDK。真实测试会使用 Go 额度。

## 完整交付、独立验证和集中收取（0.9）

- `delivery: true` 只给 OpenCode 注入明确的完整交付要求：自行实现、运行测试、修复失败、自审并给出简短交付报告；不创建自主代理，不自动授权，不自动提交、合并或推送。`parallel` 每项任务和 `sync` 远程任务保留该参数。
- `verify` 是调用方提供的 argv 数组，按 `shell=False` 执行，cwd 为任务实际项目目录（隔离任务为工作树），不会在模型进程内运行。默认超时 120 秒、最大 600 秒。默认丢弃标准输出和错误输出，仅记录状态、退出码、耗时和启动错误。命令参数会保存到任务元数据，请勿传入凭据。证据保存在任务目录 `verification` 并放入 result 的 `verification`，不复制原始事件、推理内容、环境变量或凭据。验证命令本身属于调用方授权的项目任务。
- 模型状态、验证结果和人工审查分开：result 的 `model_status` 表示模型执行结果，`verification.status` 为 passed、failed、timeout、cancelled 或 skipped。验证未通过、超时或取消时任务不会标为 completed；取消或超时终止整个验证进程组。只有模型成功且验证通过（或未要求验证）才归档会话。旧调用不传新增参数时行为兼容。
- `collect` 复用 result 查询并可混合 local 与白名单 SSH，按任务并行查询，单次等待有界（wait 0 至 25 秒）。每项包含 `state`、`model_completed`、`verified`、`review`、`verification`、`summary`、`error`、`session`、`model` 和可用时 `tokens`：`state` 区分 running、awaiting_review、verification_passed、verification_failed、verification_timeout、verification_cancelled 及模型失败状态；`verified: true` 只表示验证通过，`review: "pending"` 表示仍需人工审查，应用补丁前照常使用 review 或 gather。传上次返回的 `states` 作为 `known` 时只返回变化项。MCP 不支持主动唤醒，collect 只做有界等待和变化检测，需低频再次调用。

## 有限自动修复与同步续做（0.11）

- `delegate` 和 `parallel` 每项支持 `max_repairs`（整数 0 至 2，默认 0）。仅当调用方明确提供可重复执行的 `verify`，且工具自有会话正常结束、验证以非零状态退出时，才在会话内有限续做修复，最多 `max_repairs` 次。超时或异常不重放，仅在允许修复的轮次临时截取最多 16 KiB 输出，脱敏后最多将 2000 字符发送给原会话。脱敏不能保证识别全部敏感信息；不要对不可重复执行的验证启用自动修复。
- 同步任务续做时调用 `delegate`，传 `sync: true`、原 `host`、原本机 `cwd` 和 `resume`（原任务 id），在尚未清理的隔离工作树中继续。不能传 `session` 或 `retry`；续做返回新任务 id（`sync_mode` 为 resume，`pack_bytes` 为 0），原 id 不能再用于 `gather`，后续须使用新 id。工作树被清理后无法续做。

## 摘要审查与独立复核（0.11）

- `gather` 的 `mode` 支持 `summary`、`files`、`diff`（默认）和 `apply`。先取 `summary` 查看路径、风险和统计（首次拉取还返回各任务的 `verified`，只反映执行时的验证）。用 `mode: "files"` 查看文件和片段索引，再以 `mode: "diff"` 配合 `files` 精确路径和零基 `hunks: [{path, index}]` 复核关键文件，需要时按 `next` 分页读完差异；同组再次调用传上次返回的 `cache_sha256` 读取历史副本（有效期 24 小时，最多 32 项、64 MiB，可能提前淘汰）。需要最新内容时省略缓存标识。`mode: "apply"` 必须传绑定完整摘要的 `apply_sha256`，并重新拉取全部补丁核对；摘要变化、本机 HEAD 变化或受跟踪文件不干净时拒绝应用，应用只写工作目录，不暂存、不提交、不自动合并。
- 需要独立审查完整差异时，用 `gather` 仅传 `ids`、`reviewer` 和此前摘要 `review_sha256`；`reviewer` 为本机 `local` 或白名单中未参与本轮开发任务的 SSH 主机。它在隔离工作树中启动独立 Flash 任务，返回新任务句柄和 `review_sha256`；用 `result` 或 `collect` 查看结果，由人决定是否应用或合并。隔离工作树中的只读提示不是安全沙箱；补丁变化后 `review_sha256` 不匹配，须重新审查。

## 隔离集成验证（0.12）

1. 在调度端用 `gather` 的 `summary` 模式取得合并补丁的 `sha256`。有冲突时先处理冲突，不会改动原项目。
2. 调用 `integrate`，例如 `{"ids":["任务一","任务二"],"sha256":"完整补丁摘要","verify":["python3","-B","-m","unittest","discover","-s","scripts"]}`。工具重新拉取并核对来源，在本机干净 HEAD 的独立工作树内应用补丁，返回本机任务句柄。未跟踪的依赖和缓存不会复制过去。测试能够以当前用户权限执行代码，先审查来源和测试命令。
3. 使用 `collect` 或 `result` 等待验证。默认不调用模型。可选 `verify_timeout` 和 `max_repairs` 沿用委派限制，允许修复时仅在验证正常退出且返回非零后启动 Flash。命令必须可以安全重复执行。
4. 用 `review` 查看集成任务的最终差异，特别检查修复产生的变化。只有验证通过、差异已审查并与 `verified_sha256` 一致时，才用 `integrate` 传 `{"id":"集成任务ID","apply_sha256":"已验收的最终摘要"}`。应用前再次检查远端来源、本机基线和最终补丁，只修改工作目录，不暂存、不提交。原 `gather` 仍只处理远端原始成果。

### 登记已保存的远端成果

仅在获准回收且已将完整原始补丁保存为本机提交后，调用 `gather` 传 `ids`、`saved_commit`（本机历史中的完整提交号）和 `saved_sha256`（原始合并补丁摘要）。工具重新拉取差异，要求从原基线应用补丁得到的整棵 Git 树与该提交完全一致。若集成修复或其他修改使两者不同，则不登记。多机登记可能部分完成，可重新核对后再登记。

登记不会立即删除文件。至少再保留七天，后续同步触发清理时重新检查工作树和摘要。续做、内容变化、额外提交、暂存或忽略文件等都会阻止按该登记回收。符合条件时只反向应用已保存的补丁，随后仍需通过原有干净检查，使用 Git 非强制移除工作树。未登记的开发成果继续保留。

## 任务历史与开销（0.13）

`jobs` 默认查本机，传 `host` 指定 SSH 主机，或传 `host: "all"` 并行查询本机和所有已配置主机。按主机返回独立的分页和统计，一台不可用不影响其他主机；切勿将查询失败视为零任务。

- 查某个本机项目的跨机任务，用 `{"host":"all","project":"/path/to/project","limit":5}`。本机按项目目录过滤，远端按调度端持有的同步记录过滤。未同步的远端任务可单独指定主机及执行端的绝对路径 `cwd`。不要混用 `project` 和 `cwd`。
- 查待检查工作树，用 `{"host":"all","pending":true}`。工作树存在不代表修改尚未合并。请结合 `review`、`gather` 和提交记录确认，查询不会自动应用、重试或回收。
- 查归档失败，用 `{"host":"all","archive_failed":true}`。也可按任务 `status` 和执行端本地日期 `day`（YYYY-MM-DD）过滤。用 `limit`（默认 20，最多 100）和 `offset` 分页，统计基于筛选后的全部任务。查下一页时建议仅指定对应主机。
- 恢复前先检查部分写入及任务是否仍在执行。普通本机隔离任务用 `delegate` 传原 `cwd`、`resume` 和新的 `task`。跨机同步任务还需原 `host` 和 `sync: true`，非隔离失败任务使用 `retry`。不自动重放原任务。独立审查和集成任务需要重新发起相应流程。

`usage` 保留按模型统计 Token 的原接口。传 `{"mcp":true}` 查询本机当天各工具的调用次数、错误次数、JSON-RPC 响应字节数（含换行）及 `gather`、`review` 返回的差异正文 UTF-8 字节数。可指定 `day` 或 `host`，不支持按项目拆分。统计按接收 MCP 请求的服务计数，内部 SSH 转发不重复计数。当前查询本身在响应后才计入；仅从升级后开始记录，保留 30 天。计数文件不保存请求或响应正文。这些指标不等于 Codex 额度或账单。

## 部署维护

使用 `scripts/deploy.py` 预览和更新现有部署。主机来自已有的 `hosts` 配置，也支持 `local`。默认只输出计划，显式传 `--apply` 后先检查所有目标，再逐机更新并验证。

```sh
# BASE_COMMIT 是目标当前已部署版本对应的本地提交
python3 -B scripts/deploy.py --host "$HOST_A" --host "$HOST_B" --base "$BASE_COMMIT"
python3 -B scripts/deploy.py --host "$HOST_A" --host "$HOST_B" --base "$BASE_COMMIT" --apply
# 验收尚未提交的源码，目标基线默认为 HEAD
python3 -B scripts/deploy.py --host "$HOST_A" --working-tree --apply
```

`--source` 默认当前脚本所在仓库，`--target` 默认 `~/Projects/codex-opencode-worker`，目标目录必须已存在。源码默认取干净仓库的 HEAD，`--base` 只指定目标的旧版本。`--working-tree` 显式选择当前文件，包含非 ignored 的未跟踪文件，跳过部分常见日志和凭据文件名。文件名过滤无法识别所有敏感内容，部署前应检查这些文件，运行期间暂停源码编辑。

工具核对目标文件内容与 Git 可执行位，发现不符合基线或新版本的改动时停止。更新现有文件保留其读写权限，例如 `0600` 不会被放宽为 `0644`；回滚恢复原始权限。更新前保存备份，仅替换或删除源码清单覆盖的文件，保留无关文件、依赖、配置和 Git 元数据。验证失败时恢复当前主机本次触及的文件并保留备份，此前已成功的主机保持更新后的版本。备份不自动清理。若回滚时发现用户新改动，会保留该改动并报告 `rolled_back: false`；请求超时则目标结果不确定，应先检查目标与备份再决定是否重试。

`--verify` 可重复传 JSON 参数数组，例如 `--verify '["python3","-B","scripts/smoke.py"]'`。默认运行该 smoke 检查，验证命令应经过审阅且可重复执行。返回结果包含验证退出状态，不包含原始日志。

源码仅支持普通文件，大小上限 32 MiB，并拒绝大小写或 Unicode 规范化后冲突的路径。验证命令最多 16 条，每条最多 120 秒。工具不安装依赖，也不重启已有 MCP 进程。更新依赖时需另行安装，已有 stdio MCP 进程重启后加载新版本。部署期间暂停新任务提交，避免与运行中的任务或文件修改冲突。
