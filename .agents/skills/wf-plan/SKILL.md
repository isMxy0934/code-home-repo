---
name: wf-plan
description: "方案编写与盘点：编写分阶段实施方案或非代码蓝图（大纲/脚本），或对照真实交付证据只读盘点已有方案进度。用于「保存方案」「保存大纲」「盘点 plan」「检查哪些阶段已交付」。"
---

# 方案编写与进度盘点（`wf-plan`）

方案归档与任务收尾交给 `wf-finish`。执行前先看 `./wf context` 返回的 `pack` 与 `skills` 目录（例如 `media` 的 `media-draft`），按当前 Pack 语境组织正文结构。

---

## 模式 A：保存与落盘方案

### 触发条件
- **必须落盘并确认**：
  - `coding` 高风险 `standard`（数据迁移、鉴权、关键交易、破坏性协议、多阶段发布等）；
  - 非代码 Pack 中 `enter_guards` / `complete_guards` 要求 `confirmed_plan` 的任务（如 `media/content` 的大纲与脚本）。
- **人工触发**：用户明确指示（如说**「保存方案」**、**「写入 plan」**、**「保存大纲/脚本」**）时立即执行。
- **可省略**：`coding` 单仓低风险（`light`）或纯增量兼容普通跨仓（仅 `cross_repo`），以及非代码轻量任务（如 `media/quick`）。
- **按可验证行为拆分**：需要拆阶段时，按**可独立验证的可见结果**切分阶段与验收点，不按无闭环的技术层硬拆；1 个 `Plan` 仅覆盖 1 个可独立封版与归档的阶段，远期探索方向先记入 `Idea`。

### 执行步骤
1. **整理方案内容（设计层 YAGNI 过滤）**
   - 若需求、选题或关键取舍仍模糊，先走 **`wf-grill`** 沿决策树拷问收敛后再起草。
   - 若已在对话中讨论定稿，直接提炼共识；若需起草：`coding` 按 `./wf work show` / `./wf repo resolve <alias>` 核对真实源码与下游参考仓兼容性；非代码 Pack 按 `./wf resource list` 与 `rules.md` 核对风格红线与素材结构。
   - 起草时把好**威胁边界与垂直切片关**：方案第 1 节写清 3 问威胁评估结论（真实暴露面 / 已有平台防线 / 最大爆炸半径）与 Non-goals；三问用于辅助取舍（保留必要的纵深防御与合规/高后果防护例外），将低 ROI 假设性加固与多余抽象层砍入 Non-goals；复杂需求优先拆为**可独立运行验证的端到端垂直切片**（Tracer Bullet），避免先水平铺完百文件再联调。
2. **保存与修订**。先用 `./wf plan list --query <关键词>` 和 `./wf plan show <ID>` 查重。通过 `./wf plan create --input -` 起草，正文用 JSON 的 `body` 字段：`coding` 包含背景、威胁边界与 Non-goals、仓库契约、垂直切片阶段、验收、风险和回退；非代码 Pack 按 `skills` 目录中的对应能力（如大纲、结构、素材清单与验收点）组织。可用 `--link` 关联来源。
3. **单轮双向复核与确认交接**。
   - **方案盲审默认 1 轮**（仅整体架构推翻才补第 2 轮，避免滚动 4–5 轮）；复核必须双向输出——既核实源码/约束硬伤，又显式标出「超出真实威胁边界、可砍入 V2 的过度防御设计」。
   - **主 Agent 拒收权**：收到方案复核意见后不来者不拒；凡无法通过 3 问威胁评估的低 ROI 假设性加固，**默认拒绝并记入 Non-goals**，交由 Owner 拍板取舍。
   - 明确采纳后使用 `./wf plan confirm` 固定版本。修改用 `./wf plan revise --section <二级标题> --input -`，实质修改重新确认。执行进度交给 `./wf task link` 与 `./wf task advance`，不重复维护阶段表。

## 模式 B：只读盘点

从 `./wf dashboard`（重点关注 `stale` 长期停滞草稿）、`./wf plan list` 和 `./wf plan show` 的反向关联定位 Task，按需用 `./wf context --task <ID>` 了解阶段。`coding` 对照 `./wf repo resolve`、远端提交、PR、契约与部署证据；非代码 Pack 对照 `artifact_digest`、`verify` 与人工签收状态，区分已交付、部分完成、待废弃与无法核实。仅盘点时不写，归档交给 `wf-finish`。
