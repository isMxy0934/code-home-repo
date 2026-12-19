# Home Repo

面向软件研发（Coding）的个人多仓库多 Agent 工程中枢。

把多仓库上下文、隔离开发、独立盲审、确定性测试门禁、真实验收与复盘自进化收敛到一个轻量、本地自托管的仓库里——让 AI Agent 用更少的工具调用、更少的上下文和更少的人工救场，交付更可信的代码。

---

## 为什么做 Home Repo

多仓库 + 多 Agent 并行开发时，最常见的三个失控点：

1. **上下文分散**：跨仓路径、分支规范、环境启动、工具防踩坑散落在各处，换个新会话就要重新解释一遍。
2. **缺少确定性刹车**：单靠 Prompt 约束，Agent 容易跳测试、自写自评、拿错版本当通过，甚至越权推送。
3. **经验留不下来**：同类环境报错和流程卡点反复出现，改了规则又不知道到底是提效还是变重。

Home Repo 的解法很克制：**常驻规则压到极薄（≤ 90 行）**，把工程方法放进按需加载的 Skills，把状态、校验和权限边界交给确定性 CLI（`./wf`），把高频卡点持续下沉到脚本与自动化测试。

---

## 整体架构：它如何工作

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
| **全局入口与红线** | [AGENTS.md](AGENTS.md)、[.agents/rules/core-workflow.md](.agents/rules/core-workflow.md) | 最小常驻入口、权限边界与通用红线 |
| **工程方法（Workflow Skills）** | `.agents/skills/wf-*/SKILL.md` | 澄清、方案、开发、盲审、测试、验证、巡检、收尾、清理与复盘 |
| **业务验证剧本（Verification Skills）** | `work/<Work>/env/<repo>/verification/` | 经过实跑与零上下文复验的功能级启动、造数、操作、断言与清理指南 |
| **确定性工具箱** | `wf`、`scripts/workflow/`、`scripts/` | 统一 CLI、Markdown 主存储 + SQLite 索引、Worktree 与推送门禁、自检与遥测 |
| **独立工作空间（Work）** | `work/<Work>/` | 按公司、产品域或副业隔离的多仓空间，统一管理其下多个协同仓库清单、共享规则（`config/rules.md`）、环境脚本与跨仓工作记录 |
| **本机状态（不进 Git）** | `.local/`、`tmp/cache/sqlite/` | 门禁凭据、复盘会话队列、脱敏遥测事件、UI 验收图文报告与可重建索引 |

---

## 平时怎么用（端到端工作流）

直接用自然语言跟 Agent 对话即可，不需要手背命令：

| 你想做什么 | 你可以这样说 | 触发的能力 | 实际发生什么 |
| --- | --- | --- | --- |
| **盘清模糊需求** | 「先拷问我，盘一下这个跨仓方案」 | `wf-grill` | 先读多仓真实源码，沿决策树追问边界与取舍直到收敛 |
| **落盘或盘点方案** | 「保存方案」/「盘点一下陈旧 plan」 | `wf-plan` | 按可独立验证的行为拆阶段，或对照 Git 只读盘点进度 |
| **开工写代码** | 「建个分支开始做这个需求」 | `wf-develop` + `wf-test` | 建独立 worktree，先复现、小步实现 + 定向测试自修 |
| **盲审与门禁** | 「盲审一下 diff 并跑门禁」 | `wf-code-review` + `./wf gate run` | 独立无上下文 subagent 盲审 + 实跑单测/集成测试/Lint 门禁 |
| **本地 / 远端真实验收** | 「本地验一下这个功能并出截图报告」 | `wf-verify-local` / `wf-verify-remote` | 复用 Verification Skill 实操断言，落脱敏 Verify 摘要与 `.local/reports/` 图文报告 |
| **沉淀验证能力** | 「给这个功能沉淀一份 Verification Skill」 | `wf-create-verification` | 编写剧本 + 实跑正反例 + 独立零上下文复验 |
| **推送与盯 CI** | 「推分支提 PR 并盯 CircleCI」 | `./wf gate push` + `wf-deploy` | 核验门禁凭据后精确推送已测 SHA，用 `gh api` 查构建并定位失败 |
| **查数 / 排障 / 巡检** | 「查下为什么超时」/「跑一次日志巡检」 | `wf-investigate` / `wf-inspect` | 全程只读按项目工具路由查库/查日志，异常查重后按授权登记 Issue |
| **收尾与回收环境** | 「把这个任务收尾」/「清理旧工作树」 | `wf-finish` / `wf-cleanup` | 核验合入与证据后关单归档，按授权回收 worktree、分支与本地报告 |
| **自我进化复盘** | 「复盘 Home Repo」 | `wf-retro` | 汇总 `./wf retro stats` + 反馈 + 会话记录，经你确认后下沉改进 |

---

## 核心设计机制

### 1. 多工作空间隔离（Work）
**Work 是一个独立工作空间（Space）**，通常按公司、产品域或个人副业划分，**一个 Work 下统一管理多个协同开发的代码仓库**（而不是一个仓库建一个 Work）：

```text
Home Repo（工程中枢）
 └── work/<work-name>/      ← 独立工作空间（例如 acme、ecommerce、side-lab）
      ├── config/           ← 该空间下协同的多个仓库（backend / admin / web / mobile…）与共享规则
      ├── env/              ← 单仓/跨仓本地联调环境与验证剧本
      └── tasks/ plans/ …   ← 跨多个仓库协同推进的任务、用例与验收证据
```

不同 Work 彼此完全隔离，可以使用相同仓库别名（如各自都有 `backend`、`web`）互不干扰，接入新空间无需改动任何框架脚本或全局 Skill。

### 2. 按风险分级（`light` / `standard`）
交付要求由 `./wf task context` 与 `./wf task check` 统一推导，避免一刀切的流程仪式：
- **单仓低风险（`light`）**：保留 Task、独立 Worktree、门禁与代码审查，默认免 Plan、免 Case、免额外签收。
- **普通跨仓（`standard`）**：保留每仓门禁、跨仓审查、兼容性验证与签收，仅 `cross_repo` 不强制 Plan。
- **高风险变更（`standard`）**：涉及数据迁移、鉴权、关键交易、破坏性协议、多阶段发布或生产观察时，强制要求已确认 Plan、固定版本用例及对应验证证据。

### 3. 门禁与审查解耦
- **审测可并行或先审后测**：代码审查绑定各仓提交 SHA、比较基线与策略范围；同版本重跑门禁保留有效审查，变更提交或基线自动失效。
- **确定性推送门禁**：`./wf gate run` 校验清洁工作树、全部 `testPhases` 实跑通过数 > 0 且无跳测；`./wf gate push` 仅推送已验证的精确 SHA（不强推、不装 Git Hook，原生 `git push` 不受其拦截）。
- **观察期解耦工作树**：进入生产观察并固定部署事实后，清理本地开发 worktree 不再导致门禁过期。

### 4. 信任倒金字塔与三层轻量 Eval 刹车
高频问题优先下沉：**业务仓代码与测试 → 确定性工具（Gate / Doctor / check.sh）→ 零上下文 Verification Skills → Workflow Skills → 人工决策与授权**。

同时为工作流自身的演进配备三层低成本 Eval 刹车（防止“越改越重”或悄悄退化）：
1. **静态与契约 Eval**：`./scripts/check.sh` 并行执行全量单测、Work 配置完整性校验以及全部文档/Skills 与 CLI 子命令/参数的漂移检查。
2. **被动脱敏遥测**：`./wf` 失败、`gate run` 与 `task complete` 自动向本机 `.local/retro/events.jsonl` 追加脱敏结构化事件（0 Token、0 人工）；`./wf retro stats` 汇总高频报错、缺口复发率、`gate` 通过率与平均 `rev` 轮次。
3. **独立裁判**：代码审查强制独立无上下文盲审，重要 Verification Skill 定稿前须由全新零上下文子 Agent 实跑复验，禁止同一 Agent 自评。

---

## 快速开始（5 分钟上手）

```sh
# 1. 零污染 3 秒体验完整闭环（不修改本地 work/）
./wf demo

# 2. 环境自检（空白仓库与已配置 Work 均可直接运行）
./wf doctor

# 3. 为你的公司 / 产品域 / 副业起一个 Work 名，并一次挂载多个协同仓库
./wf init acme --repo-path backend=/path/to/your-backend --ref-path web=/path/to/your-frontend
./wf --work acme doctor --local
```

### 日常常用操作

```sh
# 1. 全量离线回归与本机严格自检
./scripts/check.sh
./wf doctor --local --strict

# 2. 日常进场：查看待办与超期陈旧项、项目规则与仓库路径
./wf dashboard
./wf work show
./wf task context <TASK-ID>

# 3. 门禁与受检推送（已提交改动后在 Home Repo 根目录运行）
./wf gate run backend /path/to/worktree --task "$TASK_ID" --module search --review pass
./wf gate check backend /path/to/worktree --task "$TASK_ID"
./wf gate push backend /path/to/worktree --task "$TASK_ID"

# 4. 套件展开、验证剧本与复盘遥测
./wf suite show <suite-name> --version 1 --expand
./wf env show guide
./wf retro stats --days 14
```

完整 CLI 契约、分级细则与离线回测说明见 [docs/workflow.md](docs/workflow.md)。受管工作数据统一经 `./wf` 读写，未启用操作系统级隔离，创建任务或通过测试均不自动授予修改、推送、发布或清理权限。

---

## 新工作空间（Work）与仓库接入清单

先确定本次要接入的仓库属于**已有 Work**（同一产品线/公司协同开发），还是需要新建一个**独立 Work**（不同公司或个人副业）。新建工作空间推荐直接运行 `./wf init`，主动指定 Work 名称并挂载其下的多个协同仓库：

```sh
./wf init acme --repo-path backend=/path/to/api --repo-path admin=/path/to/admin --ref-path web=/path/to/web
```

也可在 `work/<Work>/` 下手动维护或向已有 Work 追加仓库：

1. **`work/<Work>/config/repos.json`**（权限边界配置）：配置 `baseDir`、`worktreeBaseDir`、`branchPolicy` 与 `repos`（别名、`active`/`reference` 权限、本地路径、远端地址、默认分支、上下文文件及 `testPhases`）。
2. **创建 Work 或追加仓库**：运行 `./wf work create <Work> --repo <alias1> [--repo <alias2>]` 生成 `work/<Work>/config/work.json`；后续追加用 `./wf --work <Work> repo register <alias> --rev <N>`。
3. **`work/<Work>/config/rules.md`**（可选）：记录该项目的代码风格约束、改动边界与工具路由；Agent 通过 `./wf work show`、`./wf work rules` 或 `./wf task context` 自动读取。
4. **`work/<Work>/env/<repo-name>/`** 与 **`work/<Work>/env/README.md`**（按需）：补充本地启停/测试封装（`local/start.sh`、`local/test.sh`）、功能验证剧本（`verification/<feature>/SKILL.md`）及服务日志配置（`config/logs.md`）；该项目专属环境单测可放在 `work/<Work>/tests/test_*.py`，由 `./scripts/check.sh` 自动发现执行。

按需在 `work/<Work>/config/work.json` 中补充 `risk_paths`、`env.<alias>.treeArg`、`env.<alias>.url` 与 `env.cross-repo.members`，完成后运行 `./wf --work <Work> doctor --local --strict` 与 `./wf --work <Work> status` 核验。

### 框架与个人数据分离提示
所有项目配置、环境适配与工作记录均收敛在 `work/<Work>/` 下（框架代码与 `tests/` 零依赖业务数据）。多人协作维护框架时，可将公开框架仓作为根目录，将自己的私有数据仓挂载在 `work/` 下独立管理版本与备份。

### 多目录工作区提示
若使用的 AI 编程工具存在目录沙箱限制，建议将目标 Work 的 `baseDir`（或主力业务仓）与 `home-repo` 一并加入工作区，便于跨仓读写。
