"""Opt-in integration check against a running console; uses two NEW instances.

Run from the repository root with: uv run --locked python scripts/verify-instance-lifecycle.py
Never writes existing knowledge bases. Test instances are removed, with their
new test data deliberately retained under the normal data retention policy.
"""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from llmwiki_mcp_proxy.backend import ACCEPT, Backend, read_result, tool_text  # noqa: E402
from llmwiki_mcp_proxy.config import BackendConfig  # noqa: E402


async def main():
    async with httpx.AsyncClient(
        headers={"Accept": ACCEPT}, timeout=180, trust_env=False
    ) as client:
        backend = Backend(BackendConfig("console", "http://127.0.0.1:3100/mcp"), client)
        await backend.initialize()

        async def invoke(name, *, expect_error=False, **arguments):
            # Lifecycle operations may take longer than the routing client's
            # five-second discovery timeout. Use the same session, with 180s.
            request_id = uuid4().hex
            response = await client.post(
                backend.config.url,
                headers=backend.session.headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            response.raise_for_status()
            result = await read_result(response, request_id)
            assert bool(result.get("isError")) == expect_error, result
            return result["content"][0]["text"] if expect_error else tool_text(result)

        original = json.loads(await invoke("list_instances"))
        original_hashes = {}
        for item in original:
            if item["available"]:
                text = await invoke(
                    "read", knowledge_base=item["slug"], path="/wiki/overview.md"
                )
                original_hashes[item["slug"]] = hashlib.sha256(
                    text.encode()
                ).hexdigest()
        prefix = "lifecycle-check-" + uuid4().hex[:8]
        a, b = prefix + "-a", prefix + "-b"
        evidence = {"instances": [a, b], "checks": []}
        try:
            await invoke("add_instance", slug=a, description="生命周期验收临时实例 A")
            await invoke("add_instance", slug=b, description="生命周期验收临时实例 B")
            assert a in await invoke("list_knowledge_bases")
            for slug in (a, b):
                text = await invoke(
                    "read", knowledge_base=slug, path="/wiki/overview.md"
                )
                assert not text.startswith("Error:"), text
                text = await invoke(
                    "create",
                    knowledge_base=slug,
                    title="Lifecycle proof",
                    content="lifecycle-retained-proof",
                    tags=["test"],
                    path="/wiki/proof.md",
                )
                assert not text.startswith("Error:"), text
            evidence["checks"].append("add/discover/clean scaffold/read/write")
            await invoke("add_instance", slug=a, description="重复", expect_error=True)
            await invoke(
                "add_instance", slug="中文", description="非法", expect_error=True
            )
            evidence["checks"].append("duplicate and non-ASCII rejection")
            await invoke("stop_instance", slug=a)
            await invoke("stop_instance", slug=a)
            state = next(
                i for i in json.loads(await invoke("list_instances")) if i["slug"] == a
            )
            assert state["status"] == "stopped" and not state["available"]
            await invoke(
                "read", knowledge_base=a, path="/wiki/proof.md", expect_error=True
            )
            assert "lifecycle-retained-proof" in await invoke(
                "read", knowledge_base=b, path="/wiki/proof.md"
            )
            await invoke(
                "create",
                knowledge_base=b,
                title="Isolation",
                content="other instance writable",
                tags=["test"],
                path="/wiki/isolation.md",
            )
            evidence["checks"].append("stop isolation/read+write and repeated stop")
            await invoke("start_instance", slug=a)
            await invoke("start_instance", slug=a)
            assert "lifecycle-retained-proof" in await invoke(
                "read", knowledge_base=a, path="/wiki/proof.md"
            )
            evidence["checks"].append("start recovery and repeated start")
            await invoke("remove_instance", slug=a)
            assert a not in await invoke("list_knowledge_bases")
            await invoke(
                "read", knowledge_base=a, path="/wiki/proof.md", expect_error=True
            )
            assert Path(state["data_path"], "wiki/proof.md").is_file()
            await invoke("remove_instance", slug=a)
            await invoke("add_instance", slug=a, description="恢复临时实例 A")
            assert "lifecycle-retained-proof" in await invoke(
                "read", knowledge_base=a, path="/wiki/proof.md"
            )
            evidence["checks"].append(
                "remove/data retained/same-name restore/repeated remove"
            )
        finally:
            for slug in (a, b):
                await invoke("remove_instance", slug=slug)
            for slug, previous in original_hashes.items():
                text = await invoke(
                    "read", knowledge_base=slug, path="/wiki/overview.md"
                )
                assert hashlib.sha256(text.encode()).hexdigest() == previous
            evidence["checks"].append("existing overview responses unchanged")
            await backend.close()
        print(json.dumps(evidence, ensure_ascii=False, indent=2))


asyncio.run(main())
