"""Opt-in real Docker/Web/MCP acceptance. Writes ONLY new console-check-* spaces.

uv run --locked python scripts/verify-web-console.py
Original instances are inspected/read only. Temporary instances are removed
with their data retained, just like user deletions. Never accesses SQLite.
"""

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from llmwiki_mcp_proxy.backend import ACCEPT, Backend, read_result, tool_text  # noqa: E402
from llmwiki_mcp_proxy.config import BackendConfig  # noqa: E402
from llmwiki_mcp_proxy.content import inventory  # noqa: E402

BASE = "http://127.0.0.1:3100"


def fingerprint(rows):
    result = {}
    registry = json.loads(Path("data/control/instances.json").read_text())["instances"]
    for row in rows:
        root = Path(row["data_path"])
        info = json.loads(
            subprocess.check_output(
                ["docker", "inspect", registry[row["slug"]]["container"]]
            )
        )[0]
        result[row["slug"]] = {
            "url": row["url"],
            "description": row["description"],
            "container": {
                "Id": info["Id"],
                "Image": info["Image"],
                "Mounts": info["Mounts"],
                "PortBindings": info["HostConfig"]["PortBindings"],
                "Running": info["State"]["Running"],
            },
            "files": {
                name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                for name in inventory(root)
            },
        }
    return result


async def main():
    async with httpx.AsyncClient(
        headers={"Accept": ACCEPT}, timeout=240, trust_env=False
    ) as client:
        proxy = Backend(BackendConfig("console", BASE + "/mcp"), client)
        await proxy.initialize()

        async def invoke(name, **arguments):
            request_id = uuid4().hex
            response = await client.post(
                BASE + "/mcp",
                headers=proxy.session.headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            response.raise_for_status()
            return tool_text(await read_result(response, request_id))

        async def overview():
            response = await client.get(BASE + "/console/api/instances")
            response.raise_for_status()
            return response.json()

        async def action(name, **data):
            response = await client.post(
                BASE + "/console/api/actions/" + name, json=data
            )
            response.raise_for_status()
            result = response.json()
            assert "error" not in result, result
            return result

        original = json.loads(await invoke("list_instances"))
        before = fingerprint(original)
        prefix = "console-check-" + uuid4().hex[:8]
        a, b, c, d, e = [prefix + "-" + suffix for suffix in "abcde"]
        evidence = {"temporary_slugs": [a, b, c, d, e], "checks": []}
        try:
            page = await client.get(BASE + "/console")
            assert page.status_code == 200 and 'id="create-button"' in page.text
            assert not any(word in page.text for word in ("登录", "注册", "账号"))
            data = await overview()
            assert {r["slug"] for r in data["instances"]} == {
                r["slug"] for r in original
            }
            assert all(
                r["documents"] is not None
                and r["bytes"] is not None
                and r["updated_at"]
                for r in data["instances"]
            )
            evidence["checks"].append("overview/metadata/resources/no account UI")
            for slug in ("中文", "ABC", "../escape"):
                assert (
                    await client.post(
                        BASE + "/console/api/actions/create",
                        json={"slug": slug, "description": "非法"},
                    )
                ).status_code == 400
            await action("create", slug=a, description="控制台验收临时源")
            assert a in await invoke("list_knowledge_bases")
            assert (
                await client.post(
                    BASE + "/console/api/actions/create",
                    json={"slug": a, "description": "重复"},
                )
            ).status_code == 400
            await invoke(
                "create",
                knowledge_base=a,
                path="/wiki/proof.md",
                title="Proof",
                content="console-source-original",
                tags=["test"],
            )
            source = next(
                r for r in json.loads(await invoke("list_instances")) if r["slug"] == a
            )
            # Nested binary assets and empty text are ordinary public content.
            root = Path(source["data_path"])
            (root / "attachments").mkdir()
            (root / "attachments/binary.png").write_bytes(b"binary\x00asset")
            evidence["checks"].append("create/MCP discovery/ASCII/duplicate validation")
            await action("clone", source=a, slug=b, description="运行源复制")
            assert "console-source-original" in await invoke(
                "read", knowledge_base=b, path="/wiki/proof.md"
            )
            target = next(r for r in (await overview())["instances"] if r["slug"] == b)
            assert (
                Path(target["data_path"]) / "attachments/binary.png"
            ).read_bytes() == b"binary\x00asset"
            assert target["available"] and target["web_url"] != source["web_url"]
            opened = await client.get(BASE + "/console/open/" + b)
            assert (
                opened.status_code == 303
                and opened.headers["location"] == target["web_url"]
            )
            assert (await client.get(target["web_url"])).status_code == 200
            await invoke(
                "create",
                knowledge_base=b,
                path="/wiki/copy-only.md",
                title="Copy only",
                content="copy-independent",
                tags=["test"],
            )
            await invoke(
                "create",
                knowledge_base=a,
                path="/wiki/source-only.md",
                title="Source only",
                content="source-independent",
                tags=["test"],
            )
            assert not (root / "wiki/copy-only.md").exists()
            assert not (Path(target["data_path"]) / "wiki/source-only.md").exists()
            evidence["checks"].append(
                "running clone/content/binary/new URL/Web redirect/independent writes"
            )
            await action("stop", slug=a)
            await action("stop", slug=a)
            assert (await client.get(BASE + "/console/open/" + a)).status_code == 409
            await action("clone", source=a, slug=c, description="停止源复制")
            rows = {r["slug"]: r for r in json.loads(await invoke("list_instances"))}
            assert rows[a]["status"] == "stopped" and rows[c]["available"]
            assert "source-independent" in await invoke(
                "read", knowledge_base=c, path="/wiki/source-only.md"
            )
            evidence["checks"].append(
                "stopped clone/source remains stopped/idempotent stop"
            )
            export = await client.get(BASE + "/console/api/instances/" + a + "/export")
            assert (
                export.status_code == 200
                and export.headers["content-type"] == "application/zip"
            )
            imported = await client.post(
                BASE + f"/console/api/import?slug={d}&description=backup-restore",
                content=export.content,
                headers={"Content-Type": "application/zip"},
            )
            assert imported.status_code == 200, imported.text
            assert "console-source-original" in await invoke(
                "read", knowledge_base=d, path="/wiki/proof.md"
            )
            assert (
                await client.post(
                    BASE + f"/console/api/import?slug={d}&description=conflict",
                    content=export.content,
                )
            ).status_code == 400
            corrupt = await client.post(
                BASE + f"/console/api/import?slug={prefix}-bad&description=bad",
                content=b"corrupt",
            )
            assert corrupt.status_code == 400 and prefix + "-bad" not in {
                r["slug"] for r in (await overview())["instances"]
            }
            evidence["checks"].append(
                "stopped export/import/hash integrity/conflict/corrupt rollback"
            )
            batch = (
                await action("batch", action="start", slugs=[a, prefix + "-missing", b])
            )["results"]
            assert [r["success"] for r in batch] == [True, False, True]
            await action("restart", slug=b)
            await action(
                "update", slug=b, description="副本描述已更新", notes="console-test"
            )
            assert "副本描述已更新" in await invoke("list_instances")
            evidence["checks"].append("batch partial failure/restart/edit/shared state")
            assert (
                await client.post(
                    BASE + "/console/api/actions/remove", json={"slug": a}
                )
            ).status_code == 400
            await action("remove", slug=a, confirm=a)
            assert a not in await invoke("list_knowledge_bases")
            assert (root / "wiki/proof.md").exists()
            await action("create", slug=a, description="恢复临时源")
            assert "console-source-original" in await invoke(
                "read", knowledge_base=a, path="/wiki/proof.md"
            )
            evidence["checks"].append("confirmation/remove preserve/same-name recovery")
            for headers in (
                {"Host": "evil.example"},
                {"Origin": "https://evil.example"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                assert (
                    await client.post(
                        BASE + "/console/api/actions/stop",
                        json={"slug": a},
                        headers=headers,
                    )
                ).status_code == 403
            evidence["checks"].append("Host/Origin/cross-site boundary")
            # Exercise the read-only helper for adopted source directories that
            # are intentionally not mounted into the proxy. No original writes.
            origin = original[0]["slug"]
            await action(
                "clone", source=origin, slug=e, description="原空间只读复制验收"
            )
            target = next(r for r in (await overview())["instances"] if r["slug"] == e)
            copied = {
                name: hashlib.sha256(
                    (Path(target["data_path"]) / name).read_bytes()
                ).hexdigest()
                for name in before[origin]["files"]
            }
            assert copied == before[origin]["files"]
            evidence["checks"].append(
                "adopted source read-only helper/all copied content hashes"
            )
        finally:
            for slug in (a, b, c, d, e, prefix + "-bad"):
                response = await client.post(
                    BASE + "/console/api/actions/remove",
                    json={"slug": slug, "confirm": slug},
                )
                assert response.status_code == 200, response.text
            after = json.loads(await invoke("list_instances"))
            originals_after = [r for r in after if r["slug"] in before]
            assert fingerprint(originals_after) == before, (
                "Original workspace contents changed"
            )
            assert all(
                r["available"]
                == next(o for o in original if o["slug"] == r["slug"])["available"]
                for r in originals_after
            )
            evidence["checks"].append(
                "original slugs/descriptions/addresses/all content hashes/availability unchanged"
            )
            await proxy.close()
        print(json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
