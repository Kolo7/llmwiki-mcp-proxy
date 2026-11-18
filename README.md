# llmwiki-mcp-proxy

一个"感知式" MCP 路由代理，让 AI Agent **只用一个 MCP 连接器**，就能访问本机多个 llmwiki 实例（每个实例 = 一个项目的工作空间）。

## 背景与问题

- 本机用 Docker 跑了 llmwiki（local 模式），目前一个实例、一个工作空间。
- llmwiki 的 local 模式是**硬性单工作空间**：数据库 `workspace` 表有 `UNIQUE(user_id)`，`documents` 表没有 `kb` 归属字段，前端也在 `!isLocal` 时隐藏了创建/切换 KB 的 UI。所以"一个实例多工作空间"必须改 llmwiki 源码 + 数据迁移，不划算。
- 多个项目 → 多个 llmwiki 实例（每个独立 DATA 目录 + 端口）是更干净的路，但那样 Agent 里要配多个 MCP 连接器，用户不喜欢。
- **本项目的解法**：在多实例前加一层 MCP 代理。Agent 只连代理（单一连接器），代理读每个工具调用里的 `knowledge_base` 参数决定转发到哪个实例。因为 llmwiki 的所有业务工具本来就把 `knowledge_base` 当第一个参数，这个路由键是天然存在的，Agent 侧**工具名、参数、工作流一个字都不用改**。

## 目标（Definition of Done）

1. Agent 侧只保留一个 MCP 连接（指向本代理的 `/mcp`）。
2. Agent 调 `guide` 能先看到一个合并后的工作空间列表（如 `ai-danmaku`、`tianhe`），再带对应 `knowledge_base` 参数调用 `read`/`search`/`create` 等工具。
3. 代理按 `knowledge_base` 精确路由到对应 llmwiki 实例，结果原样回传。
4. 新增一个项目 = 在配置里加一行 slug→url 映射，Agent 连接器不动。
5. 所有服务只绑 `127.0.0.1`，不引入任何鉴权/公网暴露面（沿用 llmwiki local 的安全模型）。

## 明确不做的（Non-goals）

- 不改 llmwiki 源码、不碰它的 SQLite 数据。
- 不用"按工具名前缀路由"的通用 MCP 网关（会破坏 llmwiki 标准工具签名，导致 `guide` 的工作流失效）。
- 不做鉴权、不做公网访问、不做多用户。

## 文档索引

- **[docs/HANDOFF.md](docs/HANDOFF.md)** — 交给 Codex 的核心交接文档：选型、架构、分阶段实施计划、每个坑的规避方法、验收标准。**Codex 请先读这份。**
- **[docs/llmwiki-internals.md](docs/llmwiki-internals.md)** — 实测得到的 llmwiki 内部事实（工具清单、MCP 传输细节、容器部署参数、local 单工作空间的证据），作为方案依据存档。
- **[config/backends.example.yaml](config/backends.example.yaml)** — 后端实例映射配置样例。

## 我（验收方）会检查什么

见 [docs/HANDOFF.md](docs/HANDOFF.md) 第 8 节"验收清单"。核心是：WorkBuddy 里单连接器能 `ping` 通、`list_knowledge_bases` 返回合并列表、对两个不同 slug 的 `read`/`search` 分别落到正确实例且内容正确、中文项目名不出现、无任何端口绑到 `0.0.0.0`。

## 状态

- [x] 项目初始化、git 仓库、交接文档（由 WorkBuddy 完成）
- [ ] 代理实现（由 Codex 完成）
- [ ] 验收（由 WorkBuddy 完成）
