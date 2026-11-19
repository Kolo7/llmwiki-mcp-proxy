# llmwiki-mcp-proxy

将多个本地 llmwiki 工作空间接入同一个 MCP 连接器。Agent 连接 `http://127.0.0.1:3100/mcp`，先调用 `guide` 或 `list_knowledge_bases` 发现工作空间，再将选定的 slug 传给 `read`、`search`、`create` 等工具的 `knowledge_base` 参数。

## 接入已有实例

需要 Python 3.11 及以上和 uv。在仓库根目录运行以下命令。 [uv 文档](https://docs.astral.sh/uv/)

```bash
cp config/backends.example.yaml config/backends.yaml
# 将配置里的 slug 和 URL 改成现有实例的实际值。
uv run --locked --no-dev llmwiki-mcp-proxy
```

可用 `--config /path/to/backends.yaml` 或环境变量 `LLMWIKI_PROXY_CONFIG` 指定配置路径。使用 `.env` 时，复制 `.env.example` 并在启动前执行 `source .env`。

```yaml
proxy:
  host: 127.0.0.1
  port: 3100
  default_slug: ai-danmaku

backends:
  ai-danmaku:
    url: http://127.0.0.1:3000/mcp
    description: AI 智能弹幕
  tianhe:
    url: http://127.0.0.1:3001/mcp
    description: 天河 AI 小程序
```

- `host` 和 `port` 可省略，默认值如上。监听地址固定为 `127.0.0.1`。后端 URL 支持 `127.0.0.1` 或 `localhost`。
- `default_slug` 必须是已配置的 slug。业务调用省略 `knowledge_base` 时使用它。显式提供未知或空的 slug 会返回错误。
- 每个 slug 必须与对应实例 `list_knowledge_bases` 报告的 slug 一致。只允许 ASCII 小写字母、数字、连字符。纯数字的 YAML 键和 `default_slug` 值需要加引号。中文项目名可写在 `description`。
- 新增项目时，启动独立 llmwiki 实例，添加一个后端映射，然后重启代理。Agent 连接地址继续使用原来的 `/mcp`。

## 用 Compose 启动三实例 + 代理

需要 Docker Compose 和本机已构建的 `llmwiki:local` 镜像。若镜像缺失，从 llmwiki 源码根目录运行 `docker build -f docker/local/Dockerfile -t llmwiki:local .`。可设置 `LLMWIKI_IMAGE` 使用其他本地镜像标签。

先准备代理配置（含本机实际的 slug 与端口），再一键拉起全部服务：

```bash
cp config/backends.example.yaml config/backends.yaml   # 已存在则跳过
# 按实际实例修改 config/backends.yaml 的 slug 与端口
docker compose up -d --build --wait
```

Compose 纳管四个服务：三个 llmwiki 实例 `detective`、`tianhe`、`ai-danmaku`（分别发布在 `127.0.0.1:3000/3001/3002`）+ 代理（监听 `127.0.0.1:3100`）。三个实例复用本机已初始化好的数据目录（默认路径见 compose 里的 `LLMWIKI_DATA_*`，可用环境变量覆盖），因此各自的工作空间名与 wiki 内容保持不变。

**注意**：local 模式在容器内以 `WORKSPACE_PATH=/workspace` 初始化工作空间（`api/main.py` 用 `workspace.name` 作为初始 name），因此**新实例首次启动时的初始 slug 恒为 `workspace`**，与宿主机数据目录名无关。新增实例后需先用 MCP `update_knowledge_base` 把它改成目标 ASCII slug，且必须与 `config/backends.yaml` 中的键一致，再重启代理。

代理容器用 `network_mode: host` 访问上面三个回环端口。Linux 可直接使用，OrbStack 已实测通过，Docker Desktop 4.34 及以上需在设置中启用 host networking。若你的环境不支持 host 网络，可只启动后端（`docker compose up -d detective tianhe ai-danmaku`），再用「接入已有实例」一节在本机进程里跑代理。原版镜像的 Next.js 在容器内监听 `0.0.0.0:3000`，但宿主机发布仍严格限定在 `127.0.0.1`。[Docker host 网络文档](https://docs.docker.com/engine/network/drivers/host/)

端口由 `LLMWIKI_FIRST_PORT`、`LLMWIKI_SECOND_PORT`、`LLMWIKI_THIRD_PORT` 控制；代理配置可用 `LLMWIKI_PROXY_COMPOSE_CONFIG` 指定（需与端口匹配）。用 `docker compose logs -f proxy` 查看会话与路由错误，用 `docker compose down` 停止服务（数据目录保留）。

## 扩展新实例（加一个工作空间）

以新增 `project-x`（slug `project-x`、端口 `3003`、数据目录 `llmwiki-data-project-x`）为例。共四处改动，最后重启代理即可；**Agent 的连接器地址不变**（仍是 `127.0.0.1:3100/mcp`）。

1. **建数据目录**（沿用现有 `$BASE` 位置）：

   ```bash
   BASE=/Users/kuangyue/WorkBuddy/2026-11-18-17-46-21
   mkdir -p "$BASE/llmwiki-data-project-x"
   ```

2. **改 `docker-compose.yml`**：照 `tianhe` 那段复制一个 service，改四处——服务名、容器名、端口、数据卷；并在 `proxy.depends_on` 里补上新服务：

   ```yaml
     project-x:
       <<: *llmwiki
       container_name: llmwiki-project-x
       ports: ["127.0.0.1:3003:3000"]
       volumes:
         - ${LLMWIKI_DATA_PROJECT_X:-/Users/kuangyue/WorkBuddy/2026-11-18-17-46-21/llmwiki-data-project-x}:/workspace
   ```
   ```yaml
       depends_on:
         detective: {condition: service_healthy}
         tianhe: {condition: service_healthy}
         ai-danmaku: {condition: service_healthy}
         project-x: {condition: service_healthy}   # 新增
   ```

3. **改 `config/backends.yaml`**：在 `backends` 下加一个映射（slug 与第 5 步要改成的目标名一致）：

   ```yaml
     project-x:
       url: http://127.0.0.1:3003/mcp
       description: 项目X
   ```

4. **拉起新实例**并等它 healthy：

   ```bash
   docker compose up -d --wait project-x
   ```

5. **改新实例的 slug**（关键，漏了这一步代理会因 slug 不匹配而拒绝）：新实例初始 slug 是 `workspace`，用 MCP `update_knowledge_base` 改成 ASCII 目标名：

   ```bash
   .venv/bin/python - <<'PY'
   import asyncio, httpx
   from llmwiki_mcp_proxy.backend import Backend, tool_text
   from llmwiki_mcp_proxy.config import BackendConfig
   async def main():
       async with httpx.AsyncClient(headers={"Accept":"application/json, text/event-stream"},timeout=20,trust_env=False) as c:
           be=Backend(BackendConfig("workspace","http://127.0.0.1:3003/mcp"),c)
           r,_=await be.control("tools/call",{"name":"update_knowledge_base","arguments":{"knowledge_base":"workspace","name":"project-x"}})
           print(tool_text(r)[:120]); await be.close()
   asyncio.run(main())
   PY
   ```

6. **重启代理**加载新配置（`backends.yaml` 是只读挂载，改后必须重建容器）：

   ```bash
   docker compose up -d --force-recreate proxy
   ```

7. **验证**：`list_knowledge_bases` 应列出新 slug；`read` 传 `knowledge_base=project-x` 应返回该实例内容。照「WorkBuddy 验收」一节跑一遍即可，连接器无需改动。

几点提醒：
- slug 必须 ASCII 小写字母/数字/连字符，**不要中文**（中文 slug 会搞崩 llmwiki Web 路由）；中文名写 `description`。
- 端口只绑 `127.0.0.1`，别引入公网暴露面。`default_slug` 仍指向任一在线实例即可。
- 停掉一个实例：代理会把它标注"不可用"，其他实例照常服务，详见验收第 4 条。彻底移除：删 compose 里的 service 和 backends.yaml 里的映射，再 `docker compose up -d --force-recreate proxy`（数据目录保留）。

## WorkBuddy 验收

把 WorkBuddy 现有 llmwiki 连接器设置为 `{"type":"http","url":"http://127.0.0.1:3100/mcp"}`，然后重启连接器。使用现有实例时，先直连调用 `list_knowledge_bases` 确认 slug，再写入代理配置。

1. 调用 `ping`，预期返回 `pong`。检查连接器工具列表，`guide`、`read`、`search`、`create`、`edit`、`lint` 等沿用后端的名字和参数定义。
2. 调用 `list_knowledge_bases` 和 `guide`，确认列表包含配置里的所有 slug。
3. 分别以 `ai-danmaku` 和 `tianhe` 调用 `read`，两次均传入 `path=/wiki/overview.md`。Compose 初始页面正文会分别显示对应项目名。再读取一个较大的文档，核对尾部内容。
4. Compose 环境执行 `docker compose stop tianhe`。列表应标注 `tianhe` 不可用，`ai-danmaku` 的读取应继续成功。执行 `docker compose start tianhe` 后重试，原连接器可以恢复访问。
5. 新增第三个实例与配置项，重启代理后用相同的 WorkBuddy 连接器再次发现并读取工作空间。

自动化测试使用临时回环端口，无需 llmwiki 进程或 Docker。运行 `uv run --locked pytest -q`。

## 运行行为与限制

- 工具清单优先来自默认后端并缓存在进程内。默认后端首次读取失败时，可从其他在线实例获取。各实例应使用工具定义兼容的 llmwiki 版本。更新工具定义后重启代理。
- 代理维护前端会话和各后端的独立会话。后端以 HTTP 404 表示会话失效时，代理重建会话并重试一次。连接中断或超时后由调用方判断是否重试，避免重复执行写操作。
- 业务调用逐块转发上游 POST 返回的 JSON 或 SSE 响应，包含 POST 流里的进度事件。独立 GET 流的上游通知、SSE 断点续传及客户端能力回调不在当前支持范围内。后端读取超时为连续 120 秒无数据，llmwiki 自带的文档大小和分页限制继续生效。
- 代理在建立后端会话及聚合发现时核对后端真实 slug。通过实例的管理界面改名后，同步更新代理配置并重启代理。`create_knowledge_base`、`update_knowledge_base` 在代理上返回管理说明。

设计与验收基线见 [交接文档](docs/HANDOFF.md) 和 [llmwiki 实测记录](docs/llmwiki-internals.md)。
