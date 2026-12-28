---
name: wf-finish
description: "任务交付与归档：核对交付证据并完成单任务或批量工作记录收尾（Task/Plan/Issue）并按需提醒复盘。用于「把这个任务收尾」「归档已完成的方案」。本地工作树与分支清理交由 wf-cleanup。"
---

# 任务交付与归档（`wf-finish`）

专职交付证据核验与工作记录收尾（Task、Plan、Issue）；`coding` 的本地工作树、分支与隔离环境回收交由 `wf-cleanup`。仅询问盘点时严格只读。

## 1. 确定范围，先只读

- **单任务**：通过 `./wf context --task <ID>`（或用户指定的 PR、分支、方案）定位 `pack`、关联资源、任务与交付状态；归属不明时只列候选。只要求归档方案或关闭 Issue 时，严格限于指定动作。
- **批量核对与陈旧项分诊**：用 `./wf dashboard`（重点核对 `stale` 超期项，可按需传 `--stale-days`）、未归档 Plan、Issue（若当前 Pack 启用）与关联验证摘要对照交付进度，逐项建议推进、归档或关闭；单查方案进度交给 `wf-plan`，单查 CI 交给 `wf-deploy`。
- **只问「看看 / 盘点 / 能否收尾」**：仅输出清单，不回写任何状态。

## 2. 按 Pack 核验交付证据

1. **`coding` 任务**：以各仓 `origin/<defaultBranch>` 为交付基线（除非用户指定其他交付目标）。核对 PR 来源、head SHA、base、合入提交、测试门禁、CI、部署与 `./wf verify show` 摘要；用 `git ls-remote origin refs/heads/<defaultBranch>` 或代码托管平台 CLI（如 `gh` / `glab`）核实基线。查询失败、证据过期或版本不符时标为待核实并保留；仅推送、CI 通过、PR 关闭或上游消失都不能证明已合并。
2. **非代码 Pack 任务（如 `media`）**：通过 `./wf task check <ID>` 核实已锁定的 `artifact_digest` 快照文件未被篡改（无 `artifact_changed` / `artifact_missing`）、固定版本质检 `verify` 通过、必要时已具备独立人工签收（`review_digest`）。严禁 Agent 未经明确批准代写人工签收文件。
3. 对照实际交付与方案范围：未满足交付条件、必要检查未通过或仍有阶段未交付时，不归档整个方案；主体已完仅剩尾项可建议拆出新小方案后再归档。仅在用户明确废弃时标 `dropped`，废弃不授权丢弃代码或作品文件。
4. 输出「任务 / 交付证据 / 建议动作或保留原因」，批量操作先列清单确认范围再执行；单项完成、归档或关闭须有对应授权。

## 3. 执行已授权的工作记录收尾

每项执行前复核对象与修订号，跳过已完成或不适用项：
- **任务**：运行 `./wf task check <ID> --closeout` 一次核对缺口、`diagnostics`/`next_actions`、当前 `rev`、待归档 `PLAN`/`IDEA` 与待清理分支；满足条件且获准后执行 `./wf task complete`（跨仓多 PR 支持 `--pr backend#1526 --pr admin#373` 或逗号分隔），取消须记录原因。需同步外部协作台账时，直接复用 `./wf task summary <ID> --format markdown` 的 5 行脱敏摘要。**常规发布最短路径**：在 `sat` 完成验收即以 `env=sat` 结单，合并上线后再用 `./wf task deliver <ID> --rev <REV>` 与 `./wf verify record --task <ID> --env prod` 补录线上事实；仅需多小时稳定期观测才进入 `--stage observing --env prod`（会锁定 `production_observation` 1h 观测窗）。收尾沉淀复用已有字段，不重复抄写 Git/Gate/Verify 已有信息：`decisions` 记录关键取舍，`conclusion` 写清最终做了什么、验证结果与遗留风险。
- **方案**：全部关联任务交付或明确废弃后方可用 `./wf plan archive`。
- **问题与想法**：若当前 Pack 启用 `issue`，`./wf issue decide` 只处理获准的处置，观察期未满时不关闭。`coding` 常规自研修复经已完成的 `delivery` Task 结案；若被拦截提示无关联交付任务（历史迁移、外部 PR 或运维配置修复），先核实线上修复版本与 `prod` 观测/验证摘要 `VER-*`，经用户确认后传 `--external-fix <修复依据> --verify <VER-ID>` 结案（若挂有 V3 前遗留的无门禁观察占位 Task，可按实 `wf task cancel` 后转由该通道结案），严禁伪造 Task 或直改底层文件。想法转入方案用 `./wf plan create --link <ID>` 或 `./wf idea promote`。
- **本地资源清理（`coding`）**：若用户同时授权清理本地工作树、分支或停服，衔接 **`wf-cleanup`** 执行。

## 4. 复核并回报

简报已完成、已归档、保留原因和待确认项，标明未验证部分。
- 若 `coding` 任务有验收记录且验证路径有变化，提示按 `wf-create-verification` 评估更新对应功能验证剧本，不因收尾擅自改动或阻塞交付。
- 仅在实际完成任务收尾后运行一次 `./wf retro remind`。有提示时在简报末尾转述一次，无输出则略过；只读盘点、空跑或收尾失败时跳过，提醒失败不影响交付。
