---
name: wf-onboarding
description: "首次接入与初始化引导：通过自然语言对话帮新用户检查环境、接入 workhub MCP、理解 Work 与领域 Pack（coding / general 及自定义扩展包）、确认仓库或目录权限边界、调用 ./wf init 生成配置、验证生效并完成第一个真实任务。当用户说「我是第一次用 Home Repo」「带我初始化」「帮我把项目接进 Home Repo」「配置 workhub MCP」「新建一个工作空间」「刚下载不会用」时使用。"
---

# 首次使用与项目接入引导（`wf-onboarding`）

## 目标
把 Home Repo 的配置细节与内部概念藏在自然语言对话背后，带新用户在 5 分钟内完成「环境检查 → 可选 MCP 接入 → 工作空间初始化 → 验证生效 → 第一个真实任务」，无需用户提前记忆 CLI 命令。

## 执行原则
- **说人话、渐进披露**：先问业务目标、所属领域（软件研发 `coding` 还是学习/调研/个人事务等轻量底座 `general`）与本地路径，再按需解释 `Work`、`Pack`、`active`/`reference` 权限或 `testPhases`，不要一上来抛出全部术语。
- **复用确定性入口**：所有探测、初始化与校验一律通过 `./wf`（或 `workhub_init`）完成，**不手写拼凑 JSON 绕过 `./wf init`**，也不修改任何业务仓源码或本地素材文件。
- **先确认后落盘**：向用户展示拟接入的仓库/目录清单、Pack 类型、读写权限或拟写入的 MCP 配置，确认无误后再执行正式写入。

## 引导步骤

1. **检查本机环境与现有空间**
   - 运行 `./wf doctor` 与 `./wf work list`，确认 Python 3.10+（记住 `python3` 绝对路径）、SQLite/FTS5、Git 可用，以及当前已存在的 Work 与对应 `pack`。
   - 若用户只想先无风险看效果、暂未准备接入真实项目，直接运行 `./wf demo`（临时沙盒零污染演示）并用 3～5 句话总结演示跑出的闭环效果。

2. **可选：协助配置 `workhub` 本地 stdio MCP（推荐，一次配置所有项目共用）**
   - 若用户希望后续直接回到各自业务项目或 Bot 中开工而无需切回本仓库，按其所用 AI 客户端展示拟写入配置：Codex 可用 `codex mcp add workhub -- "$(which python3)" "<仓库绝对路径>/wf-mcp"`，Antigravity / Claude / Cursor 写入 JSON（服务名 `workhub`，`command` 为本机 `python3` 绝对路径，`args` 为 `["<仓库绝对路径>/wf-mcp"]`）。
   - 经用户确认后再写入配置，并提醒刷新 MCP 或新开会话生效。

3. **用自然语言了解目标并确定 Work 名称与 Pack**
   - 用一句话说明：`Work` 是一个独立工作空间，绑定一个领域 Pack——软件代码项目选 `coding`，学习、调研、知识整理或个人事务选 `general`（支持无仓 `--no-repo` 或挂载普通目录 `dir`），也可按需选用已安装的自定义 Pack。
   - 仅问未明确的问题（已答项直接跳过）：
     1. 这个空间主要做什么（`coding` 还是 `general` / 其他 Pack）？起个什么简短英文名（如 `acme`、`study`）？
     2. 对应的本地代码仓库或普通目录路径在哪（`general` 没有目录也可无仓初始化）？哪些允许写入（`active`），哪些仅只读参考（`reference`）？

4. **预览探测结果并确认权限边界**
   - **软件研发（`coding`）**：拼装 `./wf init <work-name> --repo-path [alias=]<path> [--ref-path [alias=]<path>] [--dir-path [alias=]<path>] [--local-origin] [--closed-loop <branch>] --dry-run` 试跑探测；对纯本地新建/无 `origin` 仓库默认加 `--local-origin`，用户要求自治闭环时加 `--closed-loop <branch>`；暂未提供路径可先 `./wf init <work-name> --dry-run`。
   - **通用轻量 / 无仓领域（`general` 等）**：拼装 `./wf init <work-name> --pack general --no-repo [--dir-path [alias=]<path>] [--ref-dir-path [alias=]<path>] --dry-run` 试跑探测。
   - 把探测到的 Pack、资源列表、读写模式及即将生成的文件清单简明呈现给用户，**经用户确认后再正式落盘**。

5. **正式初始化并运行环境自检**
   - 获准后去掉 `--dry-run` 执行 `./wf init <work-name> ...`，随即运行 `./wf --work <work-name> context` 与 `./wf --work <work-name> doctor --local`（无本地路径时跑 `--strict`）验证生效。
   - 若 `coding` 仓提示“未声明 `testPhases`”，如实说明：不影响架构梳理、建任务、开独立 worktree、改代码和盲审；但在补齐 `local/test.sh` 与 `testPhases` 前无法运行 `./wf gate run` / `./wf gate push` 或完成 `delivery` 任务的 `./wf task complete`（具体缺口以 `./wf task check <ID>` 为准）。
   - 明确告知生效信号：`work/<work-name>/config/` 已生成、`context` 正常输出 `pack` 与 `skills`、`doctor` 0 错误；同时提示随时可在本仓库运行 `./wf ui` 打开 **WorkHub Cockpit** 浏览器可视化驾驶舱查看进度与拍板。

6. **引导完成第一个低风险真实任务**
   - 按所选 Pack 给出 2 个立即可发出的下一步建议：
     - **`coding`**：① 只读梳理「帮我梳理这个空间下各仓库的职责与调用关系，暂不改代码」；② 小改动首试「帮我修一个具体小 Bug：先确认 Plan，再建工作树开发、盲审并验收」。
     - **`general`**：① 灵感/专题起步「帮我记录几个想法并起草一份学习或调研 Plan」；② 轻量任务「帮我建一个调研 Task，梳理出结论后按客观结论结案」。
   - 若后续从外部项目或 Bot 接入，提示用户只需在目标项目的 `AGENTS.md` / `CLAUDE.md` 或 Bot 提示词中写明 **`work: <name>`**（不写死 `pack`，以 `work.json` 为单一事实源），每次开工调用 `workhub_context(work="<name>")` 即可接续进度，无需背诵 `./wf` 命令。
