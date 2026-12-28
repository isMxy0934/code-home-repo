# Coding
- **L0**: 文档/规则/低风险微修免 Task/盲审,最小校验交付。
- **L1(light)**: 单仓低风险用 worktree,免盲审(`rounds.light=0`),支持 `--unit-only`。
- **L2(standard)**: 跨仓/迁移/契约/鉴权/核心/生产观测须全量门禁+盲审(`--view review`)+验收。
- **红线**: 只读禁 worktree;跨仓先提供方后消费方;推送走 `gate push`,上线补 `deliver`/`verify`;禁 `git branch -D`(-d 被拒列 SHA 授权);`vendor` 不覆盖红线。
