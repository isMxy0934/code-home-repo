---
name: wf-develop
description: "在主力业务仓创建独立 Git worktree，开展功能开发或修复，按需准备验收用例并衔接代码审查与测试。用于开始或继续编码。"
---

# 隔离开发工作流（`wf-develop`）

## 核心原则
- **严禁在业务仓库主目录直接开发**。
- **所有新开发/修复任务（无论改动大小）必须基于目标仓最新 `origin/<defaultBranch>`（见 `./wf repo resolve <alias>`）切出独立 worktree**。
- 严禁对只读参考仓（`reference`）创建 worktree 或修改代码（除非用户明确要求）。

## 开工步骤

0. **接手**。先查 `./wf task context <ID>`（自动附带当前 Work 的项目专属红线；无 Task 时先读 `./wf work rules`），没有 ID 时通过 `./wf task resolve` 查重。已受理且允许登记的新需求才创建 Task。实施前核实 Work 和授权，已存在任务只更新下一步、阶段或关联。

1. **检查仓库状态**
   - 运行 `./wf status`，确认目标主力仓库存在且状态清晰。按 Issue 开工前复核现状、关联 PR 和验收标准，避免重复修复。

2. **基于最新 `origin/<defaultBranch>` 创建独立 worktree**
   - 分支名遵循 `./wf repo resolve <alias>` 中配置的 `branchPolicy`（脚本在新建分支时自动校验；若需检出已有远端分支或显式覆盖，可按脚本提示处理）。
   - 在 Home Repo 根目录执行：
     ```bash
     ./wf worktree add <alias> <branch-name>
     ```
   - 脚本会自动 `git fetch origin <defaultBranch>`，再在 `worktreeBaseDir/<repo-name>/<branch>` 下创建隔离工作树。
   - 若同一需求涉及多个主力仓（`active`），分别为每个仓库创建独立 worktree。

3. **小步开发、短反馈与同步准备验证**
   - 进入工作树先读业务仓引导文档。Bug 优先建立稳定最小复现或定向失败测试，优先复用业务仓既有测试；新功能按可独立验证的用户可见行为逐步实现，开发期间优先定向测试，最终候选统一跑完整门禁。
   - 可按需复用 `./wf suite show <name> --version <N> --expand` 或 `./wf case list` 核对验收判据，未复现时如实说明。
   - **极简实现阶梯（动笔前先过滤冗余）**：依次问一遍 ① 这段改动真有必要吗（YAGNI）→ ② 仓内已有可复用实现/组件吗 → ③ 标准库、框架或引擎原生能力能直接搞定吗 → ④ 现有依赖能覆盖吗 → ⑤ 能用更直接的最小改动完成吗，停在最早满足需求的一层；**绝不以牺牲错误校验、幂等保护、安全与可读性为代价**。
   - 严禁修改、读取或提交任何 `.env*` 或密钥文件。
   - **多 Agent 协同（按需拆分）**：文案、小改和常规 Bug 默认单 Agent；存在互不覆盖的跨仓范围、可并行验证或需独立审查时再拆分。主 Agent 明确接口契约与验收条件，统一归并决定并按最新 `--rev` 回写 Task（冲突先重读，禁覆盖）；共享环境写操作由单一执行者负责。
   - **审查与门禁可并行（委托 `wf-code-review` 与 `wf-test`）**：提交候选版本后，可并行或先审后测——先通过 `./wf context --task <ID> --tree <PATH>` 获取待审目标 `review_target.binding_id` 与所需轮数，再通过 `wf-code-review` 启动独立盲审并逐轮执行 `./wf task advance <ID> --rev <REV> --tree <PATH> --review pass|blocked --reviewer <会话ID> --review-of <binding_id>`；同时通过 `wf-test` 跑完整模块门禁（有效凭据可复用，同版重测不清除审查）；页面或端到端验收可在编译通过后与 `wf-verify-local` 并行。

4. **基于证据的修复与停止边界**
   - 仅在已授权开发或修复的任务中，处理本次改动引入或明确获准修复的问题，不得削弱断言或缩小门禁范围。
   - **允许继续自主修复**：获得新证据、定位了新的明确原因、实测验证有进展且未超出授权范围。
   - **立即停止并重查假设**：同一失败反复出现且无新证据、原假设已被推翻、需扩大改动范围或涉及业务取舍/权限变更时，停止盲目重试，回报已验证事实、剩余风险和待决事项。

任务交付后的收尾由 `wf-finish` 统一处理。
