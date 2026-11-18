# 交接文档：MCP 感知式路由代理（给 Codex）

> Codex 请先完整读这份文档 + `README.md` + `llmwiki-internals.md`，再开始实现。
> 本项目的目标是产出一个可运行、可验收的代理；实现语言已选定 Python。
> 你（Codex）负责实现；WorkBuddy 负责最终验收。遇到需要取舍的地方，按本文"设计决策"节的结论走；若确需偏离，请在代码注释和最终报告里说明理由。

---

## 1. 一句话目标

写一个 MCP server，对外暴露**一个** streamable-HTTP 端点给 AI Agent，内部把每个工具调用按 `knowledge_base` 参数路由到**多个** llmwiki 实例之一，并把结果原样回传。让 Agent 只配一个 MCP 连接器就能操作多个项目知识库。

## 2. 已定的选型（不要重新论证，除非发现硬阻塞）

| 决策点 | 结论 | 理由 |
|---|---|---|
| 实现语言/框架 | **Python + 官方 `mcp` SDK (FastMCP)** | 本机已有 llmwiki 的 Python 环境可复用；官方 SDK 对 streamable HTTP / SSE / session 支持最完整 |
| 路由依据 | **`knowledge_base` 参数的值**（slug→url 映射） | llmwiki 所有业务工具本就以它为第一参数；Agent 侧零改动 |
| 通用 MCP 网关 | **不用** | 它们按工具名前缀路由，会改掉 llmwiki 的标准工具签名，破坏 `guide` 里的工作流 |
| 改 llmwiki 源码 | **不做** | 跨栈改动 + 数据迁移 + 永久跟上游冲突；多实例更干净 |
| 部署形态 | 一个独立 Python 进程/容器，绑 `127.0.0.1`，默认端口 **3100** | 不引入鉴权和公网面；与现有 3000 端口的 llmwiki 并存 |
| 配置 | YAML：`slug -> backend_url`，外加 default_slug | 加项目只改一行配置 |

## 3. 架构

```
        ┌──────────────────────────────────────────┐
        │  Agent (WorkBuddy) — 1 个 MCP 连接器     │
        │  url: http://127.0.0.1:3100/mcp           │
        └───────────────────┬──────────────────────┘
                            │ streamable HTTP (+session, SSE)
        ┌───────────────────▼──────────────────────┐
        │  llmwiki-mcp-proxy  (本项目的产物)        │
        │  - tools/list : 返回后端工具集            │
        │  - tools/call : 读 knowledge_base 路由    │
        │  - list_knowledge_bases / guide : 聚合    │
        │  - ping : 本地回 pong                     │
        └───┬──────────────────┬───────────────────┘
            │                  │             (每个后端一个长连接 session)
    ┌───────▼──────┐   ┌───────▼──────┐   ┌───────▼──────┐
    │ llmwiki #1   │   │ llmwiki #2   │   │ llmwiki #N   │
    │ slug=ai-     │   │ slug=tianhe  │   │ slug=...     │
    │ danmaku      │   │              │   │              │
    │ :3000/mcp    │   │ :3001/mcp    │   │ :300N/mcp    │
    └──────────────┘   └──────────────┘   └──────────────┘
```

数据流要点：
1. Agent 连代理的 `/mcp`。代理对 Agent 扮演**MCP server**。
2. 代理启动时读配置，对**每个**后端 URL 建立并保温一个 MCP **client session**（streamable HTTP）。
3. Agent 调工具 → 代理识别工具名：
   - 带 `knowledge_base` 的工具：取出该参数值 → 查映射拿到后端 → 用该后端的 client session 转发 `tools/call` → 把结果（含 SSE）回传给 Agent。
   - `list_knowledge_bases`：聚合所有后端的返回，产出统一列表。
   - `guide`：转发到 default 后端拿到指南正文，但把其中"可用 KB 列表"部分替换为聚合后的列表（或自己合成一段说明 + 聚合列表）；核心是让 Agent 先看到所有 slug。
   - `ping`：本地直接返回 `pong`。
   - `create_knowledge_base` / `update_knowledge_base`：local 模式下无实际意义，可本地返回友好说明（如"请用配置文件新增实例"），不要转发产生副作用。
   - 未知工具：返回清晰错误，不要静默吞掉。
4. 后端的 SSE 流式响应要**逐块透传**，不要等全部收完再发（见第 5 节）。

## 4. 配置文件

`config/backends.example.yaml`（已提供样例，运行时复制为 `config/backends.yaml`）：

```yaml
proxy:
  host: 127.0.0.1
  port: 3100
  default_slug: ai-danmaku

backends:
  ai-danmaku:
    url: http://127.0.0.1:3000/mcp
    description: AI智能弹幕
  tianhe:
    url: http://127.0.0.1:3001/mcp
    description: 天河AI小程序
```

约束：
- slug 必须 ASCII（小写字母/数字/连字符）。**严禁中文 slug**（见 `llmwiki-internals.md` 第 5 节，中文会搞崩 llmwiki Web 路由）。
- 所有 url 必须是 `127.0.0.1`（或 `localhost`），不要绑公网。

## 5. 技术难点与规避方法（重点）

### 5.1 双 session 管理
llmwiki local 的 MCP 是 **stateful** 的（`local_server.py` 未设 `stateless_http`）。所以：
- 对 Agent：代理自己发 `Mcp-Session-Id`，维护 Agent↔代理 的会话。
- 对后端：代理作为 client，must 先 `initialize` + `notifications/initialized` 拿到后端 session id，之后的 `tools/call` 带上它。
- 建议：启动时对每个后端各建一个长连接 session 并保活；某后端 session 失效时自动重建一次再重试。
- 注意不要把 Agent 的 session id 透传给后端，反之亦然——两套 session 独立。

### 5.2 SSE 流透传
streamable HTTP 的响应体可能是 `text/event-stream`。代理转发工具结果时：
- 用流式 HTTP client（如 `httpx.AsyncClient.stream`）读后端响应，按块写给 Agent。
- 保留 `Content-Type`、`Mcp-Session-Id` 等关键头。
- 不要 `await response.json()` 后再转发，会破坏流且可能超时。

### 5.3 工具清单一致性
代理对 Agent 暴露的 `tools/list` 必须与后端一致（工具名、参数 schema 都来自 llmwiki）。最简单可靠：从 default 后端拉取一次 `tools/list` 缓存；或读 llmwiki 源码里的工具定义生成。不要手写一份容易漂移的清单。

### 5.4 优雅降级
- 某后端不可达时：`list_knowledge_bases` 跳过它并在返回里注明；路由到它的调用返回明确错误，不影响其他后端。
- 配置里 slug 重复、url 非 loopback：启动时校验并报错退出。

## 6. 实施计划（分阶段，每阶段可独立验证）

**Phase 0 — 骨架**
- 项目结构、依赖（`mcp`, `httpx`, `pyyaml`, `uvicorn`）、`pyproject.toml` 或 requirements、`.env.example`、README 更新。
- 配置加载 + 校验。

**Phase 1 — 单后端透明转发（最小可用）**
- 代理起来，对 Agent 扮演 MCP server；只配一个后端。
- `ping` 本地回；`tools/list` 从后端拉；其余工具全部透明转发（带 session + SSE）。
- 验证：把 WorkBuddy 的 llmwiki url 临时指向 `:3100`，确认 `ping`、一次 `search` 正常。

**Phase 2 — 多后端路由 + 聚合**
- 实现 `knowledge_base` 参数路由、多后端 session 池。
- `list_knowledge_bases` 聚合、`guide` 聚合改写。
- 验证：配两个后端，对两个 slug 各调一次 `read`，确认落到正确实例。

**Phase 3 — 健壮性 + 部署**
- 后端失效降级、session 自动重建、超时、日志。
- `Dockerfile`/`docker-compose.yml`：多 llmwiki 实例 + 代理编排（端口 3000/3001/…/3100，各自独立 data 目录卷）。
- 更新 `README.md` 的运维说明。

**Phase 4 — 交接回 WorkBuddy**
- 提供最终配置样例、启动命令、验证步骤、已知限制。
- 在最终报告里给出：文件清单、如何验收、哪些地方做了取舍。

## 7. 验收环境现状（WorkBuddy 会提供/已具备）

- 当前只有一个 llmwiki 实例在跑：`127.0.0.1:3000/mcp`，工作区 slug = `workspace`（还没改成 `ai-danmaku`，验收前 WorkBuddy 会改）。
- WorkBuddy MCP 配置文件：`~/.workbuddy/mcp.json`，llmwiki 段当前为 `{"type":"http","url":"http://127.0.0.1:3000/mcp"}`。
- 验收时 WorkBuddy 会：把该 url 改为 `http://127.0.0.1:3100/mcp`，重启连接器，然后跑第 8 节清单。

## 8. 验收清单（Codex 实现完后，WorkBuddy 逐条验）

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 单连接器连通 | WorkBuddy 只配一个指向 `:3100/mcp` 的连接器，`ping` 返回 `pong` |
| 2 | 工具清单完整 | Agent 能看到 llmwiki 的标准工具（`guide`, `read`, `search`, `create`, `edit`, `lint`…），参数签名未被改名/加前缀 |
| 3 | 工作空间发现 | `list_knowledge_bases`（或 `guide`）返回合并列表，含所有配置的 slug（如 `ai-danmaku`, `tianhe`） |
| 4 | 精确路由 | 对 slug A 和 slug B 各调一次 `read`/`search`，结果分别来自对应实例，内容不串 |
| 5 | SSE/流正常 | 大文档 `read` 不超时、不截断 |
| 6 | 聚合容错 | 停掉一个后端，其他后端仍可用；列表标注不可用项 |
| 7 | 配置驱动 | 在配置里加第三个 slug，不改 Agent 连接器即可发现并访问 |
| 8 | 安全 | 所有监听地址都是 `127.0.0.1`；无进程绑 `0.0.0.0`；无新增鉴权/公网面 |
| 9 | 无中文 slug | 配置与返回里的工作空间标识全为 ASCII |
| 10 | 可复现启动 | 一条命令（compose 或脚本）能从零拉起代理 + 至少两个实例 |

## 9. Codex 完成后的交付要求

- 全部代码落在本仓库并 commit。
- README 更新为真实可用的安装/运行/配置说明。
- 最终报告里明确：实现了哪些 Phase、每个验收项的自我评估、已知限制、需要 WorkBuddy 配合的操作（如改 workspace name 为 ASCII slug）。
- 如发现本文某处事实与实际不符，指出并给出证据，不要默默绕过。
