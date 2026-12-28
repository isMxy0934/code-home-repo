---
name: wf-cleanup
description: "清理树与分支：单任务或跨仓批量清理本地工作树、本地分支、已停用隔离环境与本地 UI 验收报告，清理前核查交付证据与数据安全。用于「清理旧分支和工作树」「回收本地环境」。"
---

# 本地资源与工作树清理（`wf-cleanup`）

专职本地 Git 工作树、本地分支与隔离服务环境的盘点与安全回收；任务交付判定、方案归档与问题处置交由 `wf-finish`。清理本身不包含提交、推送、合并 PR 或删除远端分支。

## 1. 先只读盘点

- **单任务**：定位目标任务、分支或工作树路径；只要求清理某个资源时严格限于指定动作。
- **全局**：从 `./wf repo list` 取全部 `active` 仓，运行 `./wf status` 和 `./wf worktree list`，再逐仓用 `git worktree list --porcelain` 和 `git branch -vv` 补查独立工作树与未挂载分支，同时盘点 `.local/reports/<Work>/` 下已完成任务或过期的本地 UI 验收报告目录。
- **只问「看看 / 盘点 / 能否清理」**：仅输出清单，不执行 `fetch`、停服、`remove` 或 `prune`。

## 2. 核验交付基线与安全前置条件

1. 只处理目标 `active` 仓；排除主工作目录、默认分支、其他会话在用、锁定、detached 或归属不明的工作树。外部工具托管的资源单列，不用通用脚本强删。
2. 逐个核对实际路径、分支与 `HEAD`；用 `git status --porcelain=v1 -uall --ignored=matching` 检查状态，有未提交、未跟踪、用途不明或需保留的忽略文件（常见构建缓存如 `target/`、`.next/` 除外）、未推送提交或检查失败时保留。
3. 核验分支尖端是否已进入交付基线（默认 `origin/<defaultBranch>`）：只读阶段缺本地对象时用代码托管平台 CLI（如 `gh` / `glab`）或 PR 合入记录核验；获准清理前先 `git fetch origin <defaultBranch>` 再用 `git merge-base --is-ancestor <尖端> <基线SHA>`。若因 squash/rebase 非祖先，须证明对应 PR 合入提交已进入基线且来源仓、分支与 head SHA 一致。无法证实已交付时保留。
4. 涉及生产观察（`observing`）中的任务，先确认已通过 `./wf task advance` 固定可核验的部署交付凭据，否则保留原工作树。
5. 批量清理前列出「仓库与资源路径 / 交付证据 / 建议动作或保留原因」，取得对应授权后再执行；对有争议项单独保留。

## 3. 执行已授权回收

- **停服**：按 `./wf env show guide` 核对启动记录、进程与归属，仅用 `./wf env stop` 停止本任务独占且不再使用的服务。端口相同不足以证明归属，禁止按端口强杀未知进程。
- **删工作树**：回到 Home Repo 根目录，先确认关联 Task 已 `task complete`（或已合入 `origin/<defaultBranch>`），复核路径、工作区状态与分支尖端未变，执行 `./wf worktree remove <alias> "<已核实的绝对路径>"`。
- **删本地分支**：分支单独获准删除、尖端未变且无工作树占用时，先用 `git branch -d -- <分支>`；拒绝时默认保留。强删必须严格满足 `packs/coding/rules.md` 的「强删分支」规则，普通删除或批量清理授权均不包含 `git branch -D`。
- **清理本地验收报告**：获准后删除对应已完成任务或已归档项在 `.local/reports/<Work>/` 下的报告与截图目录（保留进行中任务与未确认目录）。
- **清理失效记录**：仅明确要求时，先 `git worktree prune --dry-run -v` 预览并核准候选，再执行 `./wf worktree prune <alias>`。

## 4. 复核并回报

复查剩余工作树、分支与服务状态，简报已清理项、保留项及原因，标明未验证部分。
