# Home Repo

> **Your agents change. Your workflow stays.**
>
> **AI 可以换，工作体系一直在。**
>
> **让 AI 自主推进执行，让人始终掌握决策权。**

**本地优先、可插拔领域包（Pack）的个人多 Agent 工作流系统**（A local-first, pluggable multi-domain workflow system for AI agents）。

Home Repo（WorkHub）独立于具体 AI 工具，通过极简微内核（`./wf` + `./wf-mcp`）+ 可插拔领域包（内置 `coding` 软件研发与 `general` 通用轻量底座，并支持按需扩展自定义领域包），帮你统一管理工作上下文、任务状态、操作方法、交付验证与复盘沉淀——平时由 AI 按既定事实状态与硬门禁自主推进开发、调研、排查、自修与验收，只在关键节点把方案取舍、权限边界与最终签收交给人拍板；即使更换 AI 工具或开启全新会话，你的工作体系与进度依然完整留在本地，由新的 Agent 无缝接手。

- **在线交互演示（中 / EN）**：[https://ismxy0934.github.io/code-home-repo/](https://ismxy0934.github.io/code-home-repo/)（本地可直接打开 [site/index.html](site/index.html)）
- **完整工作流与 CLI 契约**：[docs/workflow.md](docs/workflow.md)

---

## 30 秒极速上手：2 步通过 MCP 接入你的项目

不需要背命令，也不用切回本仓库目录——只要本机有 Git 和 Python 3.10+，把 `workhub` 接入任意支持 MCP 的 AI 客户端（Claude Code / Codex / Cursor / Antigravity / OpenCode 等），即可直接回到自己的项目目录开工。

### 已下载本仓库？只需 2 步

1. **在你的 AI 客户端中配置本地 stdio MCP**（用 `which python3` 查看 Python 绝对路径，写入后刷新 MCP 或新开会话生效）：

```json
{
  "mcpServers": {
    "workhub": {
      "command": "<本机 python3 绝对路径>",
      "args": ["<你下载的目录>/wf-mcp"]
    }
  }
}
```

2. **直接回到你自己的业务项目或学习目录开对话，把这句话发给 AI**：

```text
帮我用 workhub MCP 把当前目录接入 WorkHub：软件代码仓用 coding，学习/调研/轻量事项用 general（没有代码仓可直接无仓初始化）；建好后自动调用 workhub_context 接上上下文，以后每次开工先用 workhub_resolve → workhub_context 接续进度，按「先确认 Plan 再推 Task、完成后写客观结论」的节奏协作。
```

- **还没下载仓库？** 直接发给 AI 一句话让它连同 `git clone`、MCP 配置与首个工作空间一次装好：
  <details>
  <summary>展开：从零全自动安装提示词（复制直接发给 AI）</summary>

  ```text
  请帮我接入本地多 Agent 工作流中枢 WorkHub（https://github.com/isMxy0934/code-home-repo.git），我不需要了解它的内部命令，由你帮我完成安装、MCP 配置和初始化：

  1. 检查环境并安装：确认本机有 Git 和 Python 3.10+（记住 python3 绝对路径），将仓库克隆到 ~/code-home-repo（如已存在则跳过），运行 ./wf --help 确认可用。
  2. 接入 MCP：按你当前所在客户端的 MCP 配置方式，先给我看拟写入的配置，经我确认后注册名为 `workhub` 的本地 stdio MCP：
     - command: <本机 python3 绝对路径>
     - args: ["<克隆目录绝对路径>/wf-mcp"]
     注册后提醒我刷新 MCP 或新开会话生效。
  3. 带我建第一个工作空间（说人话，不要抛术语）：只问我 2 个问题——
     ① 我想先管什么（软件工程代码项目用 `coding`，学习/调研/个人事务用 `general`）？
     ② 对应的本地目录路径在哪（如没有代码仓可直接无仓初始化）？
     得到回答后，通过 `workhub_init`（或 `./wf init`）帮我建好第一个工作空间并自检通过。
  4. 告诉我以后怎么用（极简 2 句）：
     - 以后我在任意项目里跟你开工时，请先自动调用 `workhub_resolve` → `workhub_context` 接上上下文；
     - 遵循「先确认 Plan 再开工、按 `dashboard` / `search(kind='task', ready=true)` 领单推进、完成后写客观结论」；平时我可以运行 `~/code-home-repo/wf ui` 在浏览器打开可视化驾驶舱看进度和拍板。
  ```
  </details>
- **可视化驾驶舱**：配好后随时在本仓库运行 `./wf ui`（或在任意目录跑 `~/code-home-repo/wf ui`），即可在本机浏览器打开 **WorkHub Cockpit**（查看方案进度链、划词批注、确认方案与签收）。

---

## 核心理念与五大能力

- **Agent-agnostic**：与具体 AI 工具解耦，兼容能读取规则并调用本地 CLI / MCP 的任意 Agent（Codex / Claude Code / Cursor / Antigravity…）。
- **Local-first**：工作上下文、任务状态与复盘资产全部以 Markdown + 可重建 SQLite 索引留在本地，完全由你掌握。
- **Stateful**：工作记忆独立于聊天会话，支持跨会话、跨 Agent 无缝交接与历史考古。
- **Verifiable**：关键交付与签收绑定精确代码版本、产物 SHA-256 快照与客观验收证据，支持独立隔离盲审。
- **Pluggable & Evolvable**：微内核零领域耦合，内置 `coding` 软件研发与 `general` 通用轻量底座，并支持按需扩展自定义 Pack；通过反馈与复盘持续演进。

| 核心能力 | 解决的问题 | 落地机制 |
| --- | --- | --- |
| **Context · 工作上下文** | AI 怎么一次看懂项目，又不撑爆上下文？ | 全局常驻规则 < 50 行、`./wf context` 单入口装配、`packs/<pack>/rules.md` 按领域下发、`--outline` / `--section` / 批量 `show` 渐进读取 |
| **Continuity · 工作连续性** | 换个会话或换个 Agent，怎么接着干？ | `Idea` / `Issue` / `Plan` / `Task` 事实状态、`./wf dashboard`、多词 FTS5 历史检索、同 Plan 兄弟任务 `siblings` |
| **Execution · 领域执行** | AI 怎么按我验证过的方式做事？ | 可插拔领域 Pack（`coding` / `general` 及自定义扩展）、按需 `Skills` 目录、自描述 `./wf` CLI 与 `./wf-mcp`、隔离 `Worktree` 与 `Env` 封装 |
| **Verification · 可信验证** | 怎么确认真的做对了、没改坏？ | `coding`：风险分级 + 可配置多轮隔离盲审（`--view review`）+ `Gate` 门禁 + 事后交付/上线验证；`general`：客观结论结案；扩展非代码包支持 `--artifact` SHA-256 锁定 + 质检清单 + 受管 `./wf task signoff` |
| **Evolution · 持续演进** | 踩过的坑怎么留下来，防止规则越改越重？ | 静默 `Feedback`、脱敏遥测（`./wf retro stats`）、`wf-retro` 复盘下沉与规则减法 |

---

## 内置领域包（Packs）

每个 `work/<Work>/` 是一个独立工作空间，按业务或生活域命名并绑定一个领域 Pack：

| Pack | 适用场景 | 核心能力与门禁 | 入口说明 |
| --- | --- | --- | --- |
| **`coding`**（默认） | 单仓 / 多仓软件研发 | 独立 Worktree、`active`/`observing` 事实状态、风险分级（`light`/`standard`）、可配置多轮独立盲审（`--view review`）、`gate run/push`、事后 `task deliver` 与 `dev`/`sat`/`prod` 远端验证 | [packs/coding/README.md](packs/coding/README.md) · [rules.md](packs/coding/rules.md) |
| **`general`** | 通用轻量工作空间（学习专题、预研、知识整理、非代码项目） | 零代码仓/零门禁开销（支持 `--no-repo` 或挂载普通目录 `dir`），单一阶段 `active`，仅保留跨会话 `Idea`/`Plan`/`Task`/`Issue`/`Verify`/`Retro` 记忆与客观结论结案 | [packs/general/README.md](packs/general/README.md) · [rules.md](packs/general/rules.md) |
| **`media`** | 纯图文内容创作（公众号图文、小红书/抖音图文及通用图文，不含视频制作） | 无代码仓目录资源（`dir`）、`content`（1→N 批量选题 → 大纲/正文共创定稿与内部双路盲审 → 文定后再出图打包 `ready/` SHA-256 锁定 → 质检清单 → 受管人工签收）与 `quick` 轻量流转、支持 Work 级 `style-*` 风格萃取与按需加载、结案与对外发布授权分离 | 私有扩展包（公开仓默认随附 `coding` 与 `general`，按 `packs/coding` 或 `packs/general` 结构可自定义扩展） |

### 推荐第三方开源 Skills（按 Pack 隔离安装，不入库）

每个 Pack 的可选外部开源 Skill 统一声明在 `packs/<pack>/vendor-skills.json`，本机安装到根目录 `.local/vendor-skills/<id>/`（`.gitignore` 已忽略、不污染全局技能目录与其他 Pack）：

| Pack | Skill ID | 上游 GitHub 仓库 | 用途 |
| --- | --- | --- | --- |
| `coding` | `mattpocock-skills` | [mattpocock/skills](https://github.com/mattpocock/skills) | 精选 4 项工程技法：`grilling`、`codebase-design`、`diagnosing-bugs`、`writing-for-agents`（`subpaths` 精准检出） |
| `coding` | `cursor-pstack` | [cursor/plugins · pstack](https://github.com/cursor/plugins/tree/main/pstack) | 精选 4 项工程技法：`tdd`、`blast-radius`、`correct`、`in-your-own-words`（`subpaths` 精准检出） |
| `coding` | `jstack-ui-diff` | [stablyai/jstack · ui-diff](https://github.com/stablyai/jstack/tree/main/skills/ui-diff) | 前端 UI 改前/改后交互式截图对比审查（`ui-diff` + 本地对比器，`subpaths` 精准检出） |
| `media` | `humanizer-zh` | [op7418/humanizer-zh](https://github.com/op7418/humanizer-zh) | 中文去 AI 腔与自然行文打磨 |
| `media` | `baoyu-skills` | [JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills) | 精选 10 项视觉与素材采集能力：封面、插图、信息图、架构图、Markdown 转 HTML、生图、压图，以及 URL/YouTube/播客逐字稿采集（`subpaths` 精准检出） |

```sh
# 预览并按 Pack 安装（只写入 .local/vendor-skills/，已存在默认跳过；加 --update 显式更新）
python3 scripts/sync_vendor_skills.py --pack coding --dry-run
python3 scripts/sync_vendor_skills.py --pack coding

# 检查当前 Work 所属 Pack 的第三方 Skill 本机就绪状态（只读，绝不自动下载）
./wf doctor --local
```

---

## 5 分钟手动上手 / 命令行用法

**前置环境**：macOS / Linux，Python 3.10+，Git（核心框架零第三方依赖，仅依赖 Python 标准库与 Git；业务验收按需接入项目工具）。

### 第 1 步：下载仓库并打开 AI 工具

```sh
git clone https://github.com/isMxy0934/code-home-repo.git
cd code-home-repo
```

在仓库**根目录**打开你常用的 AI 工具（自动读取根目录 [AGENTS.md](AGENTS.md) 与 `.agents/skills/`）。

> **多目录工作区提示**：如果 AI 工具开启了目录沙箱限制，建议把需要读写的业务代码仓或素材目录一并加入工作区。

### 第 2 步：在仓库内直接对话触发引导（或用 CLI 初始化）

已手动克隆到本地并在仓库根目录打开 AI 后，也可直接发送下面这句话触发 [`wf-onboarding`](.agents/skills/wf-onboarding/SKILL.md) 引导技能：

```text
我是第一次使用 Home Repo，请阅读项目说明，带我完成初始化。
先了解我的项目类型（软件研发 coding、学习/调研/轻量事项 general，或自定义领域包），帮我确认 Work（工作空间）名称、领域 Pack、本地仓库或目录路径及读写权限，再调用 ./wf init 生成配置并验证生效。
```

*（如果你习惯命令行，也可以直接跑下面 3 行：）*

```sh
# 1. 3 秒沙盒体验完整闭环（不修改本地目录）
./wf demo

# 2. 初始化软件研发工作空间（coding Pack，单仓/多仓均适用）
./wf init acme --repo-path backend=/path/to/api --ref-path web=/path/to/web

# 3. 或初始化通用轻量工作空间（general Pack，支持无仓或挂载本地目录）
./wf init study --pack general --no-repo --dir-path notes=/path/to/notes
```

---

## 日常怎么用（直接说人话）

| 你想做什么 | 直接告诉 AI | 后台触发的能力 |
| --- | --- | --- |
| **盘清模糊需求 / 选题** | 「先拷问我，盘一下这个方案 / 选题」 | `wf-grill` |
| **落盘或盘点方案 / 大纲** | 「保存方案」/「盘点一下陈旧 plan」 | `wf-plan` |
| **研发开工与门禁** | 「建个分支开始做这个需求」/「跑门禁」 | `wf-develop` + `wf-test` + `./wf gate run` |
| **多轮独立代码盲审** | 「做一轮独立盲审」 | `./wf context --view review` + `wf-code-review` |
| **批量选题与风格萃取** | 「围绕 XX 话题给 5 个切入角度」/「把这几篇样本抽成一个风格 skill」 | `media-ideate` / `media-style-extract` |
| **内容定稿、配图与签收** | 「按大纲出正文并给配图方案」/「正文定了出图打包」/「批准签收」 | `media-draft` + `media-produce` + `media-check` + `./wf task signoff` |
| **查数 / 排障 / 日志巡检** | 「查下为什么超时」/「跑一次日志巡检」 | `wf-investigate` / `wf-inspect` |
| **跨会话 / 跨工具交接** | 「看看还有哪些任务没完成」/「接着昨天继续做」 | `./wf dashboard` / `./wf context --task <ID>` |
| **事后补录上线结果** | 「PR #1521 已合入且 prod 验收通过，补录一下」 | `./wf task deliver` / `./wf verify record --env prod` |
| **收尾、清理与复盘** | 「把这个任务收尾」/「复盘一下最近的工作流」 | `wf-finish` / `wf-cleanup` / `wf-retro` |

---

## 系统架构与职责分工

```mermaid
flowchart TB
    U["人 · 目标、决策、授权与签收"] --> AI["可替换的 AI Agent（Codex / Claude Code / Cursor / Antigravity…）"]
    AI --> CTX["./wf context（个人规则 · Pack 规则 · Work 规则 · 能力目录 · 工作记忆）"]
    CTX --> CORE["微内核 · Work / Resource / Record / FTS5 / Guard / Signoff"]
    CORE --> P1["Pack: coding（Worktree · Gate · 盲审 · Env）"]
    CORE --> P2["Pack: general / 自定义扩展（轻量记忆 · 可选产物签收）"]
    P1 --> B1["业务代码仓库"]
    P2 --> B2["本地学习 / 调研 / 创作目录"]
    CORE --> EV["Feedback / Retro Stats / wf-retro"]
    EV -.->|经人工确认后沉淀| CTX
```

| 层次 | 位置 | 负责什么 |
| --- | --- | --- |
| **微内核规则** | [AGENTS.md](AGENTS.md) | 跨领域通用铁律与安全权限红线（< 50 行，零领域噪音） |
| **领域 Pack** | `packs/<pack>/{workflow.json,rules.md,skills/}` | 领域规则、任务状态机、不可降级门禁与专属技能（按 Work 动态下发） |
| **Work 自治层** | `work/<Work>/config/{work.json,resources.json,rules.md}` | 本机资源路径、权限模式、项目专属红线与工具路由（`work/*` 永不进公开仓） |
| **CLI 与主存储** | `wf`、`scripts/workflow/`、`work/<Work>/{tasks,plans,...}/` | Markdown 主存储 + 自动只读降级 SQLite FTS5 索引 + 确定性门禁与自描述 `--help` |
| **Human** | 你本人 | 掌握目标决策、方案确认、人工签收、推送/发布授权与复盘改进审批 |

### 常用 CLI 速查

```sh
# 零污染体验、可视化驾驶舱 & 环境自检
./wf demo
./wf ui
./wf doctor --local

# 统一上下文 & 独立盲审视角（只读沙箱自动降级内存索引）
./wf context --work acme
./wf context --task "$TASK_ID"
./wf context --task "$TASK_ID" --view review

# 渐进式记忆读取（大纲 / 章节 / 批量摘要 / 历史多词检索）
./wf plan show "$PLAN_ID" --outline
./wf plan show "$PLAN_ID" --section "目标"
./wf issue show ISS-1 ISS-2 ISS-3
./wf search --resource backend --query "SearchQueryService 重构"

# 研发门禁与事后交付事实
./wf gate run backend /path/to/worktree --task "$TASK_ID"
./wf gate push backend /path/to/worktree --task "$TASK_ID"
./wf task deliver "$TASK_ID" --rev "$REV" --pr 1521 --note "prod 黄金用例全部通过"

# 非代码产物锁定与受管签收（须获用户明确批准）
./wf task advance "$TASK_ID" --stage reviewing --artifact drafts:ep01.md --rev "$REV"
./wf task signoff "$TASK_ID" --rev "$REV" --digest "$REVIEW_DIGEST"

# 全量离线回归
./scripts/check.sh
```

完整 CLI 契约、门禁细则与离线回测说明见 [docs/workflow.md](docs/workflow.md)。受管工作数据统一经 `./wf` 读写，当前运行边界为 `local-unenforced`；讨论方案、创建任务、通过检查或完成签收均不自动授予修改、提交、推送、发布或清理权限。
