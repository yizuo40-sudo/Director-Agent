"""Controlled Uvicorn entrypoint used by the Windows Director supervisor."""
from __future__ import annotations

import asyncio
import argparse
import uvicorn

from .api import app


async def serve(port: int) -> None:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info"))
    app.state.uvicorn_server = server
    await server.serve()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()
    asyncio.run(serve(args.port))


if __name__ == "__main__":
    main()
