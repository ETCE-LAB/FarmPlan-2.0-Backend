"""Analysis gRPC server (stateless; archive state lives in PostgreSQL)."""
from __future__ import annotations

import asyncio
import logging
import signal

import asyncpg
from analysis.v1 import analysis_pb2_grpc
from grpc import aio

from .config import Settings
from .health import create_health
from .service import AnalysisService

logger = logging.getLogger("farmplan_analysis.main")


async def serve(settings: Settings) -> None:
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=5,
                                     server_settings={"application_name": "analysis-service",
                                                      "statement_timeout": "5000"})
    server = aio.server()
    analysis_pb2_grpc.add_AnalysisServiceServicer_to_server(AnalysisService(pool, settings), server)
    diagnostics = create_health(pool)
    diagnostics.register(server)
    server.add_insecure_port(f"[::]:{settings.grpc_port}")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await server.start()
        logger.info("server_started")
        await stop.wait()
    finally:
        await diagnostics.shutdown()
        try:
            await server.stop(grace=5)
        finally:
            await pool.close()


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
