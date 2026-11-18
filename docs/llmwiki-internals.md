# llmwiki 内部事实（2026-11-19 实测存档）

这些是我在本机 llmwiki 仓库和容器上**实测/读码**得到的事实，作为方案选型的依据。Codex 实现代理时以此为准；如对某项有疑问，可在 llmwiki 仓库复查（路径见文末）。

## 1. 部署现状

| 项 | 值 |
|---|---|
| 镜像 | `llmwiki:local`（local 模式） |
| 容器名 | `llmwiki` |
| 对外端口 | `127.0.0.1:3000 -> 3000/tcp`（Next.js Web） |
| 工作区挂载 | `~/WorkBuddy/2026-11-18-17-46-21/llmwiki-data -> /workspace` |
| 关键环境变量 | `MODE=local`, `WORKSPACE_PATH=/workspace`, `API_URL=http://localhost:3000/api` |
| 容器内进程（entrypoint 拉起 3 个） | uvicorn API `127.0.0.1:8000`；MCP local_server `127.0.0.1:8100`；Next.js `0.0.0.0:3000` |
| Next.js rewrite | `/api/:path* -> http://127.0.0.1:8000/:path*`；`/mcp -> http://127.0.0.1:8100/mcp` |

**关键**：Agent 访问的 `http://127.0.0.1:3000/mcp` 实际是 Next.js 把请求 rewrite 到容器内 `8100` 的 MCP server。代理后端 url 填 `http://127.0.0.1:3000/mcp`（宿主机视角）即可，不用碰 8100。

## 2. MCP 传输层

- 实现：`mcp.server.fastmcp.FastMCP`，streamable HTTP。
- local_server.py 里 `mcp.settings.host="127.0.0.1"`, `port=8100`，调 `run_streamable_http_async()`。
- **local 模式没有设置 `stateless_http=True`**（hosted 模式设了），所以是 **stateful**：客户端 POST initialize 后服务端返回 `Mcp-Session-Id` 头，后续请求要带这个头；响应可能是 `text/event-stream` (SSE)。
- 裸 GET `/mcp` 返回 406 是正常的；需要 `Accept: application/json, text/event-stream`。
- 结论：代理必须正确处理 session 头透传 / SSE 流，或对每个后端维持长连接 session。见 HANDOFF 第 5 节。

## 3. MCP 工具清单（实测 15 个）

来源：`mcp/tools/*.py` 与 `mcp/local_server.py` 的 `@mcp.tool`。

| 工具 | 第一参数是否 `knowledge_base` | 说明 |
|---|---|---|
| `ping` | 否 | 返回 pong |
| `guide` | 否 | 返回使用说明 + 可用 KB 列表（**需聚合改写**） |
| `list_knowledge_bases` | 否 | 返回 KB 列表（**需聚合**） |
| `create_knowledge_base` | 否 | local 模式下调了也只是返回现有 workspace，无实际意义 |
| `update_knowledge_base` | 是 | 改名会连带改 slug；local 下 slug=name |
| `read` | 是 | 读文档 |
| `search` | 是 | 全文/语义检索 |
| `create` | 是 | 建 wiki 页 |
| `edit` | 是 | 改 wiki 页 |
| `append` | 是 | 追加 |
| `delete` | 是 | 删文档 |
| `lint` | 是 | 规范检查 |
| `list_comments` | 是 | 评论 |
| `reply_to_comment` | 是 | 回复评论 |
| `add_source_from_url` | 是 | hosted 模式才有；local 未注册，转发时可能报未知工具，属预期 |

**路由规则由此得出**：带 `knowledge_base` 的工具 → 按参数值路由；`list_knowledge_bases` / `guide` → 聚合；`ping` → 本地直接回；`create_knowledge_base` → 可本地直接回一个说明。

## 4. 为什么 local 模式必须"每实例一个工作空间"

读码 + 查 SQLite 得出的硬证据：

- `shared/sqlite_migrations/0001_baseline.sql`：
  - `CREATE TABLE workspace (... UNIQUE(user_id))` — 一个用户只能一个 workspace。
  - `documents` 表**没有 `knowledge_base_id` 字段**，全库文档平铺，靠 `UNIQUE(relative_path)` 全局唯一。
  - 三个 activity 触发器里写死 `(SELECT id FROM workspace LIMIT 1)`。
- `api/services/local.py:74`：`SELECT ... w.name as slug` — **name 直接当 slug**，没走 hosted 的 ASCII slugify。
- `api/services/local.py:91` create()：见到已有 workspace 直接返回。
- `api/services/local.py:134` delete()：直接拒绝。
- `api/services/local.py:524`：注释明写 "Single workspace, nowhere to move to"。
- 前端 `web/src/components/kb/WikiSelector.tsx`：用 `!isLocal` 隐藏了 Create wiki / Delete。
- MCP `create_knowledge_base` 工具描述："In local MCP mode there is one workspace per server"。

## 5. 已踩过的坑（务必规避）

- **中文 slug 会搞崩 Web**：曾把工作空间 name 改成「AI智能弹幕」，因 local 下 name 即 slug，slug 变中文 → 前端 `/wikis/AI智能弹幕` 路由匹配失败（`k.slug === params.slug` 对不上），点开 workspace 报 "Wiki not found"。**已回滚为 `workspace`。**
- 结论：**路由键（slug / 工作空间 name / 实例对外标识）必须用 ASCII**，例如 `ai-danmaku`、`tianhe`。中文项目名只能写在 wiki 页面正文/overview 里。
- **macOS Docker bind mount 文件事件**不触发索引：llmwiki fork 已打补丁 `awatch(force_polling=True)`，重建镜像时保留。
- 引用解析器对带空格/连字符的中文文件名曾被 `\s+[-–—]\s+` 截断，`api/services/references.py` 与 `mcp/tools/references.py` 已修，保留。

## 6. 复现/参考路径

- llmwiki 源码：`~/WorkBuddy/2026-11-18-17-46-21/llmwiki`（固定 commit `4d887e8` + 上述补丁）
- 数据工作区：`~/WorkBuddy/2026-11-18-17-46-21/llmwiki-data`
- WorkBuddy MCP 配置：`~/.workbuddy/mcp.json`，当前 llmwiki 段为 `{"type":"http","url":"http://127.0.0.1:3000/mcp"}`
- 离线重建索引命令：
  ```bash
  docker stop llmwiki
  docker run --rm -u "$(id -u):$(id -g)" --entrypoint python \
    -v <data-dir>:/workspace llmwiki:local /app/llmwiki reindex /workspace --yes
  docker start llmwiki
  ```
