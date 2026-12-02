"""CLI entrypoint for running Market Radar with uvicorn."""

import uvicorn

from .app import create_app
from .config import Config


def main():
    config = Config.from_env()
    app = create_app(config)
    uvicorn.run(app, host=config.host, port=config.port, access_log=False)


if __name__ == "__main__":
    main()
