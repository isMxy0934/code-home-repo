# Code Home Repo

> **One developer. A whole engineering team.**
>
> 一个人，也能拥有一支工程团队。

面向软件研发（Coding）的轻量、本地自托管多仓库多 Agent 工程中枢。让你的 AI Agent 从需求澄清、跨仓并行开发、独立代码盲审、确定性测试门禁，到真实验收与持续复盘，遵循一套可信赖的工程工作流。

- **在线交互演示（中 / EN）**：[https://ismxy0934.github.io/code-home-repo/](https://ismxy0934.github.io/code-home-repo/)（本地可直接打开 [site/index.html](site/index.html)）
- **核心能力文档与 CLI 契约**：[docs/workflow.md](docs/workflow.md)

---

## 为什么需要 Home Repo？（使用前后对比）

| 普通 AI 辅助开发 | 使用 Home Repo |
| --- | --- |
| 每次开新会话都要重新解释仓库路径、规范和启动方式 | 自动按 Work（工作空间）加载多仓上下文与专属规则 |
| 多个需求挤在同一分支互相污染 | 强制独立 Worktree 隔离开发，多任务并行互不干扰 |
| AI 自己写代码、自己说“改好了” | 独立无上下文子 Agent 盲审，禁止自写自评 |
| 忘记跑测试、拿旧结果或跳测蒙混过关 | 确定性 Gate 门禁：洁净工作树 + 实跑通过 > 0 + 精确 SHA 推送 |
| 同类报错和协作卡点反复出现 | 被动脱敏遥测 + `wf-retro` 持续复盘并下沉为确定性脚本 |

---

## 5 分钟零基础上手（不需要背命令）

**前置环境**：macOS / Linux，Python 3.10+，Git。兼容任意支持读取仓库内 `AGENTS.md` 与 Skills 的 AI 编程工具。

### 第 1 步：下载仓库并打开 AI 工具

```sh
git clone https://github.com/isMxy0934/code-home-repo.git
cd code-home-repo
```

在 `code-home-repo` **根目录**打开你常用的 AI 编程工具（工具会自动加载根目录 [AGENTS.md](AGENTS.md) 与 `.agents/skills/`）。

> **多目录工作区提示**：如果你使用的 AI 编程工具开启了目录沙箱限制，建议顺手把你业务代码仓库的父目录（或主力业务仓）一并加入工作区，方便 AI 跨仓读写。

### 第 2 步：把这句话发给 AI，让它带你初始化

复制下面这段开场白直接发送给 AI（会自动触发 [`wf-onboarding`](.agents/skills/wf-onboarding/SKILL.md) 引导技能）：

```text
我是第一次使用 Home Repo，请阅读项目说明，带我完成初始化。
先了解我的项目结构和开发习惯，帮我确认 Work（工作空间）名称、需要接入的仓库路径及读写权限，再调用 ./wf init 生成配置并验证生效。
```

AI 会通过自然语言逐步向你确认：
1. 你要为哪个公司 / 产品域 / 个人副业建立 **Work（多仓工作空间）**；
2. 这个空间下有哪些本地代码仓库（如后端、后台、前端、移动端）；
3. 哪些仓允许修改（`active` 主力仓），哪些仓只读参考（`reference`）。

*（如果你习惯命令行，也可以先运行 `./wf demo` 零污染体验 3 秒完整闭环，或直接运行 `./wf init acme --repo-path backend=/path/to/api --ref-path web=/path/to/web`。）*

### 第 3 步：开始你的第一个真实任务

初始化完成后，不需要背任何命令，直接用自然语言跟 AI 对话即可：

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
| **盲审与测试门禁** | 「盲审一下 diff 并跑门禁」 | `wf-code-review` + `./wf gate run` |
| **本地 / 远端真实验收** | 「本地验一下这个功能并出截图报告」 | `wf-verify-local` / `wf-verify-remote` |
| **沉淀验证剧本** | 「给这个功能沉淀一份 Verification Skill」 | `wf-create-verification` |
| **推送与盯 CI** | 「推分支提 PR 并查 CI 状态」 | `./wf gate push` + `wf-deploy` |
| **查数 / 排障 / 巡检** | 「查下为什么超时」/「跑一次日志巡检」 | `wf-investigate` / `wf-inspect` |
| **查看进度与交接** | 「看看还有哪些任务没完成」/「接着昨天继续做」 | `./wf dashboard` / `./wf task context` |
| **收尾与回收环境** | 「把这个任务收尾」/「清理旧工作树」 | `wf-finish` / `wf-cleanup` |
| **自我进化复盘** | 「复盘一下最近的开发过程」 | `wf-retro` |

---

## 如何确认配置真的生效了？

看到以下 3 个信号，就说明 Home Repo 已经正常工作：

1. **空间配置已生成**：`work/<work-name>/config/repos.json` 与 `rules.md` 存在且路径正确；
2. **CLI 能识别空间与仓库**：运行 `./wf --work <work-name> work show` 能正确列出你的全部仓库、权限模式与项目规则；
3. **本机环境自检零报错**：运行 `./wf --work <work-name> doctor --local` 返回 0 个错误。

### 常见疑问

- **提示“未声明 `testPhases`，无法使用推送门禁”正常吗？**
  完全正常！这是渐进式启用提示，**不影响**梳理架构、建任务、独立 Worktree 开发与独立代码审查。当你希望启用“测试全过且无跳测才能推分支”的确定性门禁（`./wf gate run` / `./wf gate push`）时，再按需在 `work/<work-name>/env/<repo-name>/local/test.sh` 添加可执行测试入口并在 `repos.json` 中声明 `testPhases` 即可。
- **我的业务数据会不小心提交到公开仓库吗？**
  不会。公开仓库 `.gitignore` 已屏蔽 `/work/*`；你可以把 `work/` 目录本身初始化为你自己的私有 Git 仓库来独立备份业务配置、任务与复盘记录，同时在根目录无缝 `git pull` 升级框架或提交 PR。

---

## 深入了解：架构与核心机制

Home Repo 的设计很克制：**常驻规则压到极薄（≤ 90 行）**，工程方法放进按需加载的 Skills，状态、校验和权限边界交给确定性 CLI（`./wf`）。

```text
Home Repo（工程中枢）
 └── work/<work-name>/      ← Work = 独立工作空间（按公司 / 产品域 / 个人副业命名）
      ├── config/           ← 该空间下协同的多个仓库（backend / admin / web…）与共享规则
      ├── env/              ← 单仓 / 跨仓本地联调环境与 Verification Skills
      └── tasks/ plans/ …   ← 跨多个仓库协同推进的任务、用例与验收证据
```

```mermaid
flowchart TD
    U["用户需求与授权"] --> A["主 Agent"]
    A --> R["全局红线 · AGENTS.md"]
    A --> S["工程方法 · wf-* Skills"]
    R --> CLI["./wf 确定性 CLI"]
    S --> CLI
    CLI <--> W["work/Work 多仓工作空间"]
    CLI --> DEV["Worktree 开发与定测"]
    CLI --> REV["Gate 门禁 · 独立盲审"]
    DEV --> REV
    REV --> VER["Verification Skills 验收"]
    CLI -.->|脱敏遥测| EV["Eval 刹车 · check.sh / retro stats"]
    VER --> EV
    EV --> RETRO["wf-retro 确认后演进"]
```

| 层级 | 位置 | 职责 |
| --- | --- | --- |
| **全局入口与红线** | [AGENTS.md](AGENTS.md)、[.agents/rules/core-workflow.md](.agents/rules/core-workflow.md) | 最小常驻入口（合计 < 60 行）、权限边界与通用红线 |
| **工程方法（Workflow Skills）** | `.agents/skills/wf-*/SKILL.md` | 新手引导、澄清、方案、开发、盲审、测试、验证、巡检、收尾、清理与复盘 |
| **业务验证剧本（Verification Skills）** | `work/<Work>/env/<repo>/verification/` | 经过实跑与零上下文复验的功能级启动、造数、操作、断言与清理指南 |
| **确定性工具箱** | `wf`、`scripts/workflow/`、`scripts/` | 统一 CLI、Markdown 主存储 + SQLite 索引、Worktree 与推送门禁、自检与遥测 |
| **独立工作空间（Work）** | `work/<Work>/` | 按公司、产品域或副业隔离的多仓空间，统一管理仓库清单、规则、环境与跨仓记录 |
| **本机状态（不进 Git）** | `.local/`、`tmp/cache/sqlite/` | 门禁凭据、复盘会话队列、脱敏遥测事件、UI 验收图文报告与可重建索引 |

### 核心机制一览

1. **按风险分级（`light` / `standard`）**：单仓低风险走 `light` 快车道（保留 Task、Worktree、Gate 与盲审，免冗余仪式）；普通跨仓与高风险变更（数据迁移、鉴权、关键交易、破坏性协议、生产观察）自动升级为 `standard` 强制完整验证与签收。
2. **门禁与审查解耦**：审测可并行或先审后测，审查绑定精确 SHA、基线与策略范围；`./wf gate push` 仅推送已验证 SHA（不强推、不装 Git Hook）；进入生产观察并固定部署事实后，清理本地开发 worktree 不再导致门禁过期。
3. **三层轻量 Eval 刹车**：`./scripts/check.sh` 离线回归与文档/CLI 漂移检查 + `.local/retro/events.jsonl` 零 Token 脱敏遥测 + 独立无上下文盲审裁判。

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

完整 CLI 契约、分级细则与离线回测步骤见 [docs/workflow.md](docs/workflow.md)。受管工作数据统一经 `./wf` 读写，未启用操作系统级隔离，创建任务或通过测试均不自动授予修改、推送、发布或清理权限。
