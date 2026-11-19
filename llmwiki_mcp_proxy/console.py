"""Local Web console, using the SAME lifecycle object and serialization lock as MCP."""

import asyncio
import json
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import content
from .backend import BackendError
from .docker import DockerError
from .lifecycle import Instance, LifecycleError, atomic_json

STATIC = Path(__file__).with_name("static")


def validate_slug(slug):
    import re

    if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9-]{1,63}", slug):
        raise LifecycleError(
            "slug 必须为 1–63 个 ASCII 小写字母、数字或连字符，中文名称请填写在描述中"
        )
    return slug


class Console:
    def __init__(self, lifecycle):
        self.life = lifecycle
        self.stats_cache = {}
        self.stats_lock = asyncio.Lock()

    def existing(self, slug):
        record = self.life.instances.get(slug)
        if not record or record.removed:
            raise LifecycleError(f"工作空间 `{slug}` 不存在或已移除")
        return record

    def transfer(self):
        relative = Path(".console-jobs") / uuid4().hex
        local = self.life.settings.local_data_root / relative
        local.mkdir(parents=True)
        return local, self.life.settings.data_root / relative

    async def capture(self, record, mode):
        local, host = self.transfer()
        try:
            source = self.life.local_path(record)
            if source.is_dir():
                if mode == "snapshot":
                    await asyncio.to_thread(
                        content.snapshot, source, local / "backup.zip", record.slug
                    )
                stats = await asyncio.to_thread(content.statistics, source)
            else:
                try:
                    await self.life.docker.content(record, host, mode)
                except DockerError:
                    if (local / "result.json").exists():
                        detail = json.loads((local / "result.json").read_text()).get(
                            "error"
                        )
                        if detail:
                            raise LifecycleError(detail)
                    raise
                stats = json.loads((local / "result.json").read_text())
                if "error" in stats:
                    raise LifecycleError(stats["error"])
            backup = (
                await asyncio.to_thread((local / "backup.zip").read_bytes)
                if mode == "snapshot"
                else None
            )
            return stats, backup
        finally:
            shutil.rmtree(local)

    async def statistics(self, record):
        cached = self.stats_cache.get(record.slug)
        if cached and time.monotonic() - cached[0] < 15:
            return cached[1]
        try:
            async with self.stats_lock:
                stats, _ = await self.capture(record, "stats")
        except (OSError, ValueError, DockerError, LifecycleError) as exc:
            stats = {
                "documents": None,
                "bytes": None,
                "updated_at": None,
                "stats_error": str(exc),
            }
        self.stats_cache[record.slug] = (time.monotonic(), stats)
        return stats

    async def overview(self):
        states = await self.life.listing()

        async def enrich(state):
            record = self.life.instances.get(state["slug"])
            return {**state, **(await self.statistics(record) if record else {})}

        rows = await asyncio.gather(*(enrich(s) for s in states))
        return {
            "instances": rows,
            "history": self.life.history(),
            "default_slug": self.life.router.config.default_slug,
            "summary": {
                "total": len(rows),
                **{
                    s: sum(r["status"] == s for r in rows)
                    for s in ("running", "stopped", "error")
                },
                "documents": sum(r.get("documents") or 0 for r in rows),
                "bytes": sum(r.get("bytes") or 0 for r in rows),
            },
        }

    async def provision(self, slug, description, source=None, backup=None):
        validate_slug(slug)
        if not isinstance(description, str) or not description.strip():
            raise LifecycleError("请填写非空描述，中文项目名可以写在这里")
        async with self.life.lock:
            previous = self.life.instances.get(slug)
            if previous and not previous.removed:
                raise LifecycleError(f"slug `{slug}` 已存在，拒绝覆盖")
            if source and previous:
                raise LifecycleError("目标 slug 有保留数据；请选择全新 slug，避免覆盖")
            if source:
                origin = self.existing(source)
                _, backup = await self.capture(origin, "snapshot")
            retained = previous is not None and backup is None
            # Import under a removed slug uses a fresh directory; old retained
            # files are NEVER overwritten. Plain same-name create restores them.
            relative = (
                Path(".restored") / uuid4().hex
                if previous and backup is not None
                else Path(slug)
            )
            local = (
                self.life.local_path(previous)
                if retained
                else self.life.settings.local_data_root / relative
            )
            if not retained and (local.exists() or local.is_symlink()):
                raise LifecycleError(
                    "目标目录已有数据，拒绝覆盖；请同名恢复或换一个 slug"
                )
            record = Instance(
                slug,
                description.strip(),
                await self.life.allocate_port(),
                previous.data_path
                if retained
                else str(self.life.settings.data_root / relative),
                previous.image if retained else self.life.template["image"],
                previous.env if retained else self.life.template["env"],
                "",
                initializing=previous.initializing if retained else True,
                notes=previous.notes if retained else "",
                operation="starting",
                provisioning={
                    "previous": asdict(previous) if previous else None,
                    "local_path": str(local),
                    "retain_existing": retained,
                },
            )
            record.container = self.life.container_name(record)
            self.life.instances[slug] = record
            self.life.save()  # Journal BEFORE the first destination file write.
            try:
                if not retained:
                    local.mkdir(parents=True)
                if backup is not None:
                    transfer, _ = self.transfer()
                    try:
                        archive = transfer / "backup.zip"
                        archive.write_bytes(backup)
                        await asyncio.to_thread(content.restore, archive, local)
                    finally:
                        shutil.rmtree(transfer)
                    await self.life.docker.prepare_content(record)
                self.life.publish(record)
                await self.life._start(record)
                record.provisioning = None
                self.life.save()
            except Exception as exc:
                try:
                    await self.life.rollback_provision(record)
                except Exception as rollback_error:
                    record.error = f"创建失败且清理待重试：{rollback_error}"
                    self.life.save()
                    raise LifecycleError(record.error) from exc
                raise LifecycleError(
                    f"创建/复制失败：{exc}；源数据未改动，目标已撤回"
                ) from exc
            return (
                f"工作空间 `{slug}` 已就绪：http://127.0.0.1:{record.port}/wikis/{slug}"
            )

    async def perform(self, action, data):
        slug = data.get("slug", "")
        if action != "clear-history":
            validate_slug(slug)
        if action in {"start", "stop", "remove"}:
            if action == "remove" and data.get("confirm") != slug:
                raise LifecycleError(
                    "删除需二次确认：请确认目标 slug。工作空间及路由将移除，数据保留"
                )
            return await self.life.call(
                {
                    "start": "start_instance",
                    "stop": "stop_instance",
                    "remove": "remove_instance",
                }[action],
                {"slug": slug},
            )
        if action == "create":
            return await self.provision(slug, data.get("description"))
        if action == "clone":
            if not data.get("source"):
                raise LifecycleError("复制必须指定源工作空间")
            validate_slug(data["source"])
            return await self.provision(
                slug, data.get("description"), source=data.get("source")
            )
        if action == "restart":
            async with self.life.lock:
                record = self.existing(validate_slug(slug))
                try:
                    await self.life._stop(record)
                    return await self.life._start(record)
                except (LifecycleError, DockerError, BackendError) as exc:
                    record.operation, record.error = "", str(exc)
                    self.life.save()
                    backend = self.life.publish(record)
                    backend.unavailable_reason = (
                        f"重启失败：{exc}；可重试启动，数据保留"
                    )
                    raise LifecycleError(backend.unavailable_reason) from exc
        if action == "update":
            async with self.life.lock:
                record = self.existing(validate_slug(slug))
                description, notes = data.get("description"), data.get("notes", "")
                if (
                    not isinstance(description, str)
                    or not description.strip()
                    or not isinstance(notes, str)
                ):
                    raise LifecycleError("描述不能为空，备注必须是文本")
                record.description, record.notes = description.strip(), notes
                self.life.save()
                self.life.publish(record)
            return "描述与备注已保存；slug 保持不变"
        if action == "clear-history":
            if data.get("confirm") is not True:
                raise LifecycleError("清空操作历史需要二次确认")
            atomic_json(self.life.settings.state_dir / "history.json", [])
            return "操作历史已清空"
        raise LifecycleError("未知操作")

    async def tracked(self, action, data):
        try:
            result = await self.perform(action, data)
        except Exception as exc:
            if action not in {"start", "stop", "remove"}:
                self.life.history(action, data.get("slug", ""), str(exc), False)
            raise
        if action not in {"start", "stop", "remove", "clear-history"}:
            self.life.history(action, data.get("slug", ""), result)
        return result

    async def shield(self, coroutine):
        job = asyncio.create_task(coroutine)
        self.life.jobs.add(job)

        def completed(task):
            self.life.jobs.discard(task)
            if not task.cancelled():
                task.exception()

        job.add_done_callback(completed)
        return await asyncio.shield(job)

    async def api(self, request):
        try:
            if request.method == "GET":
                return JSONResponse(await self.overview())
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > 65536:
                    raise LifecycleError("操作参数过大，限制 64 KiB")
                chunks.append(chunk)
            data = json.loads(b"".join(chunks))
            if not isinstance(data, dict):
                raise LifecycleError("请求内容必须为对象")
            if request.path_params["action"] == "batch":
                slugs = data.get("slugs")
                action = data.get("action")
                if (
                    action not in {"start", "stop"}
                    or not isinstance(slugs, list)
                    or len(slugs) > 100
                    or not all(isinstance(s, str) for s in slugs)
                ):
                    raise LifecycleError("批量操作仅支持启动、停止，最多 100 个空间")

                async def batch():
                    results = []
                    for slug in dict.fromkeys(slugs):
                        try:
                            result = await self.tracked(action, {"slug": slug})
                            results.append(
                                {"slug": slug, "success": True, "result": result}
                            )
                        except (
                            LifecycleError,
                            DockerError,
                            BackendError,
                            OSError,
                        ) as exc:
                            results.append(
                                {"slug": slug, "success": False, "result": str(exc)}
                            )
                    return results

                return JSONResponse({"results": await self.shield(batch())})
            result = await self.shield(
                self.tracked(request.path_params["action"], data)
            )
            self.stats_cache.clear()
            return JSONResponse({"message": result})
        except (LifecycleError, DockerError, BackendError, OSError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def open_workspace(self, request):
        try:
            record = self.existing(request.path_params["slug"])
            state = await self.life.status(record)
            if not state["available"]:
                return JSONResponse(
                    {
                        "error": "工作空间不可用，需启动后恢复",
                        "reason": state["reason"],
                    },
                    status_code=409,
                )
            return RedirectResponse(state["web_url"], status_code=303)
        except LifecycleError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def export(self, request):
        try:
            async with self.life.lock:
                record = self.existing(request.path_params["slug"])
                _, body = await self.shield(self.capture(record, "snapshot"))
                self.life.history("export", record.slug, "内容备份已导出")
            return Response(
                body,
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{record.slug}-backup.zip"'
                },
            )
        except (LifecycleError, DockerError, BackendError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def import_backup(self, request):
        slug = request.query_params.get("slug", "")
        try:
            validate_slug(slug)
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > content.MAX_BYTES + 8 * 1024 * 1024:
                    raise LifecycleError("备份上传过大，限制 264 MiB")
                chunks.append(chunk)

            async def run():
                try:
                    result = await self.provision(
                        slug,
                        request.query_params.get("description"),
                        backup=b"".join(chunks),
                    )
                except Exception as exc:
                    self.life.history("import", slug, str(exc), False)
                    raise
                self.life.history("import", slug, result)
                return result

            result = await self.shield(run())
            self.stats_cache.clear()
            return JSONResponse({"message": result})
        except (LifecycleError, DockerError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    def routes(self):
        async def page(request):
            return FileResponse(STATIC / "index.html")

        async def asset(request):
            name = request.path_params["name"]
            if name not in {"console.css", "console.js"}:
                return Response(status_code=404)
            return FileResponse(STATIC / name)

        return [
            Route("/", page),
            Route("/console", page),
            Route("/console/assets/{name}", asset),
            Route("/console/api/instances", self.api),
            Route("/console/api/actions/{action}", self.api, methods=["POST"]),
            Route("/console/api/import", self.import_backup, methods=["POST"]),
            Route("/console/api/instances/{slug}/export", self.export),
            Route("/console/open/{slug}", self.open_workspace),
        ]


class ConsoleBoundary:
    """Defense in depth for browser-origin requests; no authentication system."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (
            scope["path"] == "/" or scope["path"].startswith("/console")
        ):
            from ipaddress import ip_address
            from starlette.datastructures import Headers
            from urllib.parse import urlsplit

            headers = Headers(scope=scope)
            host = headers.get("host", "")
            try:
                parsed = urlsplit("http://" + host)
                peer = scope.get("client")
                valid = bool(
                    peer
                    and ip_address(peer[0]).is_loopback
                    and parsed.hostname in {"localhost", "127.0.0.1"}
                    and parsed.netloc == host
                    and parsed.path == ""
                    and parsed.username is None
                    and (parsed.port is None or 1 <= parsed.port <= 65535)
                )
            except ValueError:
                valid = False
            origin = headers.get("origin")
            if (
                not valid
                or (origin and origin != "http://" + host)
                or headers.get("sec-fetch-site") == "cross-site"
            ):
                await JSONResponse(
                    {"error": "控制台只接受本机同源访问"}, status_code=403
                )(scope, receive, send)
                return
            if scope["method"] == "POST" and scope["path"].startswith(
                "/console/api/actions/"
            ):
                if headers.get("content-type", "").split(";")[0] != "application/json":
                    await JSONResponse({"error": "操作必须使用 JSON"}, status_code=415)(
                        scope, receive, send
                    )
                    return

            async def secured(message):
                if message["type"] == "http.response.start":
                    message.setdefault("headers", []).extend(
                        [
                            (b"cache-control", b"no-store"),
                            (b"x-content-type-options", b"nosniff"),
                            (b"referrer-policy", b"no-referrer"),
                            (
                                b"content-security-policy",
                                b"default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                            ),
                        ]
                    )
                await send(message)

            await self.app(scope, receive, secured)
            return
        await self.app(scope, receive, send)
