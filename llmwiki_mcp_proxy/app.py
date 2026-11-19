import asyncio
import logging
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, Tool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .backend import ACCEPT, SESSION_HEADER, Backend, BackendError
from .config import Config
from .console import Console, ConsoleBoundary
from .lifecycle import (
    Lifecycle,
    LifecycleError,
    MANAGEMENT_NAMES,
    atomic_json,
    management_tools,
)

logger = logging.getLogger(__name__)
GUIDE_HEADING = "## Available Knowledge Bases"
RESPONSE_HEADERS = {
    b"content-type",
    b"content-encoding",
    b"cache-control",
    b"x-accel-buffering",
}
STATE_KEY = "llmwiki_forward_call"


def text_result(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent=None if error else {"result": text},
        isError=error,
    )


class Router(FastMCP):
    def __init__(self, config: Config) -> None:
        self.config = config
        self.backends: dict[str, Backend] = {}
        self.catalog: dict[str, Tool] = {}
        self.catalog_source: str | None = None
        self.catalog_lock = asyncio.Lock()
        self.lifecycle = Lifecycle(self) if config.lifecycle else None
        super().__init__(
            "LLM Wiki Router",
            host=config.host,
            port=config.port,
            json_response=True,
            instructions="Call `guide` first to see all workspaces. Use their slugs as `knowledge_base`.",
        )

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            headers={"Accept": ACCEPT, "Accept-Encoding": "identity"},
            timeout=httpx.Timeout(120, connect=3, write=10, pool=5),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            self.client = client
            self.backends = {
                slug: Backend(entry, client)
                for slug, entry in self.config.backends.items()
            }
            try:
                if self.lifecycle:
                    await self.lifecycle.open()
                    path = self.config.lifecycle.state_dir / "tools.json"
                    if path.exists():
                        self.catalog_source = "persisted"
                        self.catalog = {
                            t.name: t
                            for t in (
                                Tool.model_validate(value)
                                for value in json.loads(path.read_text())
                            )
                        }
                    await self.list_tools()
                await asyncio.gather(
                    *(
                        self.workspace_line(backend)
                        for backend in list(self.backends.values())
                    )
                )
                keepalive = asyncio.create_task(self.maintain_backends())
                try:
                    yield
                finally:
                    keepalive.cancel()
                    await asyncio.gather(keepalive, return_exceptions=True)
            finally:
                if self.lifecycle:
                    await self.lifecycle.close()
                await asyncio.gather(
                    *(backend.close() for backend in list(self.backends.values()))
                )

    async def maintain_backends(self):
        while True:
            await asyncio.sleep(60)

            async def ping(backend):
                if backend.unavailable_reason:
                    return
                try:
                    await backend.control("ping")
                except BackendError as exc:
                    logger.warning("后端 %s 保活失败：%s", backend.config.slug, exc)

            await asyncio.gather(*(ping(b) for b in list(self.backends.values())))

    async def list_tools(self) -> list[Tool]:
        default = self.config.default_slug
        async with self.catalog_lock:
            if not self.catalog or (self.catalog_source not in {default, "persisted"}):
                candidates = [
                    slug for slug in (default, *self.backends) if slug in self.backends
                ]
                for slug in dict.fromkeys(candidates):
                    backend = self.backends[slug]
                    if backend.unavailable_reason:
                        continue
                    try:
                        tools = await backend.tools()
                        if not tools:
                            raise BackendError("后端工具清单为空")
                    except BackendError as exc:
                        logger.warning("无法读取后端 %s 的工具清单：%s", slug, exc)
                    else:
                        self.catalog = {tool.name: tool for tool in tools}
                        self.catalog_source = slug
                        if self.lifecycle:
                            atomic_json(
                                self.config.lifecycle.state_dir / "tools.json",
                                [tool.model_dump(exclude_none=True) for tool in tools],
                            )
                        break
            tools = list(self.catalog.values())
            if self.lifecycle:
                if not tools:
                    tools = [
                        Tool(
                            name=name, inputSchema={"type": "object", "properties": {}}
                        )
                        for name in ("ping", "guide", "list_knowledge_bases")
                    ]
                tools.extend(management_tools())
            return tools

    async def workspace_line(self, backend: Backend) -> str:
        slug = backend.config.slug
        description = backend.config.description
        label = f"- **{description}** (`{slug}`)" if description else f"- `{slug}`"
        try:
            if backend.unavailable_reason:
                raise BackendError(backend.unavailable_reason)
            matches, _ = await backend.check_workspace()
            if matches:
                return label
            reason = "工作空间 slug 与配置不一致"
        except BackendError as exc:
            reason = str(exc)
        logger.warning("工作空间 %s 不可用：%s", slug, reason)
        return f"{label} — 不可用（{reason}）"

    async def workspace_list(self) -> str:
        if self.lifecycle:
            entries = await self.lifecycle.listing()
            return (
                "\n".join(
                    f"- **{item['description']}** (`{item['slug']}`) — "
                    + (
                        "运行中"
                        if item["available"]
                        else f"不可用（{item['status']}：{item['reason']}）"
                    )
                    + f" — {item['url']}"
                    for item in entries
                )
                or "暂无实例。用 add_instance 新增实例。"
            )
        lines = await asyncio.gather(
            *(self.workspace_line(backend) for backend in list(self.backends.values()))
        )
        return "\n".join(lines)

    async def guide(self) -> str:
        async def upstream_intro() -> str:
            try:
                text = await self.backends[self.config.default_slug].call_text("guide")
                prefix, separator, _ = text.rpartition(f"\n{GUIDE_HEADING}\n")
                if separator:
                    return prefix.strip()
                logger.warning("默认后端 guide 缺少可用工作空间标题，使用代理说明")
            except (BackendError, KeyError) as exc:
                logger.warning("无法获取默认后端 guide：%s", exc)
            return "先从列表选择一个可用工作空间。用 `search` 查找文档，或用 `read` 读取已知路径。"

        intro, workspaces = await asyncio.gather(
            upstream_intro(), self.workspace_list()
        )
        management = (
            "用 list_instances 查看状态；add_instance(slug, description) 新增或恢复；"
            "start_instance / stop_instance / remove_instance(slug) 管理实例。停止和移除始终保留数据。"
            if self.lifecycle
            else "新增实例请编辑代理配置，工作空间名称请在对应实例中管理。"
        )
        return (
            f"{intro}\n\n{GUIDE_HEADING}\n\n{workspaces}\n\n"
            "调用业务工具时，将所选 slug 传给 `knowledge_base`。"
            f"{management}"
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        if self.lifecycle and name in MANAGEMENT_NAMES:
            try:
                return text_result(await self.lifecycle.call(name, arguments))
            except (LifecycleError, OSError) as exc:
                return text_result(str(exc), error=True)
        if name == "ping":
            return text_result("pong")
        if name == "list_knowledge_bases":
            return text_result(await self.workspace_list())
        if name == "guide":
            return text_result(await self.guide())
        if name in {"create_knowledge_base", "update_knowledge_base"}:
            return text_result(
                "请用 add_instance(slug, description) 新增实例；用 list_instances 查看管理状态。"
                if self.lifecycle
                else "新增实例请编辑代理配置。工作空间名称和说明请在对应实例中管理。"
            )

        tool = self.catalog.get(name)
        if tool is None:
            if not self.catalog:
                return text_result(
                    "llmwiki 工具清单暂不可用，请检查后端状态。", error=True
                )
            return text_result(
                f"未知工具 {name!r}，请调用 tools/list 查看可用工具。", error=True
            )
        routed = (
            "knowledge_base" in arguments
            or "knowledge_base" in tool.inputSchema.get("properties", {})
        )
        slug = arguments.get("knowledge_base", self.config.default_slug)
        if not isinstance(slug, str) or slug not in self.backends:
            return text_result(
                "knowledge_base 必须是已配置的 slug，请调用 list_knowledge_bases。",
                error=True,
            )

        if self.backends[slug].unavailable_reason:
            return text_result(
                f"实例 `{slug}` 不可用：{self.backends[slug].unavailable_reason}",
                error=True,
            )
        request = self.get_context().request_context.request
        if not isinstance(request, Request):
            raise RuntimeError("Missing Streamable HTTP request context")
        payload = await request.json()
        if routed and "knowledge_base" not in arguments:
            payload["params"]["arguments"] = {**arguments, "knowledge_base": slug}
        request.scope["state"][STATE_KEY] = ForwardCall(
            self.backends[slug], payload, routed
        )
        return CallToolResult(content=[])


@dataclass(frozen=True)
class ForwardCall:
    backend: Backend
    payload: dict[str, Any]
    routed: bool

    async def stream(
        self, scope: Scope, receive: Receive, send: Send, frontend_headers: Headers
    ) -> None:
        request_id = self.payload["id"]
        response_started = False
        session_id = frontend_headers[SESSION_HEADER]

        async def watch_disconnect() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            tasks.cancel_scope.cancel()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch_disconnect)
            try:
                async with (
                    self.backend.reserve_id(request_id),
                    self.backend.exchange(self.payload, routed=self.routed) as (
                        response,
                        _,
                    ),
                ):
                    # Preserve the upstream body and stream headers, substituting only
                    # the frontend session ID. Hop-by-hop headers belong to each server.
                    headers = [
                        (k.lower(), v)
                        for k, v in response.headers.raw
                        if k.lower() in RESPONSE_HEADERS
                    ]
                    headers.append(
                        (
                            SESSION_HEADER.lower().encode("ascii"),
                            session_id.encode("ascii"),
                        )
                    )
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 200,
                            "headers": headers,
                        }
                    )
                    response_started = True
                    async for chunk in response.aiter_raw():
                        await send(
                            {
                                "type": "http.response.body",
                                "body": chunk,
                                "more_body": True,
                            }
                        )
                    await send(
                        {"type": "http.response.body", "body": b"", "more_body": False}
                    )
            except BackendError as exc:
                slug = self.backend.config.slug
                logger.warning(
                    "工具 %s 在后端 %s 调用失败：%s",
                    self.payload["params"]["name"],
                    slug,
                    exc,
                )
                if response_started:
                    # A started stream must fail visibly if upstream disconnects.
                    raise
                result = text_result(f"后端 `{slug}` 不可用：{exc}", error=True)
                await JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": result.model_dump(exclude_none=True),
                    },
                    headers={SESSION_HEADER: session_id},
                )(scope, receive, send)
            finally:
                tasks.cancel_scope.cancel()


class StreamForwarder:
    """Swap the SDK's empty JSON reply for the upstream HTTP stream after dispatch."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != "/mcp"
        ):
            await self.app(scope, receive, send)
            return

        # FastMCP validates the request and session before call_tool installs the
        # replacement. In JSON mode its response headers are sent after dispatch.
        state = scope.setdefault("state", {})
        state[STATE_KEY] = None
        frontend_headers = None

        async def send_sdk_response(message: Message) -> None:
            nonlocal frontend_headers
            if (
                message["type"] == "http.response.start"
                and message["status"] == 200
                and state[STATE_KEY]
            ):
                frontend_headers = Headers(raw=message["headers"])
            if frontend_headers is None:
                await send(message)

        await self.app(scope, receive, send_sdk_response)
        if frontend_headers is not None:
            await state[STATE_KEY].stream(scope, receive, send, frontend_headers)


def create_app(config: Config) -> ASGIApp:
    if config.host != "127.0.0.1":
        raise ValueError("管理入口必须仅绑定 127.0.0.1")
    router = Router(config)
    app = router.streamable_http_app()
    if router.lifecycle:
        app.router.routes.extend(Console(router.lifecycle).routes())
    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application) -> AsyncIterator[None]:
        async with router.run(), sdk_lifespan(application):
            yield

    app.router.lifespan_context = lifespan
    return ConsoleBoundary(StreamForwarder(app))
