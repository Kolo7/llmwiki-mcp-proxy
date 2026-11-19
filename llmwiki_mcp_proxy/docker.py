"""Small Docker Engine client. Only a local Unix socket is ever used."""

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

    async def close(self):
        await self.client.aclose()
