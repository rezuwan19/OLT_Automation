"""Standalone entrypoint for running the OLT Auto Telegram bot and 07:00 AM sync scheduler."""

from __future__ import annotations

import asyncio
import logging

from olt_auto.config import settings
from olt_auto.db.session import init_db_async
from olt_auto.services.lookup_service import LookupService
from olt_auto.services.scheduler import SyncScheduler
from olt_auto.services.sync_service import FullSyncReport, SyncService

logger = logging.getLogger(__name__)


async def run_bot() -> None:
    """Initialize DB, start daily 07:00 AM sync scheduler, and run Telegram polling."""
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set to run the Telegram bot.")

    from olt_auto.telegram.bot import build_telegram_app, send_sync_report_to_admin

    await init_db_async()
    sync_service = SyncService()
    lookup_service = LookupService()
    application = build_telegram_app(
        token=settings.telegram_bot_token,
        admin_chat_id=settings.telegram_admin_chat_id,
        sync_service=sync_service,
        lookup_service=lookup_service,
    )

    async def _notify_admin(report: FullSyncReport) -> None:
        if settings.telegram_admin_chat_id is not None:
            await send_sync_report_to_admin(
                application.bot,
                settings.telegram_admin_chat_id,
                report,
            )

    scheduler = SyncScheduler(sync_service, on_sync_complete=_notify_admin)
    scheduler.start()

    try:
        async with application:
            if application.post_init is not None:
                await application.post_init(application)
            await application.start()
            if application.updater is not None:
                await application.updater.start_polling()
            logger.info("OLT Auto Telegram bot started.")
            stop_event = asyncio.Event()
            await stop_event.wait()
    finally:
        if application.updater is not None and application.updater.running:
            await application.updater.stop()
        scheduler.shutdown()


def main() -> None:
    """CLI entrypoint for `python -m olt_auto.bot_runner`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("OLT Auto Telegram bot stopped.")


if __name__ == "__main__":
    main()
