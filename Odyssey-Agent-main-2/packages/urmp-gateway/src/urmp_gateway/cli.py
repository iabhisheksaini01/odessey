import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import uvicorn
from urmp_contracts.errors import UrmpError
from urmp_contracts.settings import Settings, load_settings

from urmp_gateway.app import gateway_from_settings, runner_from_settings
from urmp_gateway.mcp_server import mcp_app


async def serve(settings: Settings, environ: Mapping[str, str]) -> None:
    async with gateway_from_settings(settings, environ) as gateway:
        host = str(settings.gateway.bind_host)
        app = mcp_app(gateway, path=settings.gateway.path, host=host)
        config = uvicorn.Config(
            app,
            host=host,
            port=settings.gateway.port,
            log_config=None,
            server_header=False,
            proxy_headers=False,
        )
        await uvicorn.Server(config).serve()


# Runs bulk jobs until stopped (ADR-044). Several runners may share one database.
async def run_jobs(settings: Settings, environ: Mapping[str, str]) -> None:
    async with runner_from_settings(settings, environ) as runner:
        await runner.serve(asyncio.Event())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="urmp-gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve", help="serve the MCP endpoint named by gateway.url")
    run.add_argument("--profile", type=Path, required=True)
    jobs = commands.add_parser("jobs", help="run the bulk jobs started through the gateway")
    jobs.add_argument("--profile", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    command = serve if args.command == "serve" else run_jobs
    try:
        asyncio.run(command(load_settings(args.profile, os.environ), os.environ))
    except UrmpError as error:
        print(f"urmp-gateway: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
