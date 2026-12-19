---
name: wf-deploy
description: "通过 gh CLI 查询 CircleCI 构建、部署状态与 Job URL，按需排查失败原因。用于推送后查 CI、诊断构建失败或确认部署进度。"
---

# CI 构建与部署流水线检查（`wf-deploy`）

## 目标
确保推送到远端的开发分支（按 `./wf repo resolve <alias>` 的 `branchPolicy` 命名）顺利通过项目 CI 构建与部署流水线；先遵循当前 Work 的 `./wf work rules` CI/浏览器路由（未单独配置时按以下 GitHub Status / CircleCI 通用路径），按请求范围排查失败并留证。

## 执行步骤

1. **确认 Push 前门禁与目标仓库标识**
   - 推送前先确认改动已通过 **`wf-test`** 模块全量单测 + 集成测试/静态校验。
   - 从 `./wf repo resolve <alias>` 的 `remote` 字段或目标 worktree 的 `git remote get-url origin` 获取 GitHub `<org>/<repo-name>`。

2. **通过 `gh` CLI 查询构建与部署状态（不使用 CircleCI MCP）**
   - 运行 `gh api repos/<org>/<repo-name>/commits/<branch>/status`（有 PR 时辅以 `gh pr checks`）读取 CircleCI 回写到 GitHub 的全部 job 状态（`pending` / `success` / `failure`）与精确 `target_url`（CircleCI Job URL）。
   - 若仍在运行，汇报当前进度；若已全部通过，确认部署是否完成并记录链接。
   - 只查状态或为收尾核对交付时，无论成功或失败，返回对应提交、状态与链接后结束，不改代码、不落盘、不重推。

3. **失败排查、日志留证与修复**
   - 若存在 `failure` job，**固定使用 `ego-browser`** 直接打开上一步返回的 CircleCI Job URL（复用已登录会话；仅在不可用时降级 `cua-driver`）。**提速技巧**：进入 CircleCI 同源页面后，可直接用 `page.fetch("/api/v2/project/gh/<org>/<repo-name>/<buildNum>/tests")` 一次拉取结构化失败单测 JSON，再结合失败步骤日志定位根因。
   - 只报告所核实的失败阶段、计数与受测版本。如需记录，通过 `./wf verify record` 留分类摘要。不要保存原始 CI 日志或截图。
   - 仅在授权修复时修改对应 worktree，推送还需已有推送授权并通过 **`wf-test`** 门禁。

4. **后续衔接（按需）**
   - 部署完成后，按需触发 `wf-verify-remote` 做远程验收，或触发 `wf-inspect` 对本次部署的环境做发布后日志巡检。
   - 若用户要求任务收尾，将 PR、提交与部署结果交给 `wf-finish`（本地工作树清理交由 `wf-cleanup`）。
