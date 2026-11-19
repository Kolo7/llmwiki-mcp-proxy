import asyncio
import hashlib
import io
import json
import zipfile
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from llmwiki_mcp_proxy import content
from llmwiki_mcp_proxy.app import Router, create_app
from llmwiki_mcp_proxy.console import Console
from llmwiki_mcp_proxy.lifecycle import Instance, LifecycleError
from test_lifecycle import environment
from test_proxy import ACCEPT, call, connect, serve


@pytest.fixture
def anyio_backend():
    return "asyncio"


def mock_preparation(engine, monkeypatch):
    async def prepare(record):
        # The production implementation asks llmwiki's CLI to initialize a fresh
        # index. Our file-based test wiki uses this marker instead of SQLite.
        (Path(record.data_path) / "slug").write_text("workspace")

    monkeypatch.setattr(engine, "prepare_content", prepare, raising=False)


@pytest.mark.anyio
async def test_web_and_mcp_share_state_create_stop_open_remove_restore(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        mock_preparation(engine, monkeypatch)
        async with (
            serve(create_app(config)) as url,
            httpx.AsyncClient(
                headers={"Accept": ACCEPT}, follow_redirects=False
            ) as client,
        ):
            base = url.removesuffix("/mcp")
            session = await connect(client, url)

            async def action(name, **data):
                return await client.post(
                    base + "/console/api/actions/" + name, json=data
                )

            async def overview():
                return (await client.get(base + "/console/api/instances")).json()

            page = await client.get(base + "/console")
            assert page.status_code == 200
            assert not any(
                word in page.text.lower()
                for word in ("login", "register", "账号", "登录")
            )
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert (
                await client.get(base + "/console/assets/console.js")
            ).status_code == 200
            rows = (await overview())["instances"]
            assert len(rows) == 2 and rows[0]["documents"] == 2
            for invalid in ("中文", "ABC", "../escape", "a_b", "", "x" * 64):
                assert (
                    await action("create", slug=invalid, description="项目")
                ).status_code == 400
            assert (
                await action("create", slug="web-space", description="网页项目")
            ).status_code == 200
            assert (
                await action("create", slug="web-space", description="重复")
            ).status_code == 400
            listing = json.loads(
                (await call(client, url, session, "list_instances"))["content"][0][
                    "text"
                ]
            )
            created = next(r for r in listing if r["slug"] == "web-space")
            assert created["available"] and "/wikis/web-space" in created["web_url"]
            opened = await client.get(base + "/console/open/web-space")
            assert (
                opened.status_code == 303
                and opened.headers["location"] == created["web_url"]
            )
            for _ in range(2):
                assert (await action("stop", slug="web-space")).status_code == 200
            assert (
                await client.get(base + "/console/open/web-space")
            ).status_code == 409
            assert len(engine.stops) == 1
            await call(client, url, session, "start_instance", slug="web-space")
            assert next(
                r for r in (await overview())["instances"] if r["slug"] == "web-space"
            )["available"]
            assert (await action("restart", slug="web-space")).status_code == 200
            assert (
                await action(
                    "update", slug="web-space", description="新描述", notes="备注"
                )
            ).status_code == 200
            listing = json.loads(
                (await call(client, url, session, "list_instances"))["content"][0][
                    "text"
                ]
            )
            assert (
                next(r for r in listing if r["slug"] == "web-space")["notes"] == "备注"
            )
            assert (await action("remove", slug="web-space")).status_code == 400
            assert (
                await action("remove", slug="web-space", confirm="wrong")
            ).status_code == 400
            proof = tmp_path / "new/web-space/wiki/proof.md"
            proof.write_text("keep-data")
            assert (
                await action("remove", slug="web-space", confirm="web-space")
            ).status_code == 200
            assert proof.read_text() == "keep-data"
            assert "web-space" not in {
                r["slug"] for r in (await overview())["instances"]
            }
            assert (
                await action("create", slug="web-space", description="恢复")
            ).status_code == 200
            assert proof.read_text() == "keep-data"
            batch = (
                await action(
                    "batch", action="stop", slugs=["web-space", "missing", "first"]
                )
            ).json()["results"]
            assert [r["success"] for r in batch] == [True, False, True]
            assert (await overview())["summary"]["stopped"] == 2
            assert (await overview())["history"]
            assert (await action("clear-history")).status_code == 400
            assert (await action("clear-history", confirm=True)).status_code == 200
            assert (await overview())["history"] == []
            assert engine.records["second"]["State"]["Running"]


@pytest.mark.anyio
async def test_clone_running_stopped_independent_backup_and_conflicts(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        mock_preparation(engine, monkeypatch)
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            source = tmp_path / "first"
            (source / "attachments").mkdir()
            (source / "attachments/image.png").write_bytes(b"binary\x00payload")
            (source / ".llmwiki").mkdir()
            private = source / ".llmwiki/index.db"
            private.write_bytes(b"DO NOT OPEN")
            before = {
                p.relative_to(source).as_posix(): p.read_bytes()
                for p in source.rglob("*")
                if p.is_file()
            }
            await console.provision("copy-one", "副本一", source="first")
            destination = tmp_path / "new/copy-one"
            assert (destination / "wiki/overview.md").read_text() == "original-first"
            assert (
                destination / "attachments/image.png"
            ).read_bytes() == b"binary\x00payload"
            assert not (destination / ".llmwiki/index.db").exists()
            assert (
                router.lifecycle.instances["copy-one"].port
                != router.lifecycle.instances["first"].port
            )
            (destination / "wiki/overview.md").write_text("only-copy")
            assert (source / "wiki/overview.md").read_text() == "original-first"
            (source / "wiki/new.md").write_text("only-source")
            assert not (destination / "wiki/new.md").exists()
            await router.lifecycle.call("stop_instance", {"slug": "first"})
            starts_before = list(engine.starts)
            await console.provision("copy-stopped", "停止源副本", source="first")
            assert engine.starts[:-1] == starts_before
            assert not engine.records["first"]["State"]["Running"]
            assert (
                tmp_path / "new/copy-stopped/wiki/new.md"
            ).read_text() == "only-source"
            _, backup = await console.capture(
                router.lifecycle.instances["first"], "snapshot"
            )
            await console.provision("imported", "备份恢复", backup=backup)
            assert (
                tmp_path / "new/imported/wiki/overview.md"
            ).read_text() == "original-first"
            assert (
                tmp_path / "new/imported/attachments/image.png"
            ).read_bytes() == b"binary\x00payload"
            with pytest.raises(LifecycleError, match="拒绝覆盖"):
                await console.provision("first", "冲突", backup=backup)
            await router.lifecycle.call("remove_instance", {"slug": "imported"})
            old_dir = tmp_path / "new/imported"
            (old_dir / "retained.txt").write_text("old preserved")
            await console.provision("imported", "同名备份恢复", backup=backup)
            assert (old_dir / "retained.txt").read_text() == "old preserved"
            assert ".restored" in router.lifecycle.instances["imported"].data_path
            assert router.lifecycle.instances["imported"].removed is False
            assert private.read_bytes() == before[".llmwiki/index.db"]
            for name, body in before.items():
                assert (source / name).read_bytes() == body


@pytest.mark.anyio
async def test_failures_rollback_no_source_changes_retry_and_crash_recovery(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        mock_preparation(engine, monkeypatch)
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            engine.fail_start = True
            for slug, kwargs in [
                ("bad-create", {}),
                ("bad-copy", {"source": "first"}),
                ("bad-import", {"backup": b"broken"}),
            ]:
                with pytest.raises(LifecycleError):
                    await console.provision(slug, "故障测试", **kwargs)
                assert (
                    slug not in router.backends
                    and slug not in router.lifecycle.instances
                )
                assert not (tmp_path / "new" / slug).exists()
                assert not any(
                    c["Config"]["Labels"].get("llmwiki.proxy.slug") == slug
                    for c in engine.records.values()
                )
            engine.fail_start = False
            await console.provision("bad-copy", "重试", source="first")
            assert next(
                r for r in await router.lifecycle.listing() if r["slug"] == "bad-copy"
            )["available"]
            assert (tmp_path / "first/wiki/overview.md").read_text() == "original-first"
            assert "first" not in engine.stops
            # Simulate power loss after a destination directory and journal exist.
            path = tmp_path / "new/interrupted"
            path.mkdir()
            (path / "partial.md").write_text("partial")
            record = Instance(
                "interrupted",
                "未完成",
                14999,
                str(path),
                "sha256:pinned",
                [],
                "missing",
                provisioning={"local_path": str(path), "previous": None},
            )
            router.lifecycle.instances["interrupted"] = record
            router.lifecycle.save()
        router = Router(config)
        async with router.run():
            assert "interrupted" not in router.lifecycle.instances
            assert not path.exists()
            assert any(
                p.name == "partial.md"
                for p in (tmp_path / "new/.console-failed").rglob("partial.md")
            )
            assert router.lifecycle.history()


def make_zip(files, manifest=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
        if manifest is not None:
            archive.writestr("manifest.json", json.dumps(manifest))
    return buffer.getvalue()


def test_backup_never_opens_sqlite_and_rejects_unsafe_corrupt_archives(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "wiki").mkdir()
    (source / "wiki/你好.md").write_text("---\ntitle: 中文\n---\ncontent")
    (source / ".llmwiki").mkdir()
    (source / ".llmwiki/index.db").write_bytes(b"secret")
    (source / "other.sqlite").write_bytes(b"secret")
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path.name not in {"index.db", "other.sqlite"}
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    archive = tmp_path / "backup.zip"
    content.snapshot(source, archive)
    assert content.statistics(source)["documents"] == 1
    destination = tmp_path / "target"
    destination.mkdir()
    content.restore(archive, destination)
    assert (destination / "wiki/你好.md").read_text() == (
        source / "wiki/你好.md"
    ).read_text()
    with pytest.raises(ValueError, match="拒绝覆盖"):
        content.restore(archive, destination)
    for name in (
        "../escape",
        "/escape",
        ".llmwiki/index.db",
        "wiki/test.sqlite",
        "wiki\\escape",
        "wiki/../escape",
        "wiki//bad.md",
    ):
        body = b"malicious"
        archive.write_bytes(
            make_zip(
                {"content/" + name: body},
                {
                    "format": "llmwiki-content-v1",
                    "files": {name: hashlib.sha256(body).hexdigest()},
                },
            )
        )
        with pytest.raises(ValueError):
            content.validate_archive(archive)
    archive.write_bytes(
        make_zip(
            {"content/wiki/a.md": b"tampered"},
            {"format": "llmwiki-content-v1", "files": {"wiki/a.md": "wrong"}},
        )
    )
    with pytest.raises(ValueError, match="校验"):
        content.validate_archive(archive)
    archive.write_bytes(b"not a ZIP")
    with pytest.raises(ValueError):
        content.validate_archive(archive)


@pytest.mark.anyio
async def test_loopback_boundary_csrf_import_export_and_no_public_config(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        mock_preparation(engine, monkeypatch)
        with pytest.raises(ValueError, match="127.0.0.1"):
            create_app(replace(config, host="0.0.0.0"))
        async with serve(create_app(config)) as url, httpx.AsyncClient() as client:
            base = url.removesuffix("/mcp")
            for headers in (
                {"Host": "evil.example"},
                {"Host": "192.168.1.2:3100"},
                {"Origin": "https://evil.example"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                response = await client.post(
                    base + "/console/api/actions/stop",
                    json={"slug": "first"},
                    headers=headers,
                )
                assert response.status_code == 403
            assert (
                await client.post(
                    base + "/console/api/actions/stop", data={"slug": "first"}
                )
            ).status_code == 415
            assert engine.stops == []
            backup = await client.get(base + "/console/api/instances/first/export")
            assert (
                backup.status_code == 200
                and backup.headers["content-type"] == "application/zip"
            )
            imported = await client.post(
                base + "/console/api/import?slug=restored&description=restored",
                content=backup.content,
                headers={"Content-Type": "application/zip"},
            )
            assert imported.status_code == 200
            assert (
                tmp_path / "new/restored/wiki/overview.md"
            ).read_text() == "original-first"
            imported = await client.post(
                base + "/console/api/import?slug=restored&description=conflict",
                content=backup.content,
            )
            assert imported.status_code == 400
        # Peer address is checked independently of Host and proxy headers.
        transport = httpx.ASGITransport(
            app=create_app(config), client=("192.168.1.2", 1234)
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:3100"
        ) as client:
            assert (await client.get("/console")).status_code == 403
            assert (
                await client.get("/console", headers={"X-Forwarded-For": "127.0.0.1"})
            ).status_code == 403


@pytest.mark.anyio
async def test_disconnect_finishes_console_transaction_and_health_isolation(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        mock_preparation(engine, monkeypatch)
        async with Router(config).run():
            pass
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            entered, release = asyncio.Event(), asyncio.Event()
            original = engine.start

            async def delayed(container):
                entered.set()
                await release.wait()
                await original(container)

            monkeypatch.setattr(engine, "start", delayed)
            caller = asyncio.create_task(
                console.shield(
                    console.tracked(
                        "create", {"slug": "disconnect-web", "description": "断线"}
                    )
                )
            )
            await entered.wait()
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert router.lifecycle.jobs
            release.set()
            await asyncio.gather(*router.lifecycle.jobs)
            assert (
                await router.lifecycle.status(
                    router.lifecycle.instances["disconnect-web"]
                )
            )["available"]
            engine.wikis["first"].slug = "mismatch"
            overview = await console.overview()
            rows = {r["slug"]: r for r in overview["instances"]}
            assert (
                rows["first"]["status"] == "error" and "slug" in rows["first"]["reason"]
            )
            assert rows["second"]["available"]


@pytest.mark.anyio
async def test_docker_content_helper_readonly_isolated_and_owned_cleanup(tmp_path):
    from llmwiki_mcp_proxy.docker import Docker
    from llmwiki_mcp_proxy.lifecycle import Instance

    requests = []

    async def respond(request):
        requests.append(request)
        if request.url.path == "/containers/json":
            return httpx.Response(
                200,
                json=[
                    {
                        "Id": "owned",
                        "Labels": {
                            "llmwiki.proxy.helper": "true",
                            "llmwiki.proxy.owner": "ours",
                        },
                    },
                    {
                        "Id": "foreign",
                        "Labels": {
                            "llmwiki.proxy.helper": "true",
                            "llmwiki.proxy.owner": "other",
                        },
                    },
                    {"Id": "source", "Labels": {}},
                ],
            )
        if request.url.path == "/containers/create":
            return httpx.Response(201, json={"Id": "helper"})
        if request.url.path.endswith("/wait"):
            return httpx.Response(200, json={"StatusCode": 0})
        return httpx.Response(204)

    docker = Docker("/unused")
    await docker.client.aclose()
    docker.client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://docker"
    )
    await docker.cleanup_helpers("ours")
    record = Instance(
        "source", "source", 3000, "/protected/source", "pinned", [], "source"
    )
    await docker.content(record, "/new/transfer", "snapshot")
    await docker.prepare_content(
        replace(record, slug="new", data_path="/new/destination")
    )
    specs = [
        json.loads(r.content) for r in requests if r.url.path == "/containers/create"
    ]
    assert specs[0]["HostConfig"]["Mounts"][0] == {
        "Type": "bind",
        "Source": "/protected/source",
        "Target": "/source",
        "ReadOnly": True,
    }
    assert specs[1]["HostConfig"]["Mounts"] == [
        {"Type": "bind", "Source": "/new/destination", "Target": "/workspace"}
    ]
    assert all(
        s["NetworkDisabled"]
        and s["HostConfig"]["NetworkMode"] == "none"
        and "PortBindings" not in s["HostConfig"]
        for s in specs
    )
    assert all(s["HostConfig"]["ReadonlyRootfs"] for s in specs)
    deleted = [r.url.path for r in requests if r.method == "DELETE"]
    assert deleted.count("/containers/helper") == 2 and "/containers/owned" in deleted
    assert "/containers/foreign" not in deleted and "/containers/source" not in deleted
    await docker.close()


def test_empty_directories_symlinks_size_limit_and_concurrent_edit(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    (source / "wiki/empty/nested").mkdir(parents=True)
    (source / "wiki/a.md").write_text("original")
    archive = tmp_path / "backup.zip"
    content.snapshot(source, archive)
    destination = tmp_path / "destination"
    destination.mkdir()
    content.restore(archive, destination)
    assert (destination / "wiki/empty/nested").is_dir()
    (source / "outside-link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        content.snapshot(source, archive)
    (source / "outside-link").unlink()
    with monkeypatch.context() as patch:
        patch.setattr(content, "MAX_BYTES", 1)
        with pytest.raises(ValueError, match="超过限制"):
            content.snapshot(source, archive)
    write = zipfile.ZipFile.writestr

    def concurrent_write(archive, name, body, *args, **kwargs):
        result = write(archive, name, body, *args, **kwargs)
        if name == "content/wiki/a.md":
            (source / "wiki/a.md").write_text("changed!")
        return result

    monkeypatch.setattr(zipfile.ZipFile, "writestr", concurrent_write)
    with pytest.raises(ValueError, match="发生变化"):
        content.snapshot(source, archive)


@pytest.mark.anyio
async def test_restart_failure_feedback_retry_and_console_empty_state(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            engine.fail_start = True
            with pytest.raises(LifecycleError, match="重启失败"):
                await console.tracked("restart", {"slug": "first"})
            record = router.lifecycle.instances["first"]
            assert record.operation == "" and record.error
            assert (await router.lifecycle.status(record))["status"] != "starting"
            assert (
                await router.lifecycle.status(router.lifecycle.instances["second"])
            )["available"]
            engine.fail_start = False
            await console.tracked("start", {"slug": "first"})
            assert (await router.lifecycle.status(record))["available"]
            for slug in ("first", "second"):
                await console.perform("remove", {"slug": slug, "confirm": slug})
            overview = await console.overview()
            assert overview["instances"] == [] and overview["summary"]["total"] == 0


@pytest.mark.anyio
async def test_interrupted_cleanup_failure_does_not_block_healthy_workspaces(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            await console.tracked(
                "create", {"slug": "interrupted-failure", "description": "临时"}
            )
            record = router.lifecycle.instances["interrupted-failure"]
            record.provisioning = {
                "local_path": str(tmp_path / "new/interrupted-failure"),
                "previous": None,
            }
            router.lifecycle.save()
        engine.fail_remove = True
        router = Router(config)
        async with router.run():
            states = {r["slug"]: r for r in await router.lifecycle.listing()}
            assert states["first"]["available"] and states["second"]["available"]
            assert states["interrupted-failure"]["status"] == "error"
            with pytest.raises(LifecycleError, match="事务未完成"):
                await router.lifecycle.call(
                    "start_instance", {"slug": "interrupted-failure"}
                )
            engine.fail_remove = False
            await router.lifecycle.call(
                "remove_instance", {"slug": "interrupted-failure"}
            )
            assert "interrupted-failure" not in router.lifecycle.instances
            assert "interrupted-failure" not in router.backends


@pytest.mark.anyio
async def test_failed_same_name_restore_keeps_tombstone_and_original_data(
    tmp_path, monkeypatch
):
    async with environment(tmp_path, monkeypatch) as (config, engine):
        router = Router(config)
        async with router.run():
            console = Console(router.lifecycle)
            await console.perform("remove", {"slug": "first", "confirm": "first"})
            original = dict(vars(router.lifecycle.instances["first"]))
            engine.fail_start = True
            with pytest.raises(LifecycleError, match="目标已撤回"):
                await console.perform(
                    "create", {"slug": "first", "description": "失败恢复"}
                )
            assert dict(vars(router.lifecycle.instances["first"])) == original
            assert original["removed"]
            assert "first" not in router.backends
            assert (tmp_path / "first/wiki/overview.md").read_text() == "original-first"
            engine.fail_start = False
            await console.perform(
                "create", {"slug": "first", "description": "成功恢复"}
            )
            assert (await router.lifecycle.status(router.lifecycle.instances["first"]))[
                "available"
            ]
            assert router.lifecycle.instances["first"].data_path == str(
                tmp_path / "first"
            )
