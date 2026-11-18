import asyncio
import json
import socket
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
import uvicorn
from mcp.types import LATEST_PROTOCOL_VERSION
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from llmwiki_mcp_proxy.app import create_app
from llmwiki_mcp_proxy.backend import ACCEPT, SESSION_HEADER, VERSION_HEADER
from llmwiki_mcp_proxy.config import BackendConfig, Config


SIMPLE_TOOLS = [
    {"name": name, "inputSchema": {"type": "object", "properties": {}}}
    for name in ("ping", "guide", "list_knowledge_bases", "create_knowledge_base")
]
SCOPED_TOOLS = [
    {
        "name": name,
        "description": f"Test {name}",
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["knowledge_base", "path"],
        },
    }
    for name in ("read", "update_knowledge_base")
]
TOOLS = SIMPLE_TOOLS + SCOPED_TOOLS


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(
                app, log_config=None, access_log=False, timeout_graceful_shutdown=1
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await task


def rpc(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def sse(message):
    return b"event: message\r\ndata: " + json.dumps(message).encode() + b"\r\n\r\n"


def tool_result(text):
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"result": text},
        "isError": False,
    }


class Wiki:
    def __init__(self, slug):
        self.slug = slug
        self.sessions = {}
        self.initializations = 0
        self.online = True
        self.calls = []
        self.release = asyncio.Event()
        self.stream_closed = asyncio.Event()
        self.app = Starlette(
            routes=[Route("/mcp", self.handle, methods=["POST", "DELETE"])]
        )

    async def handle(self, request):
        if not self.online:
            return Response(status_code=503)
        session_id = request.headers.get(SESSION_HEADER)
        if request.method == "DELETE":
            self.sessions.pop(session_id, None)
            return Response()
        payload = await request.json()
        method = payload["method"]
        if method == "initialize":
            assert not session_id
            self.initializations += 1
            session_id = uuid4().hex
            self.sessions[session_id] = False
            return JSONResponse(
                rpc(
                    payload["id"],
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "Test Wiki", "version": "1"},
                    },
                ),
                headers={SESSION_HEADER: session_id},
            )
        if session_id not in self.sessions:
            return Response(status_code=404)
        assert request.headers[VERSION_HEADER] == "2025-06-18"
        if method == "notifications/initialized":
            self.sessions[session_id] = True
            return Response(status_code=202)
        assert self.sessions[session_id]
        id_ = payload["id"]
        headers = {SESSION_HEADER: session_id}
        if method == "tools/list":
            page = (
                {"tools": SCOPED_TOOLS}
                if payload.get("params") == {"cursor": "second"}
                else {
                    "tools": SIMPLE_TOOLS,
                    "nextCursor": "second",
                }
            )
            return JSONResponse(rpc(id_, page), headers=headers)
        name = payload["params"]["name"]
        args = payload["params"].get("arguments", {})
        self.calls.append((name, args))
        if name == "list_knowledge_bases":
            result = tool_result(f"- **{self.slug}** (`{self.slug}`)")
        elif name == "guide":
            result = tool_result(
                f"Guide from {self.slug}\n\n## Available Knowledge Bases\n\n`{self.slug}`"
            )
        elif args.get("path") == "/large.md":

            async def stream():
                token = payload["params"]["_meta"]["progressToken"]
                try:
                    yield sse(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {"progressToken": token, "progress": 1},
                        }
                    )
                    await self.release.wait()
                    yield sse(rpc(id_, tool_result("x" * 263000)))
                finally:
                    self.stream_closed.set()

            return StreamingResponse(
                stream(),
                media_type="text/event-stream",
                headers={**headers, "X-Accel-Buffering": "no"},
            )
        else:
            result = tool_result(f"read from {self.slug}")
        return JSONResponse(rpc(id_, result), headers=headers)


def configuration(**urls):
    return Config(
        "127.0.0.1",
        3100,
        "first",
        {slug: BackendConfig(slug, url) for slug, url in urls.items()},
    )


async def connect(client, url):
    response = await client.post(
        url,
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    response.raise_for_status()
    headers = {
        SESSION_HEADER: response.headers[SESSION_HEADER],
        VERSION_HEADER: response.json()["result"]["protocolVersion"],
    }
    response = await client.post(
        url,
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert response.status_code == 202
    return headers


def tool_call(name, **arguments):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def call(client, url, headers, name, **arguments):
    response = await client.post(
        url, headers=headers, json=tool_call(name, **arguments)
    )
    assert response.headers[SESSION_HEADER] == headers[SESSION_HEADER]
    return response.json()["result"]


@pytest.mark.anyio
async def test_routes_three_backends_and_handles_failures():
    first, second, third = Wiki("first"), Wiki("second"), Wiki("third")
    async with serve(first.app) as a, serve(second.app) as b, serve(third.app) as c:
        config = configuration(first=a, second=b, third=c)
        async with (
            serve(create_app(config)) as url,
            httpx.AsyncClient(headers={"Accept": ACCEPT}, timeout=5) as client,
        ):
            front = await connect(client, url)
            assert front[SESSION_HEADER] not in first.sessions
            assert front[SESSION_HEADER] not in second.sessions
            response = await client.post(
                url,
                headers=front,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.json()["result"]["tools"] == TOOLS
            assert await call(client, url, front, "ping") == tool_result("pong")
            guide = (await call(client, url, front, "guide"))["structuredContent"][
                "result"
            ]
            assert (
                guide.startswith("Guide from first")
                and "`second`" in guide
                and "`third`" in guide
            )
            assert await call(
                client, url, front, "read", path="/default.md"
            ) == tool_result("read from first")
            assert first.calls[-1][1]["knowledge_base"] == "first"
            assert await call(
                client, url, front, "read", path="/same.md", knowledge_base="second"
            ) == tool_result("read from second")
            assert await call(
                client, url, front, "read", path="/same.md", knowledge_base="third"
            ) == tool_result("read from third")
            assert (
                await call(
                    client,
                    url,
                    front,
                    "read",
                    path="/same.md",
                    knowledge_base="unconfigured",
                )
            )["isError"]
            assert (await call(client, url, front, "no_such_tool"))["isError"]
            for name in ("create_knowledge_base", "update_knowledge_base"):
                assert not (
                    await call(client, url, front, name, knowledge_base="first")
                )["isError"]
                assert all(tool != name for tool, _ in first.calls)

            second.sessions.clear()
            assert await call(
                client, url, front, "read", path="/a.md", knowledge_base="second"
            ) == tool_result("read from second")
            assert second.initializations == 2
            first.online = False
            listing = (await call(client, url, front, "list_knowledge_bases"))[
                "structuredContent"
            ]["result"]
            assert (
                "`first` — 不可用" in listing and "\n- `second`\n- `third`" in listing
            )
            assert (
                await call(
                    client, url, front, "read", path="/a.md", knowledge_base="first"
                )
            )["isError"]
            assert await call(
                client, url, front, "read", path="/a.md", knowledge_base="second"
            ) == tool_result("read from second")
            assert (await call(client, url, front, "guide"))["structuredContent"][
                "result"
            ].count("## Available Knowledge Bases") == 1

            forbidden = await client.post(
                url,
                headers={**front, "Origin": "https://example.invalid"},
                json=tool_call("read", path="/a.md", knowledge_base="second"),
            )
            assert forbidden.status_code == 403

            expired = await client.delete(url, headers=front)
            assert expired.is_success
            rejected = await client.post(
                url,
                headers=front,
                json=tool_call("read", path="/a.md", knowledge_base="second"),
            )
            assert rejected.status_code == 404


@pytest.mark.anyio
async def test_sse_chunk_arrives_before_backend_finishes():
    wiki = Wiki("first")
    async with (
        serve(wiki.app) as upstream,
        serve(create_app(configuration(first=upstream))) as url,
    ):
        async with httpx.AsyncClient(headers={"Accept": ACCEPT}, timeout=5) as client:
            front = await connect(client, url)
            payload = tool_call("read", knowledge_base="first", path="/large.md")
            payload["params"]["_meta"] = {"progressToken": "agent-token"}
            async with client.stream(
                "POST", url, json=payload, headers=front
            ) as response:
                response.raise_for_status()
                assert response.headers[SESSION_HEADER] == front[SESSION_HEADER]
                assert response.headers["Content-Type"].startswith("text/event-stream")
                assert response.headers["X-Accel-Buffering"] == "no"
                chunks = response.aiter_raw()
                progress = b""
                while not progress.endswith(b"\r\n\r\n"):
                    progress += await anext(chunks)
                assert b'"progressToken": "agent-token"' in progress
                assert not wiki.release.is_set()
                wiki.release.set()
                rest = b"".join([chunk async for chunk in chunks])
                assert rest == sse(rpc(1, tool_result("x" * 263000)))


@pytest.mark.anyio
async def test_disconnected_stream_releases_upstream_and_reused_request_id():
    wiki = Wiki("first")
    async with (
        serve(wiki.app) as upstream,
        serve(create_app(configuration(first=upstream))) as url,
    ):
        async with httpx.AsyncClient(headers={"Accept": ACCEPT}, timeout=5) as client:
            front = await connect(client, url)
            other_front = await connect(client, url)
            payload = tool_call("read", knowledge_base="first", path="/large.md")
            payload["params"]["_meta"] = {"progressToken": "agent-token"}
            async with client.stream(
                "POST", url, json=payload, headers=front
            ) as response:
                response.raise_for_status()
                chunks = response.aiter_raw()
                await anext(chunks)
                other_call = asyncio.create_task(
                    call(client, url, other_front, "read", path="/other.md")
                )
                finished, _ = await asyncio.wait({other_call}, timeout=0.05)
                assert not finished
            assert await other_call == tool_result("read from first")
            await asyncio.wait_for(wiki.stream_closed.wait(), timeout=2)


@pytest.mark.anyio
async def test_refuses_mismatched_workspace_and_uses_fallback_catalog():
    first, second = Wiki("wrong-workspace"), Wiki("second")
    first.online = False
    async with serve(first.app) as a, serve(second.app) as b:
        async with serve(create_app(configuration(first=a, second=b))) as url:
            async with httpx.AsyncClient(
                headers={"Accept": ACCEPT}, timeout=5
            ) as client:
                front = await connect(client, url)
                response = await client.post(
                    url,
                    headers=front,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert response.json()["result"]["tools"] == TOOLS
                first.online = True
                result = await call(
                    client, url, front, "read", knowledge_base="first", path="/a.md"
                )
                assert (
                    result["isError"]
                    and "slug 与配置不一致" in result["content"][0]["text"]
                )
                assert all(name != "read" for name, _ in first.calls)
                assert await call(
                    client, url, front, "read", knowledge_base="second", path="/a.md"
                ) == tool_result("read from second")
