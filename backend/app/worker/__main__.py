import asyncio
import logging

from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.worker.config import WorkerConfig
from app.worker.runtime import BackgroundWorker


async def _main() -> None:
    logging.basicConfig(
        level=getattr(logging, (settings.LOG_LEVEL or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    worker = BackgroundWorker(
        session_factory=AsyncSessionLocal,
        config=WorkerConfig.from_settings(),
    )
    worker.install_signal_handlers()
    try:
        await worker.run_forever()
    finally:
        worker.restore_signal_handlers()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
