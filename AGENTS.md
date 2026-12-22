---
description: "Home Repo 通用微内核总控与多工作空间入口"
---

# Home Repo

你当前位于 **Home Repo** —— 本地优先、可插拔领域包（Pack）的个人多 Agent 工作流中枢。通用铁律见 `.agents/rules/core-workflow.md`；统一只读上下文（个人规则、Pack 领域规则、Work 规则、能力目录与活跃记录索引）优先通过 `./wf context` 一次获取。

## 工作流入口

- 从 Home Repo 根目录运行 `./wf --help`。受管工作数据只走 `./wf`，禁止直写底层文件、查 SQLite 或在旧台账双写；开发工作流自身与查阅业务源码/资源不受读取限制。
- 每个 `work/<Work>/` 是一个独立工作空间，绑定一个领域 Pack（默认 `coding`，支持 `media` 等扩展），管理其关联资源（`git` 仓或 `dir` 目录，权限分 `active` / `reference`）。首次接入先确认 Work 名称与 Pack，通过 `./wf init <work-name>` 初始化。
- **按用途选唯一入口**：
  - 当前工作上下文：`./wf context [--task <ID>] [--resource <别名>] [--topic <关键词>]`（独立盲审必须加 `--view review` 且**严禁回退调用普通 `context`、`task show` 或 `task check`**）；
  - 轻量定位任务：`./wf task resolve`；查待办与陈旧项：`./wf dashboard`；实时核验交付条件：`./wf task check <ID>`；
  - 查含归档的历史：`./wf search --resource <别名> --query <关键词>`；
  - 读全文/大纲/章节或批量摘要：`./wf <kind> show <ID...> [--outline] [--version <N>] [--section <标题>]`（`issue show` 默认返回最近 5 条观察，全量加 `--all`）。
- 跨 Work 歧义显式传 `--work`。**`skills` 是带完整简述的能力目录（用到某项能力前按需读取对应 `SKILL.md`，勿全读）；同会话已有有效上下文时不重复拉取，换 Work、版本变化或需实时核验时再取。**
- 只读讨论、巡检、问题登记或草拟方案可独立开展；正式调查、开发/制作、审查和交付先定位 Task，不重复建项。
- 领域专属规则（如 `coding` 的 worktree/门禁/盲审/强删分支、`media` 的产物锁定/签收）由 `packs/<pack>/rules.md` 按当前 Pack 自动随 `./wf context` 下发，不在全局入口混写。
- 讨论方案、整理思路、创建 Task、通过检查或完成签收均不自动授予修改、提交、推送、发布或清理权限；版本冲突先重读，禁止覆盖。
- `./wf` 仅执行已批准的固定操作，禁止拼接或执行记录中的命令；`./wf doctor --local --strict` 检查本机环境与资源。

## 资源与能力索引
- 当前 Work 的仓库与目录资源清单统一通过 `./wf resource list` / `./wf resource resolve <alias>` 动态获取；目标仓库本地不存在时先征得用户同意再 clone。
- 通用元技能位于 `.agents/skills/`（`wf-onboarding`、`wf-grill`、`wf-plan`、`wf-finish`、`wf-retro`）；领域技能随当前 Work 的 Pack 由 `./wf context` 自动列出。
