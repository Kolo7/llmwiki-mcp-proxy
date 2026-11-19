# llmwiki-mcp-proxy

通过一个 MCP 连接器路由并管理一组本机 llmwiki 实例。Agent 始终连接 **`http://127.0.0.1:3100/mcp`**。原来的 `read`、`search`、`create`、`edit` 等工具名和参数保持不变；新增五个实例管理工具。

## 当前三实例环境：升级并接管

在**仓库根目录**执行一次：

```bash
cd ~/Documents/src/llmwiki-mcp-proxy
docker compose up -d --build --no-deps --wait proxy
docker compose logs --tail=40 proxy
```

这只重建代理，保留正在运行的 `llmwiki` / `llmwiki-tianhe` / `llmwiki-aidanmaku`，不重建原实例、不改原数据路径。首次启动从 `config/backends.yaml` 的回环端口识别并接管三个实例，以后以持久化的实例记录为准。已有的 `detective` / `tianhe` / `ai-danmaku` 标识保持不变。

连接器地址无需改动。旧会话在代理升级时失效，客户端通常会自动重连；若客户端缓存了工具列表，刷新工具或重连一次即可看到新增工具。**日后的扩缩容和启停不需要重启代理或连接器。**

## 通过对话管理实例

可以直接对 Agent 说：

- “列出 llmwiki 实例及其状态。”
- “新增实例 `project-x`，描述为‘项目 X 研究资料’。”
- “停止 `project-x`；确认 `tianhe` 仍能读取。”
- “重新启动 `project-x`，读取它原来的页面。”
- “移除 `project-x`，保留资料。”
- “重新新增 `project-x`，恢复之前的资料。”

对应的 MCP 工具如下（参数是工具调用 JSON，不是终端命令）：

| 工具 | 参数示例 | 行为 |
|---|---|---|
| `list_instances` | `{}` | 返回 slug、描述、实际状态、available、地址、数据路径、故障原因 |
| `add_instance` | `{"slug":"project-x","description":"项目 X"}` | 自动分配端口、数据目录，启动并初始化工作空间，验证可用后返回；同名已移除实例恢复原数据 |
| `start_instance` | `{"slug":"project-x"}` | 启动已有实例并等待 MCP 就绪；已运行时明确反馈 |
| `stop_instance` | `{"slug":"project-x"}` | 停止该实例；保留路由条目并标注不可用、保留全部数据；可重复调用 |
| `remove_instance` | `{"slug":"project-x"}` | 先停止、再删除容器和路由；始终保留数据；重复移除明确反馈无需再次操作 |

`list_knowledge_bases`、`guide` 同步显示动态实例列表。停止的实例仍在列表中并注明不可用；移除的实例从列表消失。业务请求继续使用原来的 `knowledge_base` 参数：

```json
{"knowledge_base":"project-x","path":"/wiki/overview.md"}
```

新增实例只有 `slug` 和 `description` 两个必填参数。slug 限 1–63 个 ASCII 小写字母、数字、连字符，禁止中文、路径和大写；中文名称放描述。重复新增一个尚未移除的 slug 会被明确拒绝，不会覆盖数据。新增失败会保留记录及数据，修复原因后用 `start_instance` 重试，或用 `remove_instance` 移除。

`create_knowledge_base` / `update_knowledge_base` 的原签名保留，继续返回管理说明。它们不会改动实例标识；真正新增实例请用 `add_instance`，避免破坏 local 模式的路由。

## 数据、安全与恢复

- 原有三个实例的数据目录从 Docker 的实际 `/workspace` 挂载读取并原样保留。接管只使用 Docker 查询和 llmwiki MCP 接口，不直接读写 SQLite，不改 llmwiki 源码。
- 默认新增数据位于 `<仓库>/data/instances/<slug>`；控制台记录和工具缓存位于 `<仓库>/data/control/`。这些运行时文件不提交 Git。**备份时必须同时备份控制台记录和实例目录**，原有实例的数据还需按原路径备份。
- `stop_instance` 不删容器或数据；`remove_instance` 删除已停止容器、保留目录和恢复记录。同名重建复用原目录和镜像，不重写已有 wiki；端口可能重新分配，以列表为准。没有自动或 MCP 彻底清除数据功能，避免误删。
- 启动、停止、移除意图先原子落盘；代理重启后恢复未完成动作。所有实例均停止或移除时，管理工具和缓存的原路由工具仍可发现。代理本身重启不会停止健康实例。
- 镜像固定为首次接管实例的实际 image ID；新增不拉取镜像，不随 `llmwiki:local` 标签漂移。恢复实例使用该实例原来的 image ID。请保留这些镜像。
- 实例发布端口强制为 `127.0.0.1:<port>:3000`；代理仍监听 `127.0.0.1:3100`。新增端口从 3003 起自动避开已登记端口、Docker 发布端口和本机占用；Docker 报竞争冲突时自动换端口重试。
- 控制台通过**本机 Unix socket** 调用 Docker Engine，不启用 TCP Docker API。Compose 中代理以 root 访问该 socket；它拥有管理 Docker 的权限，因此请仅用于这里的本地单人环境。没有新增 Web 或公网管理入口。镜像内部 Next.js 仍可能监听容器的 `0.0.0.0`，宿主机发布始终仅回环。
- 配置的默认 slug 保持不变。如果停止或移除默认实例，省略 `knowledge_base` 的请求会明确失败；请显式选择可用实例，防止请求意外落到另一个项目。

实例记录初始化后，不再通过编辑 `backends.yaml` 管理增删，也不要删除 `data/control` 来“刷新”列表。代理使用文件锁防止两个控制台同时管理同一份状态。遇到异常先看 `list_instances.reason` 和 `docker compose logs proxy`，然后重试对应管理动作。

## Compose 与本机运行

需要 Docker、本机已有的兼容 `llmwiki:local` 镜像，以及支持 host networking 的运行环境。本机 OrbStack 已验证；Docker Desktop 需启用 host networking。只在缺少镜像时，从 llmwiki 源码目录构建 `docker build -f docker/local/Dockerfile -t llmwiki:local .`，不需要修改源码。

`docker-compose.yml` 中三个原实例放在 **bootstrap profile**，仅用于初次准备，不作为代理依赖。这避免重启代理时又把已停止或已移除的实例启动。已有当前三个实例时**跳过 bootstrap**，使用前面的升级命令即可。

从新环境准备种子实例时：

```bash
cp config/backends.example.yaml config/backends.yaml  # 已存在则跳过
# 配置里的 slug 必须与种子实例真实 slug 一致；端口默认分别为 3000/3001/3002。
# 用 LLMWIKI_DATA_DETECTIVE / LLMWIKI_DATA_TIANHE / LLMWIKI_DATA_AIDANMAKU
# 指向已初始化的数据目录，再运行：
docker compose --profile bootstrap up -d --wait detective tianhe ai-danmaku
docker compose up -d --build --wait proxy
```

种子配置不是“空目录自动初始化”流程：原版 local 模式新目录的工作空间 slug 是 `workspace`。种子需要预先有匹配的 ASCII slug。控制台接管后新增的所有实例则自动完成初始化和改名，无需人工干预。

Compose 命令从仓库根目录运行；默认新增数据路径根据 `$PWD` 生成。需要其他位置时，在启动前设置绝对路径 `LLMWIKI_INSTANCE_DATA_ROOT=/absolute/path/instances`，它会同时用于 Docker 挂载和代理的数据路径映射。首次登记后不要直接移动这些目录。

不支持 host networking 时，可在宿主机运行代理（Python 3.11+ 和 uv）：

```bash
export LLMWIKI_LIFECYCLE_STATE_DIR="$PWD/data/control"
export LLMWIKI_LIFECYCLE_DATA_ROOT="$PWD/data/instances"
# macOS 可沿用 /var/run/docker.sock；其他 context 需显式提供该 context 的 Unix socket。
export LLMWIKI_DOCKER_SOCKET=/var/run/docker.sock
uv run --locked --no-dev llmwiki-mcp-proxy --config config/backends.yaml
```

运行前先停止原代理以释放 3100 端口和状态目录锁。容器代理使用 `/managed-data` 映射；宿主机直接运行不应设置 `LLMWIKI_LIFECYCLE_LOCAL_DATA_ROOT`。`LLMWIKI_PROXY_CONFIG` 或 `--config` 可指定种子 YAML 路径。若完全不设置 `LLMWIKI_LIFECYCLE_STATE_DIR`，仍可按旧方式仅运行路由代理、接入已存在的回环后端。

接管后请通过 MCP 管理实例。`docker compose stop proxy` 只停止控制台，实例继续运行；重启用 `docker compose up -d --wait proxy`。动态创建的容器由控制台管理，**`docker compose down` 不会停止它们**。若需要释放全部资源，先通过 `list_instances` 找到所有运行实例并逐个调用 `stop_instance`，再停止代理。不要重新执行 bootstrap 来管理已接管实例。

## 验证

无需 Docker 的自动化测试，使用真实临时回环 HTTP MCP 服务和隔离临时目录：

```bash
uv run --locked pytest -q
```

包含原路由回归、双 session、SSE 流、断线释放、实例扩展、停止隔离、启动恢复、移除保留数据、同名恢复、重名/非法 slug 拒绝、幂等、状态重启恢复、全部实例离线的工具发现、端口竞争和失败重试。

可选真实 Docker 端到端验收（控制台运行后，从宿主机仓库根目录执行）：

```bash
uv run --locked python scripts/verify-instance-lifecycle.py
```

脚本只对两个新建的 `lifecycle-check-<随机值>-a/b` 实例写测试页面，验证停止隔离、恢复、移除及同名恢复；现有实例仅读取 overview 并比较摘要。最后移除测试实例，**按产品规则保留测试数据和恢复记录**。数据保留位置可以在脚本运行中的 `list_instances` 或 `data/control/instances.json` 中查看。

## 路由行为与限制

后端业务工具清单来自 llmwiki，管理工具只做追加，原工具名和参数 schema 不变。启用管理时缓存工具到控制台状态目录，便于所有实例离线后继续发现。变更 llmwiki 版本/工具定义需要独立迁移，不包含在本次功能中。

代理维护独立的前后端 MCP 会话，上游会话 404 时重建并重试一次；写请求连接中断时不自动重试。JSON/SSE 逐块透传，上游连续 120 秒无数据会超时；独立 GET 流通知、SSE 续传和客户端能力回调仍不支持。实例启动默认最多等待 120 秒，管理工具调用方应给长操作约 180 秒超时；即使客户端断开，已开始的管理动作也会在后台完成。

只管理本机 Docker local 模式、独立 `/workspace` bind mount 的实例，不接管远程实例、其他进程编排、内部多 workspace，也不提供镜像升级、数据彻底清除或独立管理网页。管理写动作串行执行，列表与其他实例的业务请求继续独立处理。正在停止的实例上已开始的请求可能失败，调用方应检查结果。

需求权威规格见 [实例生命周期需求](docs/REQUIREMENTS-instance-lifecycle.md)。原路由背景见 [交接文档](docs/HANDOFF.md) 和 [llmwiki 内部事实](docs/llmwiki-internals.md)；它们的手工扩容说明已由本文的新流程取代。
