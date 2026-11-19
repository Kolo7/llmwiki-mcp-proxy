import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from yaml.constructor import ConstructorError


class ConfigError(ValueError):
    pass


class UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConstructorError(
                    None, None, "配置键必须是字符串", key_node.start_mark
                )
            if key in mapping:
                raise ConstructorError(
                    None, None, f"重复的配置键 {key!r}", key_node.start_mark
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True)
class BackendConfig:
    slug: str
    url: str
    description: str = ""


@dataclass(frozen=True)
class LifecycleConfig:
    state_dir: Path
    data_root: Path
    local_data_root: Path
    socket: str = "/var/run/docker.sock"
    first_port: int = 3003
    readiness_timeout: float = 120

    @classmethod
    def from_env(cls):
        state = os.environ.get("LLMWIKI_LIFECYCLE_STATE_DIR")
        if not state:
            return None
        root = Path(
            os.environ.get("LLMWIKI_LIFECYCLE_DATA_ROOT", "data/instances")
        ).resolve()
        local = Path(
            os.environ.get("LLMWIKI_LIFECYCLE_LOCAL_DATA_ROOT", str(root))
        ).resolve()
        return cls(
            Path(state).resolve(),
            root,
            local,
            os.environ.get("LLMWIKI_DOCKER_SOCKET", "/var/run/docker.sock"),
        )


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    default_slug: str
    backends: dict[str, BackendConfig]
    lifecycle: LifecycleConfig | None = None


def load_config(path: Path) -> Config:
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"无法读取配置 {path}\n{exc}") from exc

    if not isinstance(raw, dict) or not isinstance(raw.get("proxy"), dict):
        raise ConfigError("配置必须包含 proxy 映射")
    proxy = raw["proxy"]
    host = proxy.get("host", "127.0.0.1")
    port = proxy.get("port", 3100)
    if host != "127.0.0.1":
        raise ConfigError("proxy.host 必须是 127.0.0.1")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("proxy.port 必须是 1 到 65535 的整数")

    backends = raw.get("backends")
    if not isinstance(backends, dict) or not backends:
        raise ConfigError("backends 必须包含至少一个实例")
    entries = {}
    for slug, backend in backends.items():
        if not re.fullmatch(r"[a-z0-9-]+", slug):
            raise ConfigError(f"slug {slug!r} 只允许 ASCII 小写字母、数字和连字符")
        if not isinstance(backend, dict):
            raise ConfigError(f"后端 {slug!r} 必须是包含 url 的映射")
        url = backend.get("url")
        if not isinstance(url, str) or not valid_backend_url(url):
            raise ConfigError(
                f"后端 {slug!r} 的 url 必须是 127.0.0.1 或 localhost 的 HTTP(S) MCP 地址"
            )
        description = backend.get("description", "")
        if not isinstance(description, str):
            raise ConfigError(f"后端 {slug!r} 的 description 必须是字符串")
        entries[slug] = BackendConfig(slug, url, description.strip())

    default_slug = proxy.get("default_slug")
    if not isinstance(default_slug, str) or default_slug not in entries:
        raise ConfigError("proxy.default_slug 必须是 backends 中已配置的 slug")
    return Config(host, port, default_slug, entries, LifecycleConfig.from_env())


def valid_backend_url(url: str) -> bool:
    if re.search(r"[\s\x00-\x1f\x7f\\]", url):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.username is None
            and (parsed.port is None or parsed.port > 0)
            and bool(parsed.path)
            and "?" not in url
            and "#" not in url
        )
    except ValueError:
        return False
