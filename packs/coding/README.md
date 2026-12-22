# Coding Pack（软件研发领域包）

`packs/coding/` 是 Home Repo 默认内置的软件研发领域包，与 V5 主线研发能力保持 100% 功能一致：

- **默认任务类型**：`delivery`（同时内置 `replay`、`review`、`investigation`）
- **核心事实状态**：`active`（进行中）/ `observing`（生产观察）/ `done` / `cancelled`（无强制阶段流转限制，平滑兼容历史阶段别名）
- **专属研发 Skills**：位于 `packs/coding/skills/`（11 个纯研发技能：`wf-develop`、`wf-code-review`、`wf-test`、`wf-testcases`、`wf-deploy`、`wf-verify-local`、`wf-verify-remote`、`wf-inspect`、`wf-investigate`、`wf-cleanup`、`wf-create-verification`），通过 `./wf work show` 与 `./wf task context` 按需下发路径；公共跨领域 Skills（`wf-onboarding`、`wf-grill`、`wf-plan`、`wf-finish`、`wf-retro`）留在根目录 `.agents/skills/`。
- **不可降级安全门禁**：`delivery` 类型强制保留 `requires_active_git_resource`、`git_gate`、`code_review`，任何 Work 级 `workflow.json` 不得削弱。
- **初始化示例**：
  ```bash
  ./wf init acme --pack coding --repo-path backend=/path/to/api --repo-path web=/path/to/web
  ```
