"""Portable, bounded content backups. Never opens SQLite or private index files.

This module also runs unchanged inside a network-isolated, read-only Docker
helper, allowing snapshots of stopped containers without mounting old data in
our long-lived proxy. All writes go to a newly allocated transfer directory.
"""

import hashlib
import json
import os
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath

MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = 10000
SKIP_DIRS = {"node_modules", "__pycache__", "venv"}


def public_path(name):
    parts = PurePosixPath(name).parts
    return bool(parts) and not (
        name.startswith("/")
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(p in {".", ".."} or p.startswith(".") or p in SKIP_DIRS for p in parts)
        or any(
            name.lower().endswith(s)
            for s in (".db", ".sqlite", ".sqlite3", "-wal", "-shm", "-journal")
        )
    )


def inventory(root):
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("工作空间数据目录不存在或不安全")
    entries = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            if public_path(name) and (Path(directory) / name).is_symlink():
                raise ValueError(f"内容包含符号链接目录，拒绝复制：{name}")
        dirs[:] = sorted(
            d for d in dirs if public_path(d) and not (Path(directory) / d).is_symlink()
        )
        for name in sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not public_path(relative):
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"内容包含符号链接或特殊文件，拒绝复制：{relative}")
            entries[relative] = (info.st_size, info.st_mtime_ns, info.st_ino)
    return entries


def statistics(root):
    files = inventory(root)
    return {
        "documents": len(files),
        "bytes": sum(s[0] for s in files.values()),
        "updated_at": max((s[1] / 1e9 for s in files.values()), default=None),
        "scope": "文档与附件文件；不含隐藏索引、缓存和 SQLite",
    }


def snapshot(root, destination, slug=""):
    root = Path(root)
    before = inventory(root)
    directories = sorted(
        {
            str(Path(name).parent.as_posix())
            for name in before
            if Path(name).parent.as_posix() != "."
        }
    )
    for directory, dirs, _ in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if public_path(d)]
        directories.extend(
            (Path(directory) / d).relative_to(root).as_posix() for d in dirs
        )
    directories = sorted(set(directories))
    if (
        len(before) + len(directories) > MAX_FILES
        or sum(s[0] for s in before.values()) > MAX_BYTES
    ):
        raise ValueError("备份超过限制：最多 10000 个文件、256 MiB 内容")
    hashes = {}
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in before:
            path = root / name
            # O_NOFOLLOW prevents a replaced leaf symlink from being followed.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                body = stream.read(MAX_BYTES + 1)
            if len(body) != before[name][0]:
                raise ValueError("源文件在复制过程中发生变化，请重试")
            hashes[name] = hashlib.sha256(body).hexdigest()
            archive.writestr("content/" + name, body)
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format": "llmwiki-content-v1",
                    "slug": slug,
                    "files": hashes,
                    "directories": directories,
                },
                ensure_ascii=False,
            ),
        )
    if before != inventory(root):
        raise ValueError("源目录在复制过程中发生变化，请重试")
    # A second read detects same-size content edits during the first pass.
    for name, expected in hashes.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError("源内容在复制过程中发生变化，请重试")
    if before != inventory(root):
        raise ValueError("源内容在复制过程中发生变化，请重试")


def validate_archive(path):
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if (
                len(infos) > MAX_FILES + 1
                or sum(i.file_size for i in infos) > MAX_BYTES + 4 * 1024 * 1024
            ):
                raise ValueError("备份超过大小或文件数量限制")
            names = [i.filename for i in infos]
            if len(names) != len(set(names)) or "manifest.json" not in names:
                raise ValueError("备份缺少清单或包含重复路径")
            manifest_info = archive.getinfo("manifest.json")
            if manifest_info.file_size > 4 * 1024 * 1024:
                raise ValueError("备份清单过大")
            manifest = json.loads(archive.read("manifest.json"))
            if not isinstance(manifest, dict):
                raise ValueError("备份清单必须是对象")
            files = manifest.get("files")
            if manifest.get("format") != "llmwiki-content-v1" or not isinstance(
                files, dict
            ):
                raise ValueError("不支持的备份格式，请使用控制台导出的 ZIP")
            directories = manifest.get("directories", [])
            if (
                not isinstance(directories, list)
                or len(files) + len(directories) > MAX_FILES
            ):
                raise ValueError("目录清单无效或条目过多")
            for name in directories:
                if (
                    not isinstance(name, str)
                    or not public_path(name)
                    or PurePosixPath(name).as_posix() != name
                    or name in files
                ):
                    raise ValueError("目录清单包含不安全路径")
            if set(names) != {"manifest.json", *("content/" + n for n in files)}:
                raise ValueError("备份文件与清单不一致")
            for name, digest in files.items():
                if not public_path(name) or PurePosixPath(name).as_posix() != name:
                    raise ValueError("备份含不安全路径或私有索引，拒绝导入")
                info = archive.getinfo("content/" + name)
                mode = info.external_attr >> 16
                if (
                    info.is_dir()
                    or stat.S_ISLNK(mode)
                    or (stat.S_IFMT(mode) not in {0, stat.S_IFREG})
                ):
                    raise ValueError("备份不能含链接或特殊文件")
                if hashlib.sha256(archive.read(info)).hexdigest() != digest:
                    raise ValueError("备份校验失败，文件可能已损坏")
            return manifest
    except (
        zipfile.BadZipFile,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        RuntimeError,
    ) as exc:
        raise ValueError("备份损坏或格式无效") from exc


def restore(archive_path, destination):
    manifest = validate_archive(archive_path)
    destination = Path(destination)
    if destination.is_symlink() or any(destination.iterdir()):
        raise ValueError("目标目录非空，拒绝覆盖")
    with zipfile.ZipFile(archive_path) as archive:
        for name in manifest.get("directories", []):
            (destination / name).mkdir(parents=True, exist_ok=True)
        for name in manifest["files"]:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(archive.read("content/" + name))
    return manifest


if __name__ == "__main__":
    try:
        mode, source, output, slug = sys.argv[1:]
        if mode == "snapshot":
            snapshot(source, Path(output) / "backup.zip", slug)
        result = statistics(source)
        (Path(output) / "result.json").write_text(json.dumps(result))
    except Exception as exc:
        (Path(sys.argv[3]) / "result.json").write_text(json.dumps({"error": str(exc)}))
        raise
