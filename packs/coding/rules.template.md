# {work} 项目专属规则

> 本文件由 `./wf init` 生成，记录该 Work 的代码风格、改动边界与工具路由；Agent 通过 `./wf work show` 或 `./wf task context` 自动读取。

## 仓库与改动边界
{resource_lines}

## 工具选择（按需替换为本项目实际工具）

| 使用场景 | 首选工具 | 备用方式与约束 |
| --- | --- | --- |
| 日志查询与巡检 | （如 Datadog / Grafana / CloudWatch） | 只读查询，限定服务、环境与时间窗 |
| 数据库查数 | （如只读数据库客户端 / 数据库 MCP） | 仅允许单条 SELECT 与普通 EXPLAIN，大表带 LIMIT |
| CI/CD 构建与部署 | （如 GitHub Actions / CircleCI / GitLab CI） | 优先官方 CLI 查状态，失败时再查日志 |
| 本地 / 远端 Web 验收 | （如内置浏览器 / Playwright / 授权浏览器） | 缺工具时明确报告阻塞，禁止自行安装或越权 |
