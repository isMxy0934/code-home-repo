# Coding Pack（软件研发领域包）

`packs/coding/` 是 Home Repo 默认内置的软件研发领域包，与 V5 主线研发能力保持 100% 功能一致：

- **默认任务类型**：`delivery`（同时内置 `replay`、`review`、`investigation`）
- **核心事实状态**：`active`（进行中）/ `observing`（生产观察）/ `done` / `cancelled`（无强制阶段流转限制，平滑兼容历史阶段别名）
- **专属研发 Skills**：位于 `packs/coding/skills/`（10 个纯研发技能：`wf-develop`、`wf-code-review`、`wf-test`、`wf-testcases`、`wf-deploy`、`wf-verify`、`wf-inspect`、`wf-investigate`、`wf-cleanup`、`wf-create-verification`），通过 `./wf context` 按需下发路径；公共跨领域 Skills（`wf-onboarding`、`wf-grill`、`wf-plan`、`wf-finish`、`wf-retro`）留在根目录 `.agents/skills/`。
- **不可降级安全门禁**：`delivery` 类型强制保留 `requires_active_git_resource`、`git_gate`、`code_review`，任何 Work 级 `workflow.json` 不得削弱。
- **推荐第三方开源 Skills**（声明于 [packs/coding/vendor-skills.json](vendor-skills.json)，通过 `subpaths` 精准 `sparse-checkout` 装入 `.local/vendor-skills/`，不入库、不污染其他 Pack；本机安装后由 `./wf context` 自动暴露在 `skills` 能力目录中，`scope: "vendor"`，优先级低于内部技能）：
  - `mattpocock-skills`（[mattpocock/skills](https://github.com/mattpocock/skills)，精选 3 项）：`codebase-design`、`diagnosing-bugs`、`writing-for-agents`
  - `cursor-pstack`（[cursor/plugins · pstack](https://github.com/cursor/plugins/tree/main/pstack)，精选 3 项）：`tdd`、`blast-radius`、`in-your-own-words`
  - `jstack-ui-diff`（[stablyai/jstack · ui-diff](https://github.com/stablyai/jstack/tree/main/skills/ui-diff)，精选 1 项）：前端 UI 改前/改后交互式截图对比审查（`ui-diff` + 本地对比器）
  - 按需安装：`python3 scripts/sync_vendor_skills.py --pack coding`（先加 `--dry-run` 预览）；体检核对：`./wf doctor --local`。
- **初始化示例**：
  ```bash
  ./wf init acme --pack coding --repo-path backend=/path/to/api --repo-path web=/path/to/web
  ```
