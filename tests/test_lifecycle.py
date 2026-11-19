import asyncio
import copy
import json
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.responses import JSONResponse

from llmwiki_mcp_proxy import lifecycle
from llmwiki_mcp_proxy.app import Router, create_app
from llmwiki_mcp_proxy.backend import ACCEPT, SESSION_HEADER
from llmwiki_mcp_proxy.config import BackendConfig, Config, LifecycleConfig
from llmwiki_mcp_proxy.docker import Docker, DockerError
from test_proxy import Wiki, TOOLS, call, connect, rpc, serve, tool_result


@pytest.fixture
def anyio_backend():
    return "asyncio"


class DiskWiki(Wiki):
    def __init__(self, path, slug):
        self.path = Path(path)
        super().__init__(slug)

    async def handle(self, request):
        if request.method == "POST" and self.online:
            payload = await request.json()
            if payload["method"] == "tools/call" and self.sessions.get(
                request.headers.get(SESSION_HEADER)
            ):
                args = payload["params"].get("arguments", {})
                name = payload["params"]["name"]
                if name == "update_knowledge_base":
                    self.slug = args["name"]
                    (self.path / "slug").write_text(self.slug)
                    return JSONResponse(rpc(payload["id"], tool_result("updated")))
                if name in {"read", "create"}:
                    file = self.path / args["path"].lstrip("/")
                    if name == "create":
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_text(args["content"])
                        result = "created"
                    else:
                        result = (
                            file.read_text() if file.exists() else "Error: not found"
                        )
                    return JSONResponse(rpc(payload["id"], tool_result(result)))
        return await super().handle(request)


@asynccontextmanager
async def serve_port(app, port):
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_config=None, access_log=False
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await task


class Engine:
    """Docker double with real loopback MCP servers and preserved wiki files."""

    def __init__(self, stack):
        self.stack = stack
        self.records = {}
        self.wikis = {}
        self.starts, self.stops, self.removes, self.specs = [], [], [], []
        self.fail_start = False
        self.port_race = False
        self.fail_remove = False

    def seed(self, slug, port, path):
        self.records[slug] = {
            "Id": slug,
            "Name": slug,
            "Image": "sha256:pinned",
            "State": {"Running": True},
            "Config": {
                "Env": ["MODE=local", "WORKSPACE_PATH=/workspace"],
                "Labels": {},
            },
            "Mounts": [
                {
                    "Destination": "/workspace",
                    "Type": "bind",
                    "Source": str(path),
                    "RW": True,
                }
            ],
            "HostConfig": {
                "PortBindings": {
                    "3000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]
                }
            },
        }

    async def containers(self):
        return [
            {
                "Id": id_,
                "Ports": [
                    {
                        "PublicPort": int(
                            info["HostConfig"]["PortBindings"]["3000/tcp"][0][
                                "HostPort"
                            ]
                        )
                    }
                ],
            }
            for id_, info in self.records.items()
        ]

    async def inspect(self, id_):
        return copy.deepcopy(self.records.get(id_))

    async def create(self, name, spec):
        path = Path(spec["HostConfig"]["Binds"][0].removesuffix(":/workspace"))
        slug = (path / "slug").read_text() if (path / "slug").exists() else "workspace"
        wiki = DiskWiki(path, slug)
        wiki.online = False
        port = int(spec["HostConfig"]["PortBindings"]["3000/tcp"][0]["HostPort"])
        await self.stack.enter_async_context(serve_port(wiki.app, port))
        self.seed(name, port, path)
        self.records[name]["State"]["Running"] = False
        self.records[name]["Config"]["Labels"] = spec["Labels"]
        self.wikis[name] = wiki
        self.specs.append(copy.deepcopy(spec))
        return name

    async def start(self, id_):
        if self.fail_start:
            raise DockerError("镜像启动失败")
        if self.port_race:
            self.port_race = False
            raise DockerError("port is already allocated")
        self.starts.append(id_)
        self.records[id_]["State"]["Running"] = True
        self.wikis[id_].online = True

    async def stop(self, id_):
        self.stops.append(id_)
        self.records[id_]["State"]["Running"] = False
        self.wikis[id_].online = False

    async def remove(self, id_):
        if self.fail_remove:
            raise DockerError("暂时无法移除")
        assert not self.records[id_]["State"]["Running"]
        self.removes.append(id_)
        del self.records[id_]

    async def close(self):
        pass


@asynccontextmanager
async def environment(tmp_path, monkeypatch):
    async with AsyncExitStack() as stack:
        engine = Engine(stack)
        urls = {}
        for slug in ("first", "second"):
            path = tmp_path / slug
            path.mkdir()
            (path / "slug").write_text(slug)
            (path / "wiki").mkdir()
            (path / "wiki" / "overview.md").write_text(f"original-{slug}")
            wiki = DiskWiki(path, slug)
            url = await stack.enter_async_context(serve(wiki.app))
            port = int(url.split(":")[2].split("/")[0])
            engine.seed(slug, port, path)
            engine.wikis[slug] = wiki
            urls[slug] = BackendConfig(slug, url, f"项目 {slug}")
        monkeypatch.setattr(lifecycle, "Docker", lambda _: engine)
        settings = LifecycleConfig(
            tmp_path / "state",
            tmp_path / "new",
            tmp_path / "new",
            first_port=14000,
            readiness_timeout=0.1,
        )
        yield Config("127.0.0.1", 3100, "first", urls, settings), engine


@pytest.mark.anyio
async def test_full_lifecycle_through_unchanged_connector(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        # Seed tools include a writable tool for routing; original schemas preserved.
        from test_proxy import SIMPLE_TOOLS

        monkeypatch.setattr(
            "test_proxy.SIMPLE_TOOLS",
            [
                *SIMPLE_TOOLS,
                {
                    "name": "create",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"knowledge_base": {"type": "string"}},
                    },
                },
            ],
        )
        async with (
            serve(create_app(config)) as url,
            httpx.AsyncClient(headers={"Accept": ACCEPT}) as client,
        ):
            front = await connect(client, url)

            async def invoke(name, **args):
                return await call(client, url, front, name, **args)

            response = await client.post(
                url,
                headers=front,
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            )
            tools = response.json()["result"]["tools"]
            assert [
                t for t in tools if t["name"] in {t["name"] for t in TOOLS}
            ] == TOOLS
            assert lifecycle.MANAGEMENT_NAMES <= {t["name"] for t in tools}
            assert not (
                await invoke("add_instance", slug="project-x", description="项目 X")
            )["isError"]
            assert "project-x" in str(await invoke("list_knowledge_bases"))
            await invoke(
                "create",
                knowledge_base="project-x",
                path="/wiki/proof.md",
                content="retained",
            )
            assert "retained" in str(
                await invoke("read", knowledge_base="project-x", path="/wiki/proof.md")
            )
            assert (await invoke("add_instance", slug="project-x", description="重复"))[
                "isError"
            ]
            for invalid in ("中文", "ABC", "../escape", "a_b", "", "x" * 64):
                assert (
                    await invoke("add_instance", slug=invalid, description="invalid")
                )["isError"]
            assert (await invoke("add_instance", slug="empty", description=" "))[
                "isError"
            ]
            for _ in range(2):
                assert not (await invoke("stop_instance", slug="project-x"))["isError"]
            assert len(engine.stops) == 1
            listing = json.loads((await invoke("list_instances"))["content"][0]["text"])
            assert (
                next(r for r in listing if r["slug"] == "project-x")["status"]
                == "stopped"
            )
            assert (
                await invoke("read", knowledge_base="project-x", path="/wiki/proof.md")
            )["isError"]
            assert "original-second" in str(
                await invoke("read", knowledge_base="second", path="/wiki/overview.md")
            )
            for _ in range(2):
                assert not (await invoke("start_instance", slug="project-x"))["isError"]
            assert (
                len(engine.starts) == 2
            )  # add + restart; repeated start doesn't call Docker
            assert "retained" in str(
                await invoke("read", knowledge_base="project-x", path="/wiki/proof.md")
            )
            assert not (await invoke("remove_instance", slug="project-x"))["isError"]
            assert "project-x" not in str(await invoke("list_knowledge_bases"))
            assert (tmp_path / "new/project-x/wiki/proof.md").read_text() == "retained"
            assert (
                await invoke("read", knowledge_base="project-x", path="/wiki/proof.md")
            )["isError"]
            assert not (await invoke("remove_instance", slug="project-x"))["isError"]
            assert not (
                await invoke("add_instance", slug="project-x", description="恢复")
            )["isError"]
            assert "retained" in str(
                await invoke("read", knowledge_base="project-x", path="/wiki/proof.md")
            )
            assert not engine.stops.count("first") and not engine.stops.count("second")
            assert all(spec["Image"] == "sha256:pinned" for spec in engine.specs)
            assert all(
                spec["HostConfig"]["PortBindings"]["3000/tcp"][0]["HostIp"]
                == "127.0.0.1"
                for spec in engine.specs
            )


@pytest.mark.anyio
async def test_restart_preserves_stops_tombstones_catalog_and_restores_adopted(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        router = Router(config)
        async with router.run():
            await router.lifecycle.call("stop_instance", {"slug": "first"})
            await router.lifecycle.call("remove_instance", {"slug": "second"})
        router = Router(config)
        async with router.run():
            assert set(router.backends) == {"first"}
            assert not engine.records["first"]["State"]["Running"]
            assert {t.name for t in await router.list_tools()} >= {
                "read",
                *lifecycle.MANAGEMENT_NAMES,
            }
            await router.lifecycle.call(
                "add_instance", {"slug": "second", "description": "恢复原实例"}
            )
            assert (await router.backends["second"].check_workspace())[0]
            assert (
                tmp_path / "second/wiki/overview.md"
            ).read_text() == "original-second"
            assert router.lifecycle.instances["second"].data_path == str(
                tmp_path / "second"
            )
            await router.lifecycle.call("remove_instance", {"slug": "first"})
            await router.lifecycle.call("remove_instance", {"slug": "second"})
        # All routes including default removed: management remains usable after reboot.
        router = Router(config)
        async with router.run():
            assert not router.backends
            assert "read" in {t.name for t in await router.list_tools()}
            assert "add_instance" in await router.guide()
            assert await router.lifecycle.listing() == []


@pytest.mark.anyio
async def test_failure_recovery_port_race_concurrent_conflict_and_lock(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        router = Router(config)
        async with router.run():
            other = Router(config)
            with pytest.raises(lifecycle.LifecycleError, match="第二个"):
                async with other.run():
                    pass
            engine.port_race = True
            await router.lifecycle.call(
                "add_instance", {"slug": "port-race", "description": "自动重分配"}
            )
            assert len(engine.specs) == 2
            assert (
                engine.specs[0]["HostConfig"]["PortBindings"]
                != engine.specs[1]["HostConfig"]["PortBindings"]
            )
            results = await asyncio.gather(
                *(
                    router.lifecycle.call(
                        "add_instance", {"slug": "concurrent", "description": "并发"}
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            )
            assert sum(isinstance(r, lifecycle.LifecycleError) for r in results) == 1
            engine.fail_start = True
            with pytest.raises(lifecycle.LifecycleError, match="数据已保留"):
                await router.lifecycle.call(
                    "add_instance", {"slug": "retry", "description": "失败重试"}
                )
            assert not next(
                r for r in await router.lifecycle.listing() if r["slug"] == "retry"
            )["available"]
            engine.fail_start = False
            await router.lifecycle.call("start_instance", {"slug": "retry"})
            assert next(
                r for r in await router.lifecycle.listing() if r["slug"] == "retry"
            )["available"]
            engine.fail_remove = True
            with pytest.raises(lifecycle.LifecycleError):
                await router.lifecycle.call("remove_instance", {"slug": "retry"})
            assert not next(
                r for r in await router.lifecycle.listing() if r["slug"] == "retry"
            )["available"]
        engine.fail_remove = False
        router = Router(config)
        async with router.run():
            assert "retry" not in router.backends  # interrupted remove reconciled


@pytest.mark.anyio
async def test_rejects_public_container_and_untracked_data(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        engine.records["first"]["HostConfig"]["PortBindings"]["3000/tcp"][0][
            "HostIp"
        ] = "0.0.0.0"
        with pytest.raises(lifecycle.LifecycleError, match="127.0.0.1"):
            async with Router(config).run():
                pass
        engine.records["first"]["HostConfig"]["PortBindings"]["3000/tcp"][0][
            "HostIp"
        ] = "127.0.0.1"
        router = Router(config)
        async with router.run():
            path = tmp_path / "new/untracked"
            path.mkdir(parents=True)
            (path / "valuable").write_text("preserve")
            with pytest.raises(lifecycle.LifecycleError, match="拒绝覆盖"):
                await router.lifecycle.call(
                    "add_instance", {"slug": "untracked", "description": "未知目录"}
                )
            assert (path / "valuable").read_text() == "preserve"


@pytest.mark.anyio
async def test_engine_delete_never_forces_or_deletes_volumes():
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(204)

    engine = Docker("/unused")
    await engine.client.aclose()
    engine.client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://docker"
    )
    await engine.remove("owned")
    await engine.close()
    assert requests[0].url.path == "/containers/owned"
    assert not requests[0].url.query


@pytest.mark.anyio
async def test_disconnected_caller_finishes_and_occupied_port_is_skipped(
    tmp_path, monkeypatch
):
    import socket
    from dataclasses import replace

    async with environment(tmp_path, monkeypatch) as (config, engine):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            port = occupied.getsockname()[1]
            config = replace(
                config, lifecycle=replace(config.lifecycle, first_port=port)
            )
            router = Router(config)
            async with router.run():
                entered, release = asyncio.Event(), asyncio.Event()
                original_start = engine.start

                async def slow_start(container):
                    entered.set()
                    await release.wait()
                    await original_start(container)

                monkeypatch.setattr(engine, "start", slow_start)
                caller = asyncio.create_task(
                    router.lifecycle.call(
                        "add_instance", {"slug": "disconnect", "description": "断线"}
                    )
                )
                await entered.wait()
                assert router.lifecycle.instances["disconnect"].port != port
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                jobs = list(router.lifecycle.jobs)
                assert jobs
                # Unrelated requests continue while a management operation waits.
                assert (await router.backends["second"].check_workspace())[0]
                release.set()
                await asyncio.gather(*jobs)
                state = next(
                    r
                    for r in await router.lifecycle.listing()
                    if r["slug"] == "disconnect"
                )
                assert state["available"]


@pytest.mark.anyio
async def test_one_unhealthy_seed_does_not_block_or_rename_others(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        engine.wikis["first"].online = False
        router = Router(config)
        # A running but unhealthy seed must only get one bounded probe at boot,
        # rather than holding the entire proxy startup for the readiness timeout.
        async with asyncio.timeout(3):
            async with router.run():
                states = {r["slug"]: r for r in await router.lifecycle.listing()}
                assert (
                    not states["first"]["available"] and states["second"]["available"]
                )
                assert "read" in {tool.name for tool in await router.list_tools()}
                engine.wikis["first"].online = True
                engine.wikis["first"].slug = "wrong-slug"
                with pytest.raises(lifecycle.LifecycleError, match="slug"):
                    await router.lifecycle.call("start_instance", {"slug": "first"})
                assert engine.wikis["first"].slug == "wrong-slug"
                engine.wikis["first"].slug = "first"
                await router.lifecycle.call("start_instance", {"slug": "first"})
                assert (await router.backends["first"].check_workspace())[0]
