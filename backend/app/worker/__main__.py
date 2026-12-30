import asyncio

from app.core.config import settings
from app.core.logging import configure_logging
from app.db.session import AsyncSessionLocal, engine
from app.worker.config import WorkerConfig
from app.worker.runtime import BackgroundWorker


async def _main() -> None:
    configure_logging(level=settings.LOG_LEVEL, log_format=settings.effective_log_format)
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
