"""Small Docker Engine client. Only a local Unix socket is ever used."""

import asyncio
from pathlib import Path
from uuid import uuid4

import httpx


class DockerError(Exception):
    pass


class Docker:
    def __init__(self, socket: str):
        self.client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket),
            base_url="http://docker",
            timeout=45,
            trust_env=False,
        )

    async def request(self, method, path, *, missing_ok=False, **kwargs):
        try:
            response = await self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DockerError(
                "无法连接本机 Docker，请检查 Docker 是否运行及 socket 权限"
            ) from exc
        if response.status_code == 404 and missing_ok:
            return None
        if response.is_error:
            try:
                reason = response.json()["message"]
            except (ValueError, KeyError):
                reason = f"HTTP {response.status_code}"
            raise DockerError(f"Docker 操作失败：{reason}")
        return response.json() if response.content else None

    async def containers(self):
        return await self.request("GET", "/containers/json", params={"all": "true"})

    async def inspect(self, container):
        return await self.request(
            "GET", f"/containers/{container}/json", missing_ok=True
        )

    async def create(self, name, spec):
        result = await self.request(
            "POST", "/containers/create", params={"name": name}, json=spec
        )
        return result["Id"]

    async def start(self, container):
        await self.request("POST", f"/containers/{container}/start")

    async def stop(self, container):
        await self.request("POST", f"/containers/{container}/stop", params={"t": 20})

    async def remove(self, container):
        # Never force a running container, and never delete volumes.
        await self.request("DELETE", f"/containers/{container}", missing_ok=True)

    async def helper(self, image, mounts, command):
        """Short-lived helper: no ports, no network, source mounts read-only."""
        container = await self.create(
            "llmwiki-content-" + uuid4().hex,
            {
                "Image": image,
                "Entrypoint": command,
                "Cmd": [],
                "NetworkDisabled": True,
                "Healthcheck": {"Test": ["NONE"]},
                "Labels": {
                    "llmwiki.proxy.helper": "true",
                    "llmwiki.proxy.owner": self.owner,
                },
                "HostConfig": {
                    "Mounts": mounts,
                    "NetworkMode": "none",
                    "ReadonlyRootfs": True,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                    "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
                },
            },
        )
        try:
            await self.start(container)
            async with asyncio.timeout(180):
                result = await self.request(
                    "POST",
                    f"/containers/{container}/wait",
                    params={"condition": "not-running"},
                    timeout=180,
                )
            if result["StatusCode"] != 0:
                raise DockerError("内容处理失败，请检查源文件或备份格式")
        finally:
            await self.stop(container)
            await self.remove(container)

    async def cleanup_helpers(self, owner):
        self.owner = owner
        for container in await self.containers():
            labels = container.get("Labels") or {}
            if (
                labels.get("llmwiki.proxy.helper") == "true"
                and labels.get("llmwiki.proxy.owner") == owner
            ):
                await self.stop(container["Id"])
                await self.remove(container["Id"])

    async def content(self, record, output_host, mode):
        script = Path(__file__).with_name("content.py").read_text()
        await self.helper(
            record.image,
            [
                {
                    "Type": "bind",
                    "Source": record.data_path,
                    "Target": "/source",
                    "ReadOnly": True,
                },
                {"Type": "bind", "Source": str(output_host), "Target": "/output"},
            ],
            ["python", "-c", script, mode, "/source", "/output", record.slug],
        )

    async def prepare_content(self, record):
        # Only a NEW destination is passed here. llmwiki rebuilds its own index;
        # the proxy never reads/copies/edits a SQLite file.
        script = (
            "import subprocess; "
            "subprocess.run(['python','/app/llmwiki','init','/workspace'],check=True); "
            "subprocess.run(['python','/app/llmwiki','reindex','/workspace','--yes'],check=True)"
        )
        await self.helper(
            record.image,
            [
                {"Type": "bind", "Source": record.data_path, "Target": "/workspace"},
            ],
            ["python", "-c", script],
        )

    async def close(self):
        await self.client.aclose()
