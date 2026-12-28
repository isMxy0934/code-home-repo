# General Pack（通用轻量底座）

`packs/general/` 是 Home Repo 内置的**通用轻量工作底座**，零冗余仪式、无需 Git 仓库/测试门禁/代码盲审，适合在低摩擦下沉淀跨会话进度与客观结论。

## 适用场景与 Pack 分工
- **适用 `general`**：学习专题、技术/实验预研、读书与知识整理、跨会话个人项目追踪，以及尚未固化硬规矩的新领域试点。
- **与专用 Pack 的分工**：
  - `coding`：强绑定 Git 仓的软件工程生产交付（独立 worktree、本地/远端测试门禁、无上下文盲审）；
  - `media`：纯图文内容创作与发布（大纲确认、双视角盲审、产物快照锁定与人工签收）；
  - `training`：个人体能/健身训练教练与晨报复盘（只读事实核对、零外部写入）。
- **演进路径**：新领域一律先在 `general` 跑通；仅当真正沉淀出必须程序化卡死的硬门禁或专属技能时，再拆为独立 Pack（或升级到 `coding`）。

## 任务模型与结案流程
- 默认任务类型 `work`（`requires_resource: false`，单一阶段 `active`），支持 `Idea`、`Plan`、`Task`（含 DAG 依赖）、`Issue`、`Verify`、`Retro`。
- 结案仅检查无未解除阻塞（`no_blocker`）与已填写客观结论（`conclusion`）：
  ```bash
  ./wf --work study task create --title "完成第一阶段实验调研"
  ./wf --work study task complete TASK-xxxxxxxxxxxx --rev 1 --conclusion "已验证方案 A 与 B 的对比结果..."
  ```

## 初始化示例
- **无目录 / 无代码仓模式**（纯跨会话台账与进度沉淀）：
  ```bash
  ./wf init study --pack general --no-repo
  ```
- **挂载普通本地目录**（读写笔记目录 + 只读参考资料目录）：
  ```bash
  ./wf init study --pack general \
    --dir-path notes=/path/to/study-notes \
    --ref-dir-path refs=/path/to/reference-materials
  ```
