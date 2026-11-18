import argparse
import logging
import os
from pathlib import Path

import uvicorn

from .app import create_app
from .config import ConfigError, load_config


def main() -> None:
    parser = argparse.ArgumentParser(description="Local llmwiki MCP router")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("LLMWIKI_PROXY_CONFIG", "config/backends.yaml")),
        help="YAML backend configuration",
    )
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    # Backend transport failures and session changes are logged by the proxy.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        proxy_headers=False,
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
