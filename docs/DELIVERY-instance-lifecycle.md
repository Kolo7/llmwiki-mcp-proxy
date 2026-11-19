# 实例生命周期能力交付报告

交付日期：2026-11-19（Asia/Shanghai）。权威规格为 `REQUIREMENTS-instance-lifecycle.md`，其第 4 节全部能力已实现。当前运行中的代理已升级；连接器仍为 `http://127.0.0.1:3100/mcp`。

## 已实现能力与关键文件

| 文件 | 职责 |
|---|---|
| `llmwiki_mcp_proxy/lifecycle.py` | 五个 MCP 管理工具、接管、持久化记录、状态探测、自动端口、初始化、启停、移除和同名恢复 |
| `llmwiki_mcp_proxy/docker.py` | 只经本机 Unix socket 使用 Docker Engine API；删除容器时不强制、不删除卷 |
| `llmwiki_mcp_proxy/app.py` | 原 MCP 入口追加管理工具；动态路由及列表；持久化原工具定义；隔离管理失败 |
| `llmwiki_mcp_proxy/backend.py` | 停止/变更中的路由可用性检查；保留原 session 与 SSE 转发逻辑 |
| `llmwiki_mcp_proxy/config.py` | 可选生命周期配置；不启用管理时继续支持原路由模式 |
| `docker-compose.yml` | 为代理挂载状态、新实例数据根目录、本机 Docker socket；三个原实例仅用于 bootstrap |
| `tests/test_lifecycle.py` | 生命周期、恢复、并发、异常、安全等测试，使用真实临时 MCP HTTP 服务和模拟 Docker |
| `scripts/verify-instance-lifecycle.py` | 显式运行的真实 Docker 端到端验收，写入范围仅为新建的两个临时实例 |
| `README.md`、`.env.example`、`config/backends.example.yaml` | 可照做的升级、对话管理、恢复、部署及验收说明 |

新增工具：`list_instances`、`add_instance`、`start_instance`、`stop_instance`、`remove_instance`。现有工具名和参数 schema 不变。停止的实例保留在发现列表并注明不可用；移除实例从列表和路由消失，数据和恢复信息保留。

## 技术选择

沿用 Python、FastMCP、httpx，直接调用本机 Docker Engine，无新增第三方依赖。继续使用已有 Docker 实例和兼容镜像，避免引入第二套进程编排。首次接管只识别实际端口、容器、镜像和 `/workspace` 挂载，不重建原实例。

控制记录采用 JSON、原子替换、fsync 和文件锁。记录是首次接管后的权威来源，包含移除记录，以免重启后 YAML 又重新注册已移除实例。操作意图先落盘，重启时恢复；客户端断开不会中断已经开始的管理动作。管理写操作串行执行，其他实例的业务读写独立处理。

新实例固定使用接管时的实际 image ID，避免可变标签带来版本漂移。初始化只经 llmwiki 自身 MCP 完成，恢复旧数据时不会改名或覆盖 wiki。实现代码没有访问 SQLite，也没有修改 llmwiki 源码。

## 自测方法与结果

执行：

```bash
uv run --locked pytest -q
ruff check llmwiki_mcp_proxy tests scripts/verify-instance-lifecycle.py
ruff format --check llmwiki_mcp_proxy tests scripts/verify-instance-lifecycle.py
docker compose config --quiet
git diff --check
uv run --locked python scripts/verify-instance-lifecycle.py
```

自动化测试 **21 passed**，含原有 14 项路由/配置测试和新增 7 项生命周期测试。静态检查、格式检查、Compose 配置校验及 diff 检查通过。

真实 Docker 验收在同一个 `3100/mcp` 会话完成，临时实例为 `lifecycle-check-b21c9190-a/b`。两个临时容器均已通过管理工具移除；其数据依照产品规则保留在 `data/instances/` 下，恢复记录保留在 `data/control/instances.json`，不会出现在实例列表中。

| 需求第 7 节 | 自测证据与结果 |
|---|---|
| 1 可见 | 连接器返回 detective、tianhe、ai-danmaku 的 slug、描述、地址、running、available；通过 |
| 2 一步扩展 | 通过同一连接器新增临时 A/B，立即发现、读取 overview 并写入测试页；通过 |
| 3 关闭隔离 | 停止 A 后其状态 stopped、读写被友好拒绝，B 继续读取及创建页面；通过 |
| 4 启动恢复 | 重启 A 后读取此前写入的 proof 页面，内容保持；通过 |
| 5 缩小保留数据 | 移除 A 后发现和路由消失，宿主机测试数据文件仍在；同名新增后原内容恢复；通过 |
| 6 命名冲突 | 重复 slug 和中文 slug 被拒绝；通过 |
| 7 幂等 | 连续两次启动、两次停止、两次移除均反馈明确，无重复 Docker 副作用；通过 |
| 8 本地安全 | 原实例 Docker PortBindings 均为 127.0.0.1；新实例创建固定绑定同一地址；代理 `/proc/net/tcp` 显示仅 127.0.0.1:3100；本机 LAN 地址访问 3000/3001/3002/3100 全部被拒绝；通过本机接口验证，未使用另一台外部机器探测 |
| 9 无回归 | 升级前后原 14 个工具定义逐项一致，仅追加 5 个；原三个容器 ID、镜像、挂载、端口完全一致；原目录全部 42 个 Markdown 文件摘要及三个 overview 的 MCP 响应摘要一致；连接器不变；通过 |

额外测试包括：重启后停止状态和移除记录保持、全部实例离线仍可发现管理与缓存工具、恢复已移除的原接管实例、并发同名新增、端口竞争重分配、本机端口已占用、启动失败重试、移除失败后重启恢复、第二个控制台锁拒绝、未知已有数据目录拒绝覆盖、客户端取消后管理动作继续完成、单个异常实例隔离。

最后一次重建代理后，原三个实例仍为 running/available；临时实例没有被旧配置重新加入。

## 需求中的取舍及已知限制

- “彻底清除”是需求中的条件性能力。为保证数据优先，本次不提供任何清除数据接口；所有停止、移除都保留数据。不会把删除数据混入 remove 参数。
- “幂等”与“同名新增明确拒绝”同时存在：start/stop/remove 重复成功反馈，add 对尚存在的 slug 稳定拒绝；已移除的 slug 可恢复。
- “启动完成即可路由”按 MCP 握手、slug 核对实现；新增还验证基础 overview。启动最长等待 120 秒，调用方建议 180 秒超时。启动失败保留实例记录和数据，用 start_instance 重试。
- 只管理本机 Docker local 模式、独立 `/workspace` bind mount 的实例；不管理远程实例、镜像升级、其他编排器或多 workspace。
- 代理容器为访问 Docker socket 以 root 运行，拥有本机 Docker 管理权限。没有启用 Docker TCP API 或新增监听入口。原镜像内部的 Next.js 监听方式不改，宿主机发布严格限定回环。
- Compose host networking 已在本机 OrbStack 验证；其他平台不支持时可按 README 在宿主机运行代理。
- `docker compose down` 不负责动态创建的实例；全部停机应先经 MCP 逐个 stop_instance，再停止代理。三个原服务的 bootstrap profile 只用于首次准备，接管后不要用它绕过控制台恢复实例。
- 默认 slug 不自动切换，避免请求落错项目。停掉默认实例后，请显式传在线实例的 knowledge_base。
- 原 SSE / GET 通知支持范围保持原状；正在被停止的实例上已有请求可能失败。

## 用户验收注意事项

1. 当前代理已经部署，可直接从原连接器验收。若客户端缓存旧工具列表，刷新工具或重连一次；地址保持不变。后续实例操作无需重连。
2. 从 `list_instances` 开始；建议用新的 `project-x` 完整验收，再测试任一现有实例的停止与恢复。slug 用 ASCII，中文只写描述。
3. 不要编辑配置来新增实例，不要删除 `data/control`。恢复数据依赖实例记录和原目录；备份时两者一起保留。
4. 不要重新执行 bootstrap 或 `compose up` 原种子服务来管理已接管实例。启停扩缩容统一经 MCP 操作。
5. 测试生成的临时资料依照保留规则留存；本次没有清理任何实例数据或直接访问 SQLite。
