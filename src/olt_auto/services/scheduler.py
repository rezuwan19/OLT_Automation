"""APScheduler wrapper for daily 07:00 AM OLT+MikroTik synchronization and manual triggers."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from olt_auto.config import settings
from olt_auto.services.sync_service import FullSyncReport, OltSyncResult, SyncService

logger = logging.getLogger(__name__)


def _resolve_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Timezone %r not found; falling back to UTC", tz_name)
        return ZoneInfo("UTC")


class SyncScheduler:
    """Manages the daily 07:00 AM cron job and manual sync invocations."""

    JOB_ID = "daily_olt_full_sync"

    def __init__(
        self,
        sync_service: SyncService,
        *,
        cron_hour: int | None = None,
        cron_minute: int | None = None,
        timezone: str | None = None,
        on_sync_complete: Callable[[FullSyncReport], Awaitable[None]] | None = None,
    ) -> None:
        self.sync_service = sync_service
        self.cron_hour = settings.sync_cron_hour if cron_hour is None else cron_hour
        self.cron_minute = settings.sync_cron_minute if cron_minute is None else cron_minute
        self.timezone = timezone or settings.timezone
        self.on_sync_complete = on_sync_complete
        self._tz = _resolve_timezone(self.timezone)
        self.scheduler = AsyncIOScheduler(timezone=self._tz)

    async def _run_scheduled_sync(self) -> FullSyncReport:
        report = await self.sync_service.sync_all_full(trigger_source="cron_0700")
        if self.on_sync_complete is not None:
            try:
                await self.on_sync_complete(report)
            except Exception:
                logger.exception("on_sync_complete callback failed")
        return report

    def start(self) -> None:
        """Start the scheduler and register the daily 07:00 AM cron job."""
        if self.scheduler.get_job(self.JOB_ID) is None:
            self.scheduler.add_job(
                self._run_scheduled_sync,
                trigger=CronTrigger(
                    hour=self.cron_hour,
                    minute=self.cron_minute,
                    timezone=self._tz,
                ),
                id=self.JOB_ID,
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self.scheduler.running:
            self.scheduler.start()

    def shutdown(self) -> None:
        """Stop the scheduler if running."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def trigger_now(self, olt_id: int | None = None) -> list[OltSyncResult]:
        """Manually trigger an immediate sync for one OLT or all active OLTs."""
        if olt_id is not None:
            return [await self.sync_service.sync_olt(olt_id, trigger_source="manual")]
        return await self.sync_service.sync_all_active_olts(trigger_source="manual")

    async def trigger_full_now(self) -> FullSyncReport:
        """Manually trigger an immediate A-to-Z MikroTik + OLT full sync."""
        return await self.sync_service.sync_all_full(trigger_source="manual")
