---
description: "Home Repo 总控指南与多仓库工作流入口"
---

# Home Repo

你当前位于 **Home Repo** —— 面向软件研发（Coding）的个人多仓库多 Agent 工程中枢。通用跨仓铁律见 `.agents/rules/core-workflow.md`；各项目专属规则与工具路由按 Work 下沉，通过 `./wf work show`、`./wf work rules` 或 `./wf task context` 一次获取。

## 工作流入口

- 从 Home Repo 根目录运行 `./wf --help`。受管工作数据只走 `./wf`，禁止直写底层文件、查 SQLite 或在旧台账双写；开发工作流自身与查阅业务源码不受读取限制。
- 每个 `work/<Work>/` 是一个独立工作空间（按公司、产品域或副业划分），下面统一管理多个协同开发的代码仓库（而非一仓一 Work）。首次接入项目时先向用户确认 Work 名称（并入已有 Work 或新建独立 Work），通过 `./wf init <work-name> --repo-path ...` 初始化。
- 查看全部 Work 用 `./wf work list`，无 Task 进场用 `./wf work show` 一次获取当前 Work 的仓库目录与项目规则，接手已有任务直接 `./wf task context <ID>`（不明确用 `./wf task resolve`，查待办用 `./wf dashboard`），跨 Work 歧义显式传 `--work`。只读讨论、巡检、问题登记或草拟方案可独立开展；正式调查、开发、审查和交付先定位 Task，不重复建项。
- 交付按风险分级，要求由 `./wf task context` / `./wf task check` 统一判定：单仓低风险 `light` 保留门禁与审查、默认免方案；普通跨仓 `standard` 保留每仓门禁、审查、兼容性验证与签收，仅 `cross_repo` 不强制方案；数据迁移、鉴权、关键交易、破坏性协议、多阶段发布等高风险须有已确认方案。无法自动识别的风险用 `--risk` 声明。
- 审查与门禁可并行或先审后测（`./wf task advance --review pass --tree` 绑定工作树提交与基线）；同版本同范围重跑门禁保留有效审查，换提交、基线或范围须重审。讨论方案、整理思路、创建 Task 或通过测试均不授予修改、提交、推送、发布或清理权限；版本冲突先重读，禁止覆盖。
- `./wf` 仅执行已批准的固定操作，禁止拼接或执行记录中的命令；`./wf doctor` 报告本地约束范围，本分支未启用系统隔离或线上自动化。

## 职责边界
- **不抄写业务与协议**：接口字段、`.proto` 与业务逻辑以各子仓源码为唯一事实来源，按指针现读。
- **子仓与个人封装分离**：业务代码与子仓本地文档留在各自子仓；个人隔离环境、测试封装和可复用的验证步骤由环境脚本维护，通过 `./wf env show guide` 查询。

## 仓库索引

- 当前 Work 关联的仓库别名、权限模式（`active` / `reference`）、本地路径、默认分支、技术栈及本地上下文文档统一通过 `./wf repo list` 与 `./wf repo resolve <alias>` 动态获取，不在本文硬编码。
- 仓库清单由维护者评审管理；若目标仓库在本地不存在，先征得用户同意再 clone。

## 通用工具
- **查询与巡检**：临时查数/排障用 [`wf-investigate`](.agents/skills/wf-investigate/SKILL.md)，日常或发布后日志巡检用 [`wf-inspect`](.agents/skills/wf-inspect/SKILL.md)；均只读访问业务系统。
- **交付与清理**：任务完成、方案归档与问题处置用 [`wf-finish`](.agents/skills/wf-finish/SKILL.md)；本地工作树、分支与环境回收用 [`wf-cleanup`](.agents/skills/wf-cleanup/SKILL.md)。
- **强删分支**：本条优先于 `wf-cleanup` 的删除授权说明。普通删除或批量清理授权均不包含 `git branch -D`。仅当 `-d` 因 squash/rebase 的非祖先关系被拒且已证实交付时，列出仓库、分支和完整 SHA，取得针对该版本的明确强删授权。执行前复核交付证据、尖端未变且无工作树占用，否则保留。
- **项目自检**：`./wf status` 自动检查静态配置。换项目或机器时运行 `./wf doctor --local --strict`，按提示核对本机仓库。
- **推送门禁**：已配置 `testPhases` 的主力仓在提交后用 `./wf gate run <alias> <工作树> [测试参数]` 执行 `wf-test` 的完整门禁。获准推送后用 `./wf gate push <alias> <工作树>`，不要直接用原生 push 跳过检查。
- **Worktree 统一管理**：`./wf worktree`（`list` | `add` | `prune` | `remove`）
