---
name: media-review-metrics
description: "发布后数据复盘（media Pack · observing 阶段）：记录发布后的脱敏表现摘要（完播/阅读/互动/读者反馈），沉淀有效经验供 wf-retro 迭代风格手册与质检清单。"
---

# 发布后表现复盘（`media-review-metrics`）

## 目标
把作品发布后的真实反馈转化为下一期创作的可复用经验，持续提升内容质量与频道一致性。

## 执行步骤
1. 运行 `./wf task context <ID>` 确认对应作品与原选题假设。
2. 收集发布后 24h～7d 的关键观察摘要（如完播率、点击率、高频评论提问、读者指出的模糊点），只保留脱敏结论。
3. 将值得跨期复用的发现登记到 `./wf feedback record --title <摘要>`（例如“开场 15 秒信息密度偏高导致跳出”或“对比图明显提升收藏”），留待 `wf-retro` 统一沉淀进风格手册 `rules.md` 或 `Case` 质检清单。
4. 复盘完成后返回 `reviewing` 或按流程结案。
