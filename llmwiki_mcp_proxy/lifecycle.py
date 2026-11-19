"""Persistent, data-preserving local instance lifecycle controller.

The registry is authoritative after the first adoption. Removed entries are
retained as recovery records, so YAML seeds cannot resurrect a removed route.
Only llmwiki's MCP API initializes a new workspace; no SQLite access is used.
"""

import asyncio
import fcntl
import json
import logging
import os
import re
import socket
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

from mcp.types import Tool

from .backend import Backend, BackendError, tool_text
from .config import BackendConfig
from .docker import Docker, DockerError

logger = logging.getLogger(__name__)


def management_tools():
    definitions = [
        (
            "list_instances",
            "列出全部本机实例的实际运行状态、可路由状态、地址、描述和保留数据路径。",
            {},
        ),
        (
            "add_instance",
            "新增并启动本机 llmwiki 实例。自动分配端口和初始化；同名已移除实例恢复保留数据。slug 只允许 ASCII 小写字母、数字、连字符。",
            {"slug": {"type": "string"}, "description": {"type": "string"}},
        ),
        (
            "start_instance",
            "启动已有实例并等待可路由；重复启动无副作用。",
            {"slug": {"type": "string"}},
        ),
        (
            "stop_instance",
            "停止实例释放资源，保留全部数据；不影响其他实例。重复停止无副作用。",
            {"slug": {"type": "string"}},
        ),
        (
            "remove_instance",
            "先停止再移除实例及路由，始终保留数据；用 add_instance 同名恢复。不提供数据清除功能。",
            {"slug": {"type": "string"}},
        ),
    ]
    return [
        Tool(
            name=name,
            description=description,
            inputSchema={
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            },
        )
        for name, description, properties in definitions
    ]


MANAGEMENT_NAMES = {tool.name for tool in management_tools()}


class LifecycleError(Exception):
    pass


def atomic_json(path: Path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@dataclass
class Instance:
    slug: str
    description: str
    port: int
    data_path: str
    image: str
    env: list[str]
    container: str
    desired: str = "running"
    removed: bool = False
    initializing: bool = False
    operation: str = ""
    error: str = ""
    notes: str = ""
    provisioning: dict | None = None

    @property
    def config(self):
        return BackendConfig(
            self.slug, f"http://127.0.0.1:{self.port}/mcp", self.description
        )


class Lifecycle:
    def __init__(self, router, docker=None):
        self.router = router
        self.settings = router.config.lifecycle
        self.docker = docker or Docker(self.settings.socket)
        self.instances: dict[str, Instance] = {}
        self.lock = asyncio.Lock()
        self.jobs = set()
        self.registry_lock = None
        self.owner = ""
        self.template = {}

    @property
    def registry(self):
        return self.settings.state_dir / "instances.json"

    def save(self):
        atomic_json(
            self.registry,
            {
                "version": 1,
                "owner": self.owner,
                "template": self.template,
                "instances": {
                    slug: asdict(record) for slug, record in self.instances.items()
                },
            },
        )

    def history(self, action=None, slug="", result="", success=True):
        path = self.settings.state_dir / "history.json"
        entries = json.loads(path.read_text()) if path.exists() else []
        if action:
            entries.insert(
                0,
                {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "action": action,
                    "slug": slug,
                    "success": success,
                    "result": result,
                },
            )
            atomic_json(path, entries[:300])
        return entries

    def local_path(self, record):
        path = Path(record.data_path)
        if path.is_relative_to(self.settings.data_root):
            return self.settings.local_data_root / path.relative_to(
                self.settings.data_root
            )
        return path

    async def rollback_provision(self, record):
        """Unpublish an interrupted NEW target; preserve its files in quarantine."""
        journal = record.provisioning
        info = await self.inspect(record)
        if info:
            if info["State"]["Running"]:
                await self.docker.stop(record.container)
            await self.docker.remove(record.container)
        local = self.local_path(record)
        if not journal.get("retain_existing") and local.exists():
            failed = self.settings.local_data_root / ".console-failed" / uuid4().hex
            failed.parent.mkdir(parents=True, exist_ok=True)
            local.rename(failed)
        self.router.backends.pop(record.slug, None)
        previous = journal.get("previous")
        if previous:
            self.instances[record.slug] = Instance(**previous)
        else:
            self.instances.pop(record.slug, None)
        self.save()
        self.history(
            "rollback",
            record.slug,
            "未完成的新建目标已撤回，原数据不变；生成文件保留在隔离目录",
        )

    def publish(self, record):
        backend = self.router.backends.get(record.slug)
        if backend is None or backend.config.url != record.config.url:
            backend = self.router.backends[record.slug] = Backend(
                record.config, self.router.client
            )
        else:
            backend.config = record.config
        backend.unavailable_reason = (
            f"创建未完成，目标不可用：{record.error}"
            if record.provisioning and record.error
            else "实例已停止，请调用 start_instance 恢复"
            if record.desired == "stopped"
            else f"实例正在{record.operation}，请稍后重试"
            if record.operation
            else None
        )
        return backend

    @staticmethod
    def validate_container(info, port, data_path=None):
        bindings = info["HostConfig"].get("PortBindings") or {}
        expected = [{"HostIp": "127.0.0.1", "HostPort": str(port)}]
        if (
            bindings != {"3000/tcp": expected}
            or info["HostConfig"].get("NetworkMode") == "host"
        ):
            raise LifecycleError("实例必须仅发布 127.0.0.1 上的单个 3000/tcp 端口")
        mounts = [
            m
            for m in info.get("Mounts", [])
            if m["Destination"] == "/workspace" and m["Type"] == "bind" and m.get("RW")
        ]
        env = info["Config"].get("Env", [])
        if (
            len(mounts) != 1
            or "MODE=local" not in env
            or "WORKSPACE_PATH=/workspace" not in env
        ):
            raise LifecycleError(
                "只能接管具有独立 /workspace 可写目录的 local 模式 llmwiki"
            )
        if data_path is not None and mounts[0]["Source"] != data_path:
            raise LifecycleError("容器数据挂载已改变，拒绝操作以保护数据")
        return mounts[0]["Source"]

    async def open(self):
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        self.registry_lock = (self.settings.state_dir / "controller.lock").open("a")
        try:
            fcntl.flock(self.registry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LifecycleError(
                "已有控制台使用此状态目录，不能启动第二个管理进程"
            ) from exc
        if self.registry.exists():
            raw = json.loads(self.registry.read_text(encoding="utf-8"))
            if raw["version"] != 1:
                raise LifecycleError("实例状态文件版本不兼容")
            self.owner, self.template = raw["owner"], raw["template"]
            self.instances = {
                slug: Instance(**value) for slug, value in raw["instances"].items()
            }
        else:
            self.owner = uuid4().hex
            containers = [
                await self.docker.inspect(c["Id"])
                for c in await self.docker.containers()
            ]
            for slug, backend in self.router.config.backends.items():
                port = urlsplit(backend.url).port or 80
                matches = [
                    info
                    for info in containers
                    if info
                    and any(
                        binding.get("HostPort") == str(port)
                        for binding in (
                            info["HostConfig"].get("PortBindings") or {}
                        ).get("3000/tcp", [])
                    )
                ]
                if len(matches) != 1:
                    raise LifecycleError(
                        f"无法唯一识别 `{slug}` 在端口 {port} 的本机 Docker 实例"
                    )
                info = matches[0]
                path = self.validate_container(info, port)
                self.instances[slug] = Instance(
                    slug,
                    backend.description,
                    port,
                    path,
                    info["Image"],
                    info["Config"]["Env"],
                    info["Id"],
                    desired="running" if info["State"]["Running"] else "stopped",
                )
                if not self.template:
                    self.template = {
                        "image": info["Image"],
                        "env": info["Config"]["Env"],
                    }
            self.save()
        if hasattr(self.docker, "cleanup_helpers"):
            try:
                await self.docker.cleanup_helpers(self.owner)
            except DockerError as exc:
                logger.warning("辅助容器清理暂不可用：%s", exc)
        # Recover unfinished console transactions before exposing any routes.
        for record in list(self.instances.values()):
            if record.provisioning:
                try:
                    await self.rollback_provision(record)
                except (DockerError, LifecycleError, OSError) as exc:
                    record.operation, record.error = (
                        "",
                        f"撤回未完成目标失败：{exc}；重启代理可重试",
                    )
                    self.save()
                    logger.warning("实例 %s 撤回失败：%s", record.slug, exc)
        # YAML only seeds the first adoption. Tombstones stay out of discovery.
        self.router.backends.clear()
        for record in self.instances.values():
            if not record.removed:
                self.publish(record)
        for record in self.instances.values():
            if record.provisioning:
                continue
            try:
                if record.operation == "removing":
                    await self._remove(record)
                elif not record.removed and record.desired == "stopped":
                    await self._stop(record)
                elif not record.removed:
                    await self._start(
                        record,
                        probe_once=not record.initializing and not record.operation,
                    )
            except (LifecycleError, DockerError, BackendError) as exc:
                if record.operation != "removing":
                    record.operation = ""
                record.error = str(exc)
                backend = self.router.backends.get(record.slug)
                if backend:
                    backend.unavailable_reason = f"实例恢复失败：{exc}"
                self.save()
                logger.warning("实例 %s 恢复失败：%s", record.slug, exc)

    async def close(self):
        if self.jobs:
            await asyncio.gather(*self.jobs, return_exceptions=True)
        await self.docker.close()
        if self.registry_lock:
            self.registry_lock.close()

    async def inspect(self, record):
        info = await self.docker.inspect(record.container)
        if info:
            self.validate_container(info, record.port, record.data_path)
            if info["Image"] != record.image:
                raise LifecycleError("容器镜像已改变，拒绝操作")
        return info

    async def status(self, record):
        state, available, reason = "error", False, record.error
        backend = self.router.backends.get(record.slug)
        try:
            if record.provisioning and record.error:
                raise LifecycleError(record.error)
            info = await self.inspect(record)
            if record.operation:
                state = {
                    "starting": "starting",
                    "stopping": "stopping",
                    "removing": "removing",
                }[record.operation]
                reason = "实例管理操作进行中，请稍后重试"
            elif not info:
                reason = "实例容器不存在，可调用 start_instance 重建并恢复保留数据"
            elif not info["State"]["Running"]:
                state = "stopped"
                reason = "实例已停止，请调用 start_instance 恢复"
            elif record.desired == "stopped":
                reason = "实例尚未完成停止，请重试 stop_instance"
            elif not backend:
                reason = "实例路由已移除"
            elif backend.unavailable_reason:
                reason = backend.unavailable_reason
            else:
                matches, _ = await backend.check_workspace()
                if not matches:
                    raise BackendError("工作空间 slug 与实例标识不一致")
                state, available, reason = "running", True, ""
        except (DockerError, LifecycleError, BackendError) as exc:
            reason = str(exc)
        return {
            "slug": record.slug,
            "description": record.description,
            "status": state,
            "available": available,
            "url": record.config.url,
            "data_path": record.data_path,
            "reason": reason,
            "notes": record.notes,
            "web_url": f"http://127.0.0.1:{record.port}/wikis/{record.slug}",
        }

    async def listing(self):
        records = [record for record in self.instances.values() if not record.removed]
        return await asyncio.gather(*(self.status(record) for record in records))

    async def allocate_port(self):
        used = {
            self.router.config.port,
            *(r.port for r in self.instances.values() if not r.removed),
        }
        for container in await self.docker.containers():
            used.update(
                p["PublicPort"] for p in container.get("Ports", []) if "PublicPort" in p
            )
        for port in range(self.settings.first_port, 65536):
            if port in used:
                continue
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    continue
            return port
        raise LifecycleError("没有可用的本地访问端口")

    def container_name(self, record):
        return f"llmwiki-managed-{self.owner[:12]}-{record.slug}"

    async def ensure_container(self, record):
        info = await self.inspect(record)
        if info:
            return info
        # A stable name/label recovers an interrupted Docker create before its ID
        # was saved. Never attach to an unrelated container with the same name.
        name = self.container_name(record)
        info = await self.docker.inspect(name)
        if info:
            if (
                info["Config"].get("Labels", {}).get("llmwiki.proxy.owner")
                != self.owner
            ):
                raise LifecycleError("容器名称已被其他进程占用，拒绝接管")
            self.validate_container(info, record.port, record.data_path)
            record.container = info["Id"]
            self.save()
            return info
        spec = {
            "Image": record.image,
            "Env": record.env,
            "Labels": {
                "llmwiki.proxy.owner": self.owner,
                "llmwiki.proxy.slug": record.slug,
            },
            "ExposedPorts": {"3000/tcp": {}},
            "HostConfig": {
                "Binds": [f"{record.data_path}:/workspace"],
                "PortBindings": {
                    "3000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(record.port)}]
                },
                "RestartPolicy": {"Name": "unless-stopped"},
            },
        }
        record.container = await self.docker.create(name, spec)
        self.save()
        return await self.inspect(record)

    async def ready(self, record, *, probe_once=False):
        backend = self.router.backends[record.slug]
        reason = "尚未返回 MCP 就绪响应"
        deadline = asyncio.get_running_loop().time() + self.settings.readiness_timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                matches, _ = await backend.check_workspace()
                if record.initializing and not matches:
                    # Only freshly allocated directories can get their initial
                    # workspace renamed. Restored/adopted data is never renamed.
                    result, _ = await backend.control(
                        "tools/call", {"name": "list_knowledge_bases", "arguments": {}}
                    )
                    text = tool_text(result)
                    slugs = re.findall(
                        r"^- \*\*.+\*\* \(`([^`]+)`\)[ \t]*$", text, re.MULTILINE
                    )
                    if slugs != ["workspace"]:
                        raise LifecycleError(
                            "新实例初始工作空间不是 workspace，拒绝改名"
                        )
                    result, _ = await backend.control(
                        "tools/call",
                        {
                            "name": "update_knowledge_base",
                            "arguments": {
                                "knowledge_base": "workspace",
                                "name": record.slug,
                                "description": record.description,
                            },
                        },
                    )
                    tool_text(result)
                    matches, _ = await backend.check_workspace()
                if not matches:
                    raise LifecycleError(
                        "工作空间 slug 与实例标识不一致，数据已保留，请检查实例"
                    )
                if record.initializing:
                    result, _ = await backend.control(
                        "tools/call",
                        {
                            "name": "read",
                            "arguments": {
                                "knowledge_base": record.slug,
                                "path": "/wiki/overview.md",
                            },
                        },
                    )
                    overview = tool_text(result)
                    if overview.lstrip().startswith("Error:"):
                        result, _ = await backend.control(
                            "tools/call",
                            {
                                "name": "create",
                                "arguments": {
                                    "knowledge_base": record.slug,
                                    "path": "/wiki/overview.md",
                                    "title": "Overview",
                                    "content": f"# {record.description}\n\n暂无内容。",
                                    "tags": ["overview", "wiki"],
                                    "overwrite": False,
                                },
                            },
                        )
                        if tool_text(result).lstrip().startswith("Error:"):
                            raise LifecycleError("初始化基础 wiki 页面失败，数据已保留")
                record.initializing = False
                return
            except BackendError as exc:
                reason = str(exc)
                if probe_once:
                    raise LifecycleError(
                        f"实例暂不可用：{reason}，可用 start_instance 重试"
                    ) from exc
            await asyncio.sleep(0.5)
        raise LifecycleError(
            f"启动等待就绪超时：{reason}。数据已保留，可重试 start_instance"
        )

    async def _start(self, record, *, probe_once=False):
        record.desired, record.operation, record.error = "running", "starting", ""
        self.save()
        backend = self.publish(record)
        # Management probes use control(), while business exchange() is gated.
        info = await self.ensure_container(record)
        already = info["State"]["Running"]
        if not already:
            backend.session = backend.verified_session = None
            for attempt in range(5):
                try:
                    await self.docker.start(record.container)
                    break
                except DockerError as exc:
                    # The Engine is the final arbiter if another process claimed
                    # the port between the local probe and Docker start.
                    conflict = any(
                        text in str(exc).lower()
                        for text in (
                            "port is already allocated",
                            "address already in use",
                            "ports are not available",
                        )
                    )
                    if not record.initializing or not conflict or attempt == 4:
                        raise
                    await self.docker.remove(record.container)
                    record.port = await self.allocate_port()
                    self.save()
                    backend = self.publish(record)
                    await self.ensure_container(record)
        await self.ready(record, probe_once=already and probe_once)
        record.operation, record.error = "", ""
        self.save()
        backend.unavailable_reason = None
        return (
            "实例已在运行，已确认可路由"
            if already
            else "实例已启动并可路由，数据已恢复"
        )

    async def _stop(self, record):
        record.desired, record.operation, record.error = "stopped", "stopping", ""
        self.save()
        backend = self.publish(record)
        info = await self.inspect(record)
        already = not info or not info["State"]["Running"]
        if not already:
            await self.docker.stop(record.container)
        backend.session = backend.verified_session = None
        record.operation = ""
        self.save()
        self.publish(record)
        return "实例已处于停止状态，数据保留" if already else "实例已停止，数据保留"

    async def _remove(self, record):
        record.operation, record.error = "removing", ""
        self.save()
        self.publish(record)
        info = await self.inspect(record)
        if info:
            if info["State"]["Running"]:
                await self.docker.stop(record.container)
            await self.docker.remove(record.container)
        record.removed, record.operation, record.desired = True, "", "stopped"
        self.save()
        backend = self.router.backends.pop(record.slug, None)
        if backend:
            backend.session = backend.verified_session = None
        return f"实例已移除，数据保留在 {record.data_path}；用 add_instance 同名恢复"

    async def mutate(self, name, arguments):
        slug = arguments.get("slug")
        if (
            not isinstance(slug, str)
            or not re.fullmatch(r"[a-z0-9-]+", slug)
            or len(slug) > 63
        ):
            raise LifecycleError(
                "slug 必须为 1–63 个 ASCII 小写字母、数字或连字符，不能包含中文"
            )
        expected = {"slug", "description"} if name == "add_instance" else {"slug"}
        if set(arguments) != expected:
            raise LifecycleError(f"参数必须是：{', '.join(sorted(expected))}")
        async with self.lock:
            record = self.instances.get(slug)
            if name == "add_instance":
                description = arguments["description"]
                if not isinstance(description, str) or not description.strip():
                    raise LifecycleError(
                        "description 必须是非空的可读描述，中文名称请放在这里"
                    )
                if record and not record.removed:
                    raise LifecycleError(
                        f"标识 `{slug}` 已存在，请使用 start_instance 启动，不能重复新增"
                    )
                if record:
                    record.description, record.removed = description.strip(), False
                    # Keep original mount and immutable image when restoring.
                    record.port = await self.allocate_port()
                    record.container = self.container_name(record)
                else:
                    local = self.settings.local_data_root / slug
                    if (
                        local.resolve().parent
                        != self.settings.local_data_root.resolve()
                        or local.is_symlink()
                    ):
                        raise LifecycleError("数据路径不安全，拒绝创建")
                    local.parent.mkdir(parents=True, exist_ok=True)
                    if local.exists():
                        raise LifecycleError(
                            "数据目录已存在且没有恢复记录，拒绝覆盖；请检查状态目录"
                        )
                    port = await self.allocate_port()
                    local.mkdir()
                    record = Instance(
                        slug,
                        description.strip(),
                        port,
                        str(self.settings.data_root / slug),
                        self.template["image"],
                        self.template["env"],
                        "",
                        initializing=True,
                    )
                    record.container = self.container_name(record)
                    self.instances[slug] = record
                self.save()
                self.publish(record)
            elif not record or record.removed:
                if name == "remove_instance":
                    return f"实例 `{slug}` 不存在或已移除，无需再次移除；已有保留数据不受影响"
                raise LifecycleError(
                    f"实例 `{slug}` 不存在或已移除，请先调用 add_instance"
                )
            elif record.provisioning:
                if name == "remove_instance":
                    await self.rollback_provision(record)
                    return f"`{slug}` 未完成的目标已撤回，源数据和生成文件保留"
                raise LifecycleError("目标事务未完成，请先移除撤回该目标，再重试创建")
            try:
                action = {
                    "add_instance": self._start,
                    "start_instance": self._start,
                    "stop_instance": self._stop,
                    "remove_instance": self._remove,
                }[name]
                message = await action(record)
                return f"`{slug}`：{message}。地址：{record.config.url}"
            except (DockerError, BackendError, LifecycleError) as exc:
                if record.operation != "removing":
                    record.operation = ""
                record.error = str(exc)
                self.save()
                backend = self.router.backends.get(slug)
                if backend:
                    backend.unavailable_reason = f"实例管理失败：{exc}"
                raise LifecycleError(f"`{slug}` 操作失败：{exc}；数据已保留") from exc

    async def call(self, name, arguments):
        if name == "list_instances":
            if arguments:
                raise LifecycleError("list_instances 不需要参数")
            return json.dumps(await self.listing(), ensure_ascii=False, indent=2)

        # A frontend disconnect must not cancel a half-completed Docker mutation.
        async def execute():
            try:
                result = await self.mutate(name, arguments)
            except Exception as exc:
                self.history(name, arguments.get("slug", ""), str(exc), False)
                raise
            self.history(name, arguments.get("slug", ""), result)
            return result

        job = asyncio.create_task(execute())
        self.jobs.add(job)

        def completed(task):
            self.jobs.discard(task)
            if not task.cancelled():
                task.exception()  # Retrieve errors even if the caller disconnected.

        job.add_done_callback(completed)
        return await asyncio.shield(job)
