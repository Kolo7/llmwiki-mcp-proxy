from textwrap import dedent

import pytest

from llmwiki_mcp_proxy.config import ConfigError, load_config


BASE = """
proxy:
  default_slug: first
backends:
  first:
    url: http://localhost:3000/mcp
    description: 第一个实例
"""


def test_defaults(tmp_path):
    path = tmp_path / "backends.yaml"
    path.write_text(dedent(BASE), encoding="utf-8")
    config = load_config(path)
    assert (config.host, config.port, config.default_slug) == (
        "127.0.0.1",
        3100,
        "first",
    )
    assert config.backends["first"].description == "第一个实例"


@pytest.mark.parametrize(
    ("yaml", "error"),
    [
        (BASE + "  first: {url: 'http://127.0.0.1:3001/mcp'}\n", "重复"),
        (BASE.replace("localhost", "192.168.1.2"), "url"),
        (BASE.replace("localhost", "127.0.0.1@evil.invalid"), "url"),
        (BASE.replace("localhost:3000", "localhost:other"), "url"),
        (BASE.replace("localhost", "user@localhost"), "url"),
        (BASE.replace("first", "中文"), "ASCII"),
        (
            BASE.replace("  default_slug", "  host: 0.0.0.0\n  default_slug"),
            "proxy.host",
        ),
        (BASE.replace("  default_slug", "  port: true\n  default_slug"), "proxy.port"),
        (BASE.replace("default_slug: first", "default_slug: absent"), "default_slug"),
    ],
)
def test_rejects_invalid_config(tmp_path, yaml, error):
    path = tmp_path / "backends.yaml"
    path.write_text(dedent(yaml), encoding="utf-8")
    with pytest.raises(ConfigError, match=error):
        load_config(path)
