import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
from httpx_sse import EventSource, SSEError
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from mcp.types import LATEST_PROTOCOL_VERSION, InitializeResult, Tool

from .config import BackendConfig

logger = logging.getLogger(__name__)
ACCEPT = "application/json, text/event-stream"
SESSION_HEADER = "Mcp-Session-Id"
VERSION_HEADER = "Mcp-Protocol-Version"
CONTROL_TIMEOUT = 5
KEEPALIVE_INTERVAL = 60
RESPONSE_TYPES = {"application/json", "text/event-stream"}


class BackendError(Exception):
    pass


@dataclass(frozen=True, eq=False)
class Session:
    id: str | None
    protocol: str

    def headers(self) -> dict[str, str]:
        headers = {VERSION_HEADER: self.protocol}
        if self.id:
            headers[SESSION_HEADER] = self.id
        return headers


def rpc_request(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": uuid4().hex, "method": method}
    if params is not None:
        message["params"] = params
    return message


def media_type(response: httpx.Response) -> str:
    return response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


async def read_result(response: httpx.Response, request_id: str) -> dict[str, Any]:
    if media_type(response) == "text/event-stream":
        async for event in EventSource(response).aiter_sse():
            if event.event == "message" and event.data:
                message = event.json()
                if isinstance(message, dict) and message.get("id") == request_id:
                    break
        else:
            raise BackendError("SSE 流结束前没有返回 MCP 结果")
    else:
        await response.aread()
        message = response.json()
    if not isinstance(message, dict) or message.get("id") != request_id:
        raise BackendError("MCP 响应 ID 与请求不匹配")
    if "error" in message or not isinstance(message.get("result"), dict):
        raise BackendError("后端返回 MCP 协议错误")
    return message["result"]


def tool_text(result: dict[str, Any]) -> str:
    if result.get("isError"):
        raise BackendError("后端工具返回错误")
    content = result.get("content", [])
    if isinstance(content, list):
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                return block["text"]
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and isinstance(structured.get("result"), str):
        return structured["result"]
    raise BackendError("后端工具没有返回文本")


class Backend:
    def __init__(self, config: BackendConfig, client: httpx.AsyncClient) -> None:
        self.config = config
        self.client = client
        self.session: Session | None = None
        self.verified_session: Session | None = None
        self.session_lock = asyncio.Lock()
        self.workspace_lock = asyncio.Lock()
        self.pending_ids: dict[str, asyncio.Event] = {}
        self.unavailable_reason: str | None = None

    async def initialize(self, expired: Session | None = None) -> Session:
        async with self.session_lock:
            if self.session is not None and self.session is not expired:
                return self.session
            self.session = None
            message = rpc_request(
                "initialize",
                {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "llmwiki-mcp-proxy", "version": "0.1.0"},
                },
            )
            try:
                async with asyncio.timeout(CONTROL_TIMEOUT):
                    async with self.client.stream(
                        "POST", self.config.url, json=message
                    ) as response:
                        response.raise_for_status()
                        result = InitializeResult.model_validate(
                            await read_result(response, message["id"])
                        )
                        session = Session(
                            response.headers.get(SESSION_HEADER), result.protocolVersion
                        )
                    if session.protocol not in SUPPORTED_PROTOCOL_VERSIONS:
                        raise BackendError(
                            f"不支持后端 MCP 协议版本 {session.protocol}"
                        )
                    async with self.client.stream(
                        "POST",
                        self.config.url,
                        headers=session.headers(),
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    ) as response:
                        response.raise_for_status()
            except (httpx.HTTPError, TimeoutError, ValueError, SSEError) as exc:
                raise BackendError("无法完成后端 MCP 握手") from exc
            self.session = session
            logger.info("后端 %s 已建立 MCP 会话", self.config.slug)
            return session

    @asynccontextmanager
    async def exchange(
        self,
        message: dict[str, Any],
        *,
        routed: bool = False,
    ) -> AsyncIterator[tuple[httpx.Response, Session]]:
        if routed and self.unavailable_reason:
            raise BackendError(self.unavailable_reason)
        expired = None
        for attempt in range(2):
            session = await self.initialize(expired)
            if routed:
                # Local llmwiki resolves any slug to its only workspace. Confirm the
                # configured slug before letting a call read or change that workspace.
                session = await self.verify_workspace(session)
            try:
                async with self.client.stream(
                    "POST", self.config.url, headers=session.headers(), json=message
                ) as response:
                    if response.status_code == 404 and session.id and attempt == 0:
                        logger.info("后端 %s 的会话已失效，重新连接", self.config.slug)
                        expired = session
                        continue
                    if (
                        response.status_code != 200
                        or media_type(response) not in RESPONSE_TYPES
                    ):
                        raise BackendError(
                            f"后端返回无效的 MCP HTTP 响应（HTTP {response.status_code}）"
                        )
                    yield response, session
                    return
            except httpx.TimeoutException as exc:
                raise BackendError("后端 MCP 请求超时") from exc
            except httpx.HTTPError as exc:
                raise BackendError("无法连接后端 MCP 服务或响应中断") from exc
        raise BackendError("无法恢复后端 MCP 会话")

    async def control(
        self, method: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], Session]:
        request = rpc_request(method, params)
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                async with self.exchange(request) as (response, session):
                    return await read_result(response, request["id"]), session
        except (TimeoutError, ValueError, SSEError) as exc:
            raise BackendError(f"后端 {method} 超时或响应格式无效") from exc

    async def tools(self) -> list[Tool]:
        cursor = None
        seen = set()
        tools = []
        while True:
            result, _ = await self.control(
                "tools/list", {"cursor": cursor} if cursor else None
            )
            try:
                tools.extend(Tool.model_validate(tool) for tool in result["tools"])
            except (KeyError, TypeError, ValueError) as exc:
                raise BackendError("后端 tools/list 格式无效") from exc
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise BackendError("后端 tools/list 分页标记无效")
            seen.add(cursor)

    async def call_text(self, name: str) -> str:
        result, _ = await self.control("tools/call", {"name": name, "arguments": {}})
        return tool_text(result)

    async def check_workspace(self) -> tuple[bool, Session]:
        result, session = await self.control(
            "tools/call", {"name": "list_knowledge_bases", "arguments": {}}
        )
        text = tool_text(result)
        expected = re.escape(self.config.slug)
        matches = (
            re.search(rf"^- \*\*.+\*\* \(`{expected}`\)[ \t]*$", text, re.MULTILINE)
            is not None
        )
        if self.session is session:
            self.verified_session = session if matches else None
        return matches, session

    async def verify_workspace(self, session: Session) -> Session:
        async with self.workspace_lock:
            if self.verified_session is session:
                return session
            matches, checked_session = await self.check_workspace()
            if not matches:
                raise BackendError(
                    "后端工作空间 slug 与配置不一致，请检查实例端口和工作空间名称"
                )
            return checked_session

    @asynccontextmanager
    async def reserve_id(self, request_id: str | int) -> AsyncIterator[None]:
        # Different frontend sessions can reuse an ID. The upstream SDK indexes
        # streams by stringified ID, so serialize only colliding requests.
        key = str(request_id)
        while key in self.pending_ids:
            await self.pending_ids[key].wait()
        done = self.pending_ids[key] = asyncio.Event()
        try:
            yield
        finally:
            del self.pending_ids[key]
            done.set()

    async def keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            try:
                await self.control("ping")
            except BackendError as exc:
                logger.warning("后端 %s 保活失败：%s", self.config.slug, exc)

    async def close(self) -> None:
        if self.session is None or self.session.id is None:
            return
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                async with self.client.stream(
                    "DELETE", self.config.url, headers=self.session.headers()
                ):
                    pass
        except (httpx.HTTPError, TimeoutError):
            logger.debug("关闭后端 %s 会话失败", self.config.slug, exc_info=True)
