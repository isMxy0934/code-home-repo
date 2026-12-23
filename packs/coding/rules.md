# Coding Pack 领域规则

> 本规则仅在 `pack == "coding"` 的工作空间自动注入（由 `./wf context` 下发）。

## 开发隔离与分支规范
- **worktree 边界**：仅在需要修改业务仓文件、运行基于改动分支的测试/本地服务或提 PR 时，通过 `./wf worktree add` 基于最新 `origin/<defaultBranch>` 建立独立 worktree（分支须符合 `./wf repo resolve <alias>` 的 `branchPolicy`）。**查库/查日志/查索引、CI/部署查询、远端数据核验、只读源码调研、方案讨论与纯排障阶段严禁建 worktree**——只读查代码直接读主仓或 `git show origin/<defaultBranch>:<path>`，排查转修复时待确认改代码再建。
- 跨仓改动按「提供方 → 消费方」拆分独立 PR 并互链；不抄写业务字段或 `.proto`，以子仓源码为唯一事实来源。
- **强删分支**：普通删除或批量清理授权均不包含 `git branch -D`。仅当 `-d` 因 squash/rebase 的非祖先关系被拒且已证实交付时，列出仓库、分支和完整 SHA 取得针对该版本的明确强删授权；执行前复核交付证据、尖端未变且无工作树占用。

## 门禁、多轮独立审查与交付
- 已配置 `testPhases` 的主力仓在提交后执行 `./wf gate run <alias> <工作树> [测试参数]`（遵循 `wf-test` 完整门禁，禁止只跑新加的 1～2 个测试类就推送；门禁优先于子仓旧文档的“不本地跑测”表述）；获准推送后用 `./wf gate push <alias> <工作树>`。
- 审查与门禁可并行或先审后测：主 Agent 先用 `./wf context --task <ID> [--tree ...]` 取 `review_target` 与剩余轮数，由独立只读 subagent 走 `--view review` 盲审，主 Agent 逐轮 `./wf task advance --review pass|blocked --reviewer <会话ID> --review-of <binding_id>` 登记。
- 任务完成后若 PR 合入或 `dev`/`sat`/`prod` 上线验收发生在后续时间点，可通过 `./wf task deliver <ID> --rev <REV>` 与 `./wf verify record --task <ID> --env dev|sat|prod` 事后追加交付事实，不改动已冻结的本地门禁凭据。
- 临时查数/排障用 `wf-investigate`，日常或发布后巡检用 `wf-inspect`，本地工作树与环境回收用 `wf-cleanup`，本地环境说明查 `./wf env show guide`。
