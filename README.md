# Code Home Repo

> **Your agents change. Your workflow stays.**
>
> **AI 可以换，工程体系一直在。**
>
> **让 AI 自主推进研发，让人始终掌握决策权。**

**面向 AI 编程的本地优先研发工作流系统**（A local-first engineering workflow system for AI coding）。

Code Home Repo 独立于具体 AI 编程工具，帮你统一管理项目上下文、研发状态、工程方法、交付标准与复盘沉淀——平时由 AI 按既定规范与门禁自主推进开发、排查、自修与验收，只在关键节点把方案取舍、权限边界与最终签收交给人做决定；即使今天换掉正在使用的 AI 工具或开启全新会话，你的工程体系与研发进度依然完整留在本地，由新的 Agent 无缝接手继续推进。

- **在线交互演示（中 / EN）**：[https://ismxy0934.github.io/code-home-repo/](https://ismxy0934.github.io/code-home-repo/)（本地可直接打开 [site/index.html](site/index.html)）
- **完整工作流与 CLI 契约**：[docs/workflow.md](docs/workflow.md)

---

## 核心理念与五大能力

- **Agent-agnostic**：与具体 AI 编程工具解耦，兼容能读取规则并调用 CLI 的 Agent。
- **Local-first**：工程上下文、任务状态与工作流资产全部保存在本地，由开发者完全掌握。
- **Stateful**：研发进度独立于聊天会话，支持跨会话、跨 Agent 无缝交接。
- **Verifiable**：让关键工程步骤可重复、可验证，交付与签收绑定具体代码版本和验证证据。
- **Evolvable**：基于真实使用反馈，经人工确认后把高频经验持续下沉为可执行能力。

| 核心能力 | 解决的问题 | 落地机制 |
| --- | --- | --- |
| **Context · 工程上下文** | AI 怎么理解我的项目，避免反复复制粘贴？ | `Work` 多仓工作空间、`Repo` 权限清单、`rules.md` |
| **Continuity · 研发连续性** | 换个会话或换个 Agent，怎么接着干？ | `Idea` / `Issue` / `Plan` / `Task` 状态机、`./wf dashboard`、`./wf task context` |
| **Execution · 工程执行** | AI 怎么按我验证过的方式做事？ | 按需 `Skills`、标准化 `./wf` CLI、隔离 `Worktree` 与 `Env` 封装 |
| **Verification · 可信验证** | 怎么确认改对了、可回测且没破坏既有功能？ | 风险分级、独立代码审查（绑定代码版本）、`Gate` 门禁、固定版本 `Case`/`Suite`、不可变 `Verify` 对比与 `Verification Skills` |
| **Evolution · 持续演进** | 踩过的坑怎么留下来，防止工作流越改越重？ | 静默 `Feedback`、脱敏遥测（`./wf retro stats`）、`wf-retro` 复盘下沉与规则减法 |

*单仓或单 Agent 即可立即受益；多仓库协同与多 Agent 交接进一步放大复利价值。*

---

## 5 分钟零基础上手（不需要背命令）

**前置环境**：macOS / Linux，Python 3.10+，Git（核心框架仅依赖 Python 标准库与 Git；业务验收按需接入项目工具）。兼容能够读取仓库规则并调用本地 CLI 的 AI 编程工具。

### 第 1 步：下载仓库并打开 AI 工具

```sh
git clone https://github.com/isMxy0934/code-home-repo.git
cd code-home-repo
```

在 `code-home-repo` **根目录**打开你常用的 AI 编程工具（工具读取根目录 [AGENTS.md](AGENTS.md) 与 `.agents/skills/`）。

> **多目录工作区提示**：如果你使用的 AI 编程工具开启了目录沙箱限制，建议顺手把业务代码仓库的父目录（或主力业务仓）一并加入工作区，便于跨仓读写。

### 第 2 步：把这句话发给 AI，让它带你初始化

复制下面这段开场白直接发给 AI（会触发 [`wf-onboarding`](.agents/skills/wf-onboarding/SKILL.md) 引导技能）：

```text
我是第一次使用 Home Repo，请阅读项目说明，带我完成初始化。
先了解我的项目结构和开发习惯，帮我确认 Work（工作空间）名称、需要接入的仓库路径及读写权限，再调用 ./wf init 生成配置并验证生效。
```

AI 会通过自然语言逐步向你确认：
1. 你要为哪个公司 / 产品域 / 个人副业建立 **Work（工作空间）**；
2. 这个空间下有哪些本地代码仓库（如后端、后台、前端、移动端，单仓同样适用）；
3. 哪些仓允许修改（`active` 主力仓），哪些仓只读参考（`reference`）。

*（如果你习惯命令行，也可以先运行 `./wf demo` 在临时沙盒零污染体验 3 秒完整闭环，或直接运行 `./wf init acme --repo-path backend=/path/to/api --ref-path web=/path/to/web`。）*

### 第 3 步：开始你的第一个真实任务

初始化完成后，不需要背命令，直接用自然语言跟 AI 对话即可：

- **推荐首试（只读零风险）**：
  > 帮我梳理这个空间下各仓库的职责与调用关系，并告诉我如何在本地启动。暂时不要修改代码。
- **真实小需求 / 修 Bug**：
  > 帮我修复登录页面重复点击提交的问题：先分析原因、确认方案后再建独立工作树开发，完成后进行测试与独立代码审查。

---

## 日常怎么用（直接说人话）

| 你想做什么 | 直接告诉 AI | 后台触发的能力 |
| --- | --- | --- |
| **盘清模糊需求** | 「先拷问我，盘一下这个跨仓方案」 | `wf-grill` |
| **落盘或盘点方案** | 「保存方案」/「盘点一下陈旧 plan」 | `wf-plan` |
| **开工写代码** | 「建个分支开始做这个需求」 | `wf-develop` + `wf-test` |
| **独立审查与测试门禁** | 「审查一下 diff 并跑门禁」 | `wf-code-review` + `./wf gate run` |
| **本地 / 远端真实验收** | 「本地验一下这个功能并出截图报告」 | `wf-verify-local` / `wf-verify-remote` |
| **沉淀验证剧本** | 「给这个功能沉淀一份 Verification Skill」 | `wf-create-verification` |
| **推送与查 CI** | 「推分支提 PR 并查 CI 状态」 | `./wf gate push` + `wf-deploy` |
| **查数 / 排障 / 巡检** | 「查下为什么超时」/「跑一次日志巡检」 | `wf-investigate` / `wf-inspect` |
| **查看进度与跨工具交接** | 「看看还有哪些任务没完成」/「接着昨天继续做」 | `./wf dashboard` / `./wf task context` |
| **收尾与回收环境** | 「把这个任务收尾」/「清理旧工作树」 | `wf-finish` / `wf-cleanup` |
| **复盘与持续改进** | 「复盘一下最近的开发过程」 | `wf-retro` |

---

## 如何确认配置真的生效了？

看到以下 3 个信号，就说明 Home Repo 已经正常工作：

1. **空间配置已生成**：`work/<work-name>/config/repos.json` 与 `rules.md` 存在且路径正确；
2. **CLI 能识别空间与仓库**：运行 `./wf --work <work-name> work show` 能正确列出你的全部仓库、权限模式与项目规则；
3. **本机环境自检零报错**：运行 `./wf --work <work-name> doctor --local` 返回 0 个错误。

### 常见疑问

- **提示“未声明 `testPhases`，无法使用推送门禁”正常吗？**
  完全正常。这是渐进式启用提示，**不影响**梳理架构、建任务、独立 Worktree 开发与代码审查。当你希望启用推送前测试门禁（`./wf gate run` / `./wf gate push`）时，再按需在 `work/<work-name>/env/<repo-name>/local/test.sh` 添加可执行测试入口并在 `repos.json` 中声明 `testPhases` 即可。
- **我的业务数据会不小心提交到公开仓库吗？**
  不会。公开仓库 `.gitignore` 已屏蔽 `/work/*`；你可以把 `work/` 目录本身初始化为你自己的私有 Git 仓库来独立备份业务配置、任务与复盘记录，同时在根目录无缝 `git pull` 升级框架或提交 PR。

---

## 深入了解：系统架构与职责分工

在技术架构上，Code Home Repo 作为面向 AI 编程的本地工程控制层，把不同性质的职责清楚拆开：

| 机制 | 位置 | 负责什么 |
| --- | --- | --- |
| **Rules** | [AGENTS.md](AGENTS.md)、[.agents/rules/core-workflow.md](.agents/rules/core-workflow.md)、`work/<Work>/config/rules.md` | 定义行为边界与项目专属规范（全局常驻规则严控 < 60 行） |
| **Skills** | `.agents/skills/wf-*/SKILL.md`、`work/<Work>/env/<repo>/verification/` | 指导 Agent 按经验证的工程方法与业务剧本工作（按需加载） |
| **CLI** | `wf`、`scripts/workflow/`、`scripts/` | 执行标准化操作、工作树管理、风险分级、门禁校验与静态漂移自检 |
| **Records** | `work/<Work>/{tasks,plans,issues,cases,suites,summaries,ideas,feedback}/` | 以 Markdown 为主存储、SQLite 为可重建索引，保存独立于会话的状态与验证证据 |
| **Human** | 开发者本人 | 掌握目标决策、授权边界、方案确认、高风险签收与复盘改进审批 |

```mermaid
flowchart TB
    U["开发者 · 目标、决策、授权"] --> AI["可替换的 AI 编程工具（Codex / Claude Code / Cursor / Antigravity…）"]
    AI --> H1["工程上下文 · Work / Repo / Rules"]
    AI --> H2["研发状态 · Task / Plan / Issue / Idea"]
    AI --> H3["工程能力 · Skills / CLI / Worktree / Env"]
    AI --> H4["交付标准 · Gate / Review / Case / Verify"]
    H3 --> P["业务代码仓库"]
    H4 --> EV["持续改进 · Feedback / Retro Stats / wf-retro"]
    EV -.->|经人工确认后下沉| H3
```

### 核心设计机制

1. **按风险分级（`light` / `standard`）**：单仓低风险走 `light` 快车道；涉及跨仓、数据迁移、鉴权、公开协议、关键交易或生产观察时自动升级为 `standard`，要求对应方案、固定版本用例与验证证据。
2. **门禁与审查解耦**：支持独立代码审查，审查结论绑定具体代码版本、比较基线与策略范围；通用门禁 `./wf gate run` 检查清洁工作树与各 `testPhases` 实跑通过数 > 0（具体跳测与范围检查由各仓测试脚本协同保障），`./wf gate push` 仅推送已验证的精确 SHA（不强推、不装 Git Hook）。进入生产观察并固定部署事实后，清理本地开发 worktree 不再导致门禁过期。
3. **三层轻量 Eval 刹车**：`./scripts/check.sh` 离线回归与文档/Skill/CLI 漂移检查 + `.local/retro/events.jsonl` 本机脱敏遥测 + 独立审查与零上下文验证剧本复验。

### 常用 CLI 速查

```sh
# 零污染 3 秒体验完整闭环 & 环境诊断
./wf demo
./wf doctor

# 初始化多仓工作空间 & 本机校验
./wf init acme --repo-path backend=/path/to/api --ref-path web=/path/to/web
./wf --work acme doctor --local

# 日常工作台 & 全量离线回归
./wf dashboard
./wf work show
./scripts/check.sh

# 门禁与受检推送（已提交改动后在根目录运行）
./wf gate run backend /path/to/worktree --task "$TASK_ID" --module search --review pass
./wf gate check backend /path/to/worktree --task "$TASK_ID"
./wf gate push backend /path/to/worktree --task "$TASK_ID"

# 套件展开、验证剧本与复盘遥测
./wf suite show <suite-name> --version 1 --expand
./wf env show guide
./wf retro stats --days 14
```

完整 CLI 契约、分级细则与离线回测步骤见 [docs/workflow.md](docs/workflow.md)。受管工作数据统一经 `./wf` 读写，当前运行边界为 `local-unenforced`（未启用操作系统级隔离或可信身份服务），创建任务或通过测试均不自动授予修改、推送、发布或清理权限。
