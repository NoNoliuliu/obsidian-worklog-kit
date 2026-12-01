# 操作流程

## 1. 查询项目背景

先运行 `brief` 获取近期项目、其他进行中项目、等待/阻塞任务；需要完整清单时用 `projects --compact --sort-by last_activity`。再按项目名运行 `context --project "项目名"`（默认精简并有字符上限，自动附带本项目避坑摘要 `pitfalls` 及超额计数 `pitfalls_more`，以及同 `work_category` 或名称/别名同系列项目的 `related_pitfalls`（最多 3 条，带来源 `project`，超预算时最先删去）；`--full` 返回总览正文、完整问题和方法列表，并附带同口径 `pitfalls`、`related_pitfalls`；`brief` 为有问题卡的项目附最多 2 条 `pitfalls`；`add-project` 返回新项目的 `related_pitfalls`），按需补查 `tasks`、`search`、`graph`。重名时先区分；状态、当前进展和下一步以最新正式字段为准，缺失事实标记待确认。项目的 `latest_summary` / `next_action` 取主线（`track_type: 主线`）上发生时间最新的有效节点（无主线节点时取全部；`visibility: 只留档` 只留档节点不参与；`update-project --summary-scope 全部` 恢复旧口径），支线进展不顶掉摘要、改在 `recent_task_updates` 中显示，多任务并行时不代表当天全部变动：同一项目在时间窗内有多个任务更新时，`brief` 和 `projects --compact` 会附带 `recent_task_updates`（最多 3 条，`more_task_updates` 为其余数量），需逐条说明；问“最近有什么变动”时用只读的 `changes --since 7` 按任务列出变动。

## 2. 归档与修订

判断内容属于业务项目、单次事项、工作机制还是个人内容。核对已有项目与任务，提炼“做了什么、结果、下一步、发生日期”，再调用兼容后端的录入命令，例如 `record-intent-json`。`source` 填执行记录的 AI 工具：WorkBuddy、Claude Code、Codex、Doubao Work、Qwen Office、QoderWork、Antigravity 或 DeepSeek Harness；“豆包”“千问办公”“DSH”等简称会自动归一，其他名称会被拒绝。写前预检命中时返回 `needs_confirmation` 且不写入：说明 `findings`，经用户确认后加 `acknowledged_flags` 重提。范围不确定时先 `--dry-run`。更正历史使用 `revise-node-json` 和当前哈希，保留原文；修订只改节点，不改任务/项目状态（显式传 `task_status` 才改），已完成项目不会被自动改回进行中。只记录不冒头（不进项目摘要、周报和近期进展，但保留记录）时写 `muted: true` 和 `mute_reason`，或修订时在 `changes` 中设置；同一口径需记入两个项目时各写一条，`idempotency_key` 用相同前缀加项目后缀；刚写错的记录用 `undo --node-id … --reason …`（或 `--last`，同一时间多条时须改用 `--node-id`）。写后复查受影响任务、项目总览及视图；出现警告时先查原因，不盲目重试。

新独立事项如无具体项目归属，先建立自己的可见条目（单次事项使用 `work_type=单次事项`、`project_mode=bounded`），不以分类同名或相近为由挂入隐藏总账；已有具体项目则续接该项目。隐藏总账可承接历史续记或用户明确指定的归属，不批量搬移历史。预检计划的 `display_in_views` 表示目标可见性；`hidden_project_target` 警告提示其记录不会出现在默认 `brief`、`projects`、`changes` 查询中。这是非阻断提示，不加入 `acknowledged_flags`，不需要重复确认；新独立事项应在写前选对可见归属。

### 一次写完

- 多条记录传 JSON 数组（最多 20 条），整批先预检、全部通过才写入；中途出错用同一 `idempotency_key` 重提。
- 项目还不存在时在记录里带 `new_project`（名称、领域、分类），随首条记录一并创建；`add-project` 的周报分组省略时按领域自动填写。
- 实写本身就会预检，不必每次先 `--dry-run`。摘要含建本地目录、整理文件夹等过程动作时会被 `process_step` 拦下确认。
- 单场培训、直播归到对应培训分类下单独建项目，不把单场筹备细节挂进资源规划类项目。

## 3. 经验复用

经验只有两个去处：本项目问题卡（`record-issue-json`，读项目时经 `pitfalls` / `related_pitfalls` 自动带出本项目与同类项目的避坑），以及跨项目正式方法（统一用 `method --action list|propose|confirm|revise|refresh-index`，`method --method-id` 读取）。读项目时 `context` 还会附 `related_methods`：本项目沉淀的方法优先，其次同类项目、再次场景相近，最多 3 条；照做前用 `method --method-id` 读全文。没有收件箱。

读取最新背景 → 按任务或症状检索历史问题与方法 → 阅读适用条件和证据 → 在本次方案中采用可用检查点 → 验证结果 → 记录新增例外或改进。命中历史经验只是线索，不证明本次根因。正式方法候选在用户批准具体版本后确认。阶段收尾可先运行只读 `retro --project "项目名" [--lane …] [--since …] [--limit 30]`，获得时间线、反馈/阻塞信号、问题卡和 propose-method-json 格式草稿。

## 4. 周报

用 `preview --start YYYY-MM-DD --end YYYY-MM-DD --raw` 获取完整候选与来源，`--draft-review` 获取已关联来源的整理稿草稿（`draft_notes` 标出需合并、改写、超长的条目，`export_ready` 表示格式可导出）。逐项核对期间事实、并行事项、计划、统计口径与遗漏；以结果语言撰写，去掉路径、内部 ID、邮件和日志。按后端要求保留来源映射与摘要指纹，再导出 Excel；复查文件、周期、行数和内容。周报只是 Vault 中已确认事实的期间呈现。需要固定排除的项目，在 `config.yaml` 的 `weekly_excluded_project_ids` 中按项目 ID 配置。

## 5. 维护与结项

`audit-integrity`、`audit-structure` 先只读检查。对修复、历史排除、项目归并、目录搬移、改名或恢复，先列出对象、计划和影响，取得批准后按后端的哈希、锁及备份流程执行。普通更新使用项目或任务更新命令。项目结项使用 `close-project`；有未完成任务或问题时先列明遗留项，并在明确批准后才带遗留结项。最后复查项目、任务、索引、视图和相关周报预览。
