---
name: wf-onboarding
description: "首次接入与初始化引导：通过自然语言对话帮新用户检查环境、理解 Work 与领域 Pack（coding / media 等）、确认仓库或目录权限边界、调用 ./wf init 生成配置、验证生效并完成第一个真实任务。当用户说「我是第一次用 Home Repo」「带我初始化」「帮我把项目接进 Home Repo」「新建一个创作工作空间」「刚下载不会用」时使用。"
---

# 首次使用与项目接入引导（`wf-onboarding`）

## 目标
把 Home Repo 的配置细节与内部概念藏在自然语言对话背后，带新用户在 5～10 分钟内完成「环境检查 → 工作空间初始化 → 验证生效 → 第一个真实任务」，无需用户提前记忆 CLI 命令。

## 执行原则
- **说人话、渐进披露**：先问业务目标、所属领域（软件研发 `coding` 还是非代码领域如 `media`）与本地路径，再按需解释 `Work`、`Pack`、`active`/`reference` 权限或 `testPhases`，不要一上来抛出全部术语。
- **复用确定性 CLI**：所有探测、初始化与校验一律通过 `./wf` 完成，**不手写拼凑 JSON 绕过 `./wf init`**，也不修改任何业务仓源码或素材文件。
- **先确认后落盘**：向用户展示拟接入的仓库/目录清单、Pack 类型与读写权限，确认无误后再执行正式写入。

## 引导步骤

1. **检查本机环境与现有空间**
   - 运行 `./wf doctor` 与 `./wf work list`，确认 Python 3.10+、SQLite/FTS5、Git 可用，以及当前已存在的 Work 与对应 `pack`。
   - 若用户只想先无风险看效果、暂未准备接入真实项目，直接运行 `./wf demo`（临时沙盒零污染演示）并用 3～5 句话总结演示跑出的闭环效果。

2. **用自然语言了解目标并确定 Work 名称与 Pack**
   - 用一句话向用户说明：`Work` 是一个独立工作空间（按公司、产品域、频道或个人副业划分），绑定一个领域 Pack（默认 `coding` 管多个协同代码仓；`media` 等非代码 Pack 可无仓运行并挂载本地目录）。
   - 询问用户 3 个问题（可根据用户已提供的信息跳过已答项）：
     1. 这个空间主要做什么——软件研发（`coding`），还是内容/视频创作等非代码工作（如 `media`）？起个什么简短英文名（如 `acme`、`studio`）？若已有相关 Work，是并入还是新建？
     2. 需要接入哪些本地代码仓库（`coding`）或本地工作/素材目录（可选）？路径分别在哪里？
     3. 哪些仓库/目录允许 Agent 修改写入（`active`），哪些只作参考阅读、禁止改动（`reference`）？

3. **预览探测结果并确认权限边界**
   - **软件研发（`coding`）**：拼装 `./wf init <work-name> --repo-path [alias=]<path> [--ref-path [alias=]<path>] [--dir-path [alias=]<path>] [--local-origin] [--closed-loop <branch>] --dry-run` 试跑探测；对纯本地新建/无 `origin` 仓库默认加 `--local-origin`（自动建本地裸远端、初始提交与通用 `local/test.sh` 门禁），用户要求自治闭环时加 `--closed-loop <branch>`；暂未提供路径可先 `./wf init <work-name> --dry-run`。
   - **无仓非代码领域（如 `media`）**：拼装 `./wf init <work-name> --pack media --no-repo [--dir-path [alias=]<path>] [--ref-dir-path [alias=]<path>] --dry-run` 试跑探测。
   - 把探测到的 Pack、仓库/目录列表、读写模式及即将生成的文件清单简明呈现给用户，**经用户确认后再正式落盘**。

4. **正式初始化并运行环境自检**
   - 获准后去掉 `--dry-run` 执行 `./wf init <work-name> ...`。
   - 随即运行 `./wf --work <work-name> context` 与 `./wf --work <work-name> doctor --local`（无本地路径时跑 `--strict`）验证配置与连通性。
   - 若 `coding` 仓出现“未声明 `testPhases`，无法使用推送门禁”的提示，**如实向用户说明影响与补齐路径**：
     - 这**不影响**先做只读梳理架构、建任务、开独立 worktree、写代码和独立盲审；
     - 但 `coding` Pack 的 `delivery` 类型任务强制要求 `git_gate`（受 `immutable_guards` 保护），未配置 `testPhases` 与可执行 `work/<Work>/env/<repo>/local/test.sh` 前，无法执行 `./wf gate run` / `./wf gate push`，也不能通过 `./wf task complete` 结案（具体缺口以 `./wf task check <ID>` 为准）；
     - 建议在首次正式交付前，按需为该主力仓补齐一份最小可执行的 `local/test.sh` 并在 `config/repos.json`（或 `resources.json`）声明 `testPhases`。

5. **明确告知「配置已生效」的 3 个可见信号**
   - 向用户汇报完成情况，并点出可自行验证的生效标志：
     1. `work/<work-name>/config/work.json`、`rules.md` 以及 `repos.json`（或 `resources.json`）已生成；
     2. `./wf --work <work-name> context` 能正确展示 `pack`、已接入的仓库/目录资源与专属 `skills`；
     3. `./wf --work <work-name> doctor --local`（或 `--strict`）返回 0 个错误（若本机有单目录沙箱工具，提醒将外部仓库/素材父目录一并加入工作区）。

6. **引导完成第一个低风险真实任务**
   - 初始化结束后不要只停在“配置好了”，按所选 Pack 给用户 2 个立即可发出的下一步建议：
     - **`coding`**：① 只读首试「帮我梳理这个空间下各仓库的职责与调用关系，暂不改代码」；② 真实小任务「帮我修一个具体小 Bug：先分析原因并确认方案，再建独立工作树开发、审查并验收」。
     - **非代码 Pack（如 `media`）**：① 灵感入池「帮我把几个选题放进 Idea 池并对齐这一期的目标受众与角度」；② 轻量首试「帮我用 quick 类型写一条短帖并走完产物锁定与自检」。
   - 顺手提示日常只需用自然语言继续对话（如「看看还有哪些任务没完成」「接着昨天的任务继续」「复盘一下最近的过程」），无需背诵 `./wf` 命令。
