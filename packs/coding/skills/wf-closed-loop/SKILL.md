---
name: wf-closed-loop
description: "自治闭环交付：在已启用 autonomy.mode=closed-loop 的 Work 中执行静默闭环交付，事前冻结量化指标、独立盲审、受控快进合入目标分支并出具极简验收单。"
---

# 黑盒闭环交付（`wf-closed-loop`）

仅在 Owner 显式授权 `autonomy.mode == "closed-loop"` 的工作空间按需加载；未达标、越界或触及熔断上限时立即停机记账，绝不猜测放行。

## 1. 前置核验与事前冻结指标
- 运行 `./wf context` 核验 `autonomy.mode == "closed-loop"` 且 `target_branch` 非空、不等于 `defaultBranch`；不满足则禁止走闭环。
- 先只读调研收敛改动方向，建 `delivery` Task（`./wf task create`）时将「目标指标、基线值、验收夹具/命令与最小达标条件」写死进事前 `acceptance`。
- 需求无法客观量化或边界不清时立即停机，执行 `./wf retro run-log --outcome stopped --reason ambiguous_goal`。

## 2. 静默执行、门禁与防放水盲审
- 按 `wf-develop` 在独立 worktree 编码（`light` 与 `standard` 任务均可自主拆解并落地到隔离 `target_branch`，免人工 `plan confirm`）；提交后执行 `./wf gate run <alias> <tree>`（`standard` 须完整门禁，禁 `--unit-only`）并派发满额独立只读盲审（`./wf context --task <ID> --view review --tree <tree>`）；按 `wf-code-review` 回收结论并由发起方串行执行 `./wf task advance <ID> --rev <REV> --tree <tree> --review pass|blocked --reviewer <会话ID> --review-of <binding_id>` 登记，确认 `review_target.ready == true` 后再进入后续 `gate land`。
- 盲审同步核验测试与验收夹具未被作者放水；若命中 `protected_paths`、触发 `production_observation` 线上观测或环境不可用，立即停机并记录对应 `--reason`（`protected_path` / `risk_escalation` / `env_unavailable` / `gate_fail`）。
- 严格遵守 `code_review.max_rework_rounds` 熔断上限；达上限立即停机，记录 `./wf retro run-log --outcome stopped --reason rework_limit`。
- 多任务 DAG 领单：通过 `./wf dashboard`（`dag.ready_tasks`）或 `./wf task list --ready` 仅领取上游均已 `done` 的就绪任务，严禁对未解锁下游抢跑创建工作树或跑门禁。
- 依赖护栏与急刹升级：`closed-loop` 禁止自动解除非 `cancelled` 上游依赖；每轮核对 `dashboard.dag.escalation_needed`（或方案 `dag_summary.escalation_needed`），为 `true` 时立即冻结下游并向 Owner 汇报 `stalled_tasks` 停机拍板。

## 3. 效果判定与受控落分支
- 功能正确性与效果收益分开判定：若实测持平、缺数或未达事前最小达标条件，**严禁合入**，保留分支与实验结论，执行 `./wf retro run-log --outcome stopped --reason effect_not_met`。
- 门禁、盲审与量化指标全部达标时，调用 `./wf gate land <alias> <tree>` 原子快进合入 `target_branch`（若远端漂移被拒则记录 `--reason non_ff` 停机）。
- 合入成功后执行 `./wf retro run-log --outcome merged --reason none`，先完成 Task（`./wf task complete`），再按 `wf-cleanup` 核验并清理已合入工作树（`./wf worktree remove`）。

## 4. 极简黑盒验收单
- 全过程不向 Owner 播报中间流水账；仅在终态交付 **1 张极简验收结果单**：
  - **达成结论**：已合入目标分支或停机状态（1 行）；
  - **改动摘要**：核心变更说明（≤ 3 行）；
  - **量化对比**：事前基线 vs 事后实测数字与验收命令；
  - **验收入口**：目标分支指针/提交 SHA，或停机时的 1 条明确原因与保留现场指针。
