"""Full OLT scrape orchestration with per-OLT semaphore, singleflight, and circuit breaker."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from olt_auto.config import settings
from olt_auto.db.models import OLT, MacBinding, MikrotikRouter, Onu, PppUser
from olt_auto.db.repository import (
    ScrapeUpsertSummary,
    create_sync_log,
    finish_sync_log,
    is_zero_latency_label,
    list_mikrotik_routers,
    upsert_full_scrape,
    upsert_ppp_users,
)
from olt_auto.db.session import async_session_scope
from olt_auto.drivers.base import BaseOLTDriver
from olt_auto.drivers.registry import get_driver, list_supported_brands
from olt_auto.mikrotik.client import MikroTikClient, PPPSessionInfo

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class OltSyncResult:
    """Outcome of a single OLT full synchronization run."""

    olt_id: int
    olt_name: str
    sync_log_id: int | None
    status: str
    ports_synced: int = 0
    onus_synced: int = 0
    macs_synced: int = 0
    readings_recorded: int = 0
    error_message: str | None = None
    coalesced: bool = False


@dataclass(slots=True)
class FullSyncReport:
    """Combined MikroTik PPPoE + all-OLT synchronization report."""

    total_ppp_users: int
    online_ppp_users: int
    olt_results: list[OltSyncResult]
    duration_s: float
    errors: list[str]
    onu_names_updated: int = 0


class SyncService:
    """Coordinates full OLT SNMP scrapes into the local database."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] = async_session_scope,
        driver_factory: Callable[..., BaseOLTDriver] = get_driver,
        mikrotik_factory: Callable[..., MikroTikClient] | None = None,
        max_concurrent_per_olt: int | None = None,
        circuit_cooldown_seconds: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._driver_factory = driver_factory
        self._mikrotik_factory = mikrotik_factory or self._default_mikrotik_factory
        self._max_concurrent_per_olt = (
            max_concurrent_per_olt
            if max_concurrent_per_olt is not None
            else settings.olt_max_concurrent_polls
        )
        self._circuit_cooldown_seconds = (
            circuit_cooldown_seconds
            if circuit_cooldown_seconds is not None
            else settings.olt_circuit_breaker_cooldown_seconds
        )
        self._semaphores: dict[int, asyncio.Semaphore] = {}
        self._in_flight: dict[int, asyncio.Task[OltSyncResult]] = {}
        self._circuit_opened_at: dict[int, float] = {}

    @staticmethod
    def _default_mikrotik_factory(
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        use_ssl: bool,
    ) -> MikroTikClient:
        return MikroTikClient(
            host=host,
            port=port,
            username=username,
            password=password,
            use_ssl=use_ssl,
            timeout=settings.mikrotik_timeout_seconds,
        )

    def _get_semaphore(self, olt_id: int) -> asyncio.Semaphore:
        sem = self._semaphores.get(olt_id)
        if sem is None:
            sem = asyncio.Semaphore(max(1, self._max_concurrent_per_olt))
            self._semaphores[olt_id] = sem
        return sem

    def _is_circuit_open(self, olt: OLT) -> bool:
        opened_at = self._circuit_opened_at.get(olt.id)
        if opened_at is None and olt.circuit_state != "open":
            return False
        if opened_at is None:
            return False
        return (time.monotonic() - opened_at) < self._circuit_cooldown_seconds

    def build_driver(self, olt: OLT) -> BaseOLTDriver:
        """Instantiate the vendor OLT driver for an OLT ORM record."""
        brand_lower = olt.brand.lower()
        if brand_lower in list_supported_brands() or brand_lower.endswith(f"_{olt.technology}".lower()):
            driver_key = brand_lower
        else:
            driver_key = f"{olt.brand}_{olt.technology}".lower()
        kwargs: dict[str, Any] = {
            "host": olt.host,
            "port": olt.snmp_port,
            "community": olt.snmp_community_ro,
            "timeout": settings.olt_snmp_timeout_seconds,
        }
        if driver_key == "hsgq_epon" and getattr(olt, "web_username", None):
            kwargs["web_port"] = olt.web_port
            kwargs["web_use_https"] = bool(getattr(olt, "web_use_https", True))
            kwargs["web_username"] = olt.web_username
            kwargs["web_password"] = olt.web_password_enc
        return self._driver_factory(driver_key, **kwargs)

    async def sync_olt(
        self,
        olt_id: int,
        *,
        trigger_source: str = "manual",
        bypass_circuit_breaker: bool = False,
    ) -> OltSyncResult:
        """Run or join an in-flight full scrape for a single OLT."""
        existing_task = self._in_flight.get(olt_id)
        if existing_task is not None and not existing_task.done():
            result = await existing_task
            return OltSyncResult(
                olt_id=result.olt_id,
                olt_name=result.olt_name,
                sync_log_id=result.sync_log_id,
                status=result.status,
                ports_synced=result.ports_synced,
                onus_synced=result.onus_synced,
                macs_synced=result.macs_synced,
                readings_recorded=result.readings_recorded,
                error_message=result.error_message,
                coalesced=True,
            )

        task = asyncio.create_task(
            self._execute_sync_olt(
                olt_id,
                trigger_source=trigger_source,
                bypass_circuit_breaker=bypass_circuit_breaker,
            )
        )
        self._in_flight[olt_id] = task
        try:
            return await task
        finally:
            if self._in_flight.get(olt_id) is task:
                self._in_flight.pop(olt_id, None)

    async def _execute_sync_olt(
        self,
        olt_id: int,
        *,
        trigger_source: str,
        bypass_circuit_breaker: bool,
    ) -> OltSyncResult:
        semaphore = self._get_semaphore(olt_id)
        async with semaphore:
            async with self._session_factory() as session:
                olt = await session.get(OLT, olt_id)
                if olt is None:
                    return OltSyncResult(
                        olt_id=olt_id,
                        olt_name="unknown",
                        sync_log_id=None,
                        status="failed",
                        error_message=f"OLT {olt_id} not found",
                    )

                if not bypass_circuit_breaker and self._is_circuit_open(olt):
                    return OltSyncResult(
                        olt_id=olt.id,
                        olt_name=olt.name,
                        sync_log_id=None,
                        status="skipped_circuit_open",
                        error_message="Circuit breaker open; cooling down OLT polling",
                    )

                sync_log = await create_sync_log(session, olt.id, trigger_source=trigger_source)
                sync_log_id = sync_log.id
                olt_name = olt.name
                driver = self.build_driver(olt)

            try:
                pon_ports = await driver.fetch_pon_ports()
                onus = await driver.fetch_all_onus()
                mac_bindings = await driver.fetch_mac_bindings()
            except Exception as exc:
                logger.exception("OLT sync failed for olt_id=%s (%s)", olt_id, olt_name)
                self._circuit_opened_at[olt_id] = time.monotonic()
                async with self._session_factory() as session:
                    olt = await session.get(OLT, olt_id)
                    if olt is not None:
                        olt.circuit_state = "open"
                    await finish_sync_log(
                        session,
                        sync_log_id,
                        status="failed",
                        error_message=str(exc),
                    )
                return OltSyncResult(
                    olt_id=olt_id,
                    olt_name=olt_name,
                    sync_log_id=sync_log_id,
                    status="failed",
                    error_message=str(exc),
                )

            async with self._session_factory() as session:
                summary: ScrapeUpsertSummary = await upsert_full_scrape(
                    session,
                    olt_id,
                    pon_ports,
                    onus,
                    mac_bindings,
                )
                olt = await session.get(OLT, olt_id)
                if olt is not None:
                    olt.circuit_state = "closed"
                self._circuit_opened_at.pop(olt_id, None)

                await finish_sync_log(
                    session,
                    sync_log_id,
                    status="success",
                    ports_synced=summary.ports_synced,
                    onus_synced=summary.onus_synced,
                    macs_synced=summary.macs_synced,
                )

            return OltSyncResult(
                olt_id=olt_id,
                olt_name=olt_name,
                sync_log_id=sync_log_id,
                status="success",
                ports_synced=summary.ports_synced,
                onus_synced=summary.onus_synced,
                macs_synced=summary.macs_synced,
                readings_recorded=summary.readings_recorded,
            )

    async def sync_all_active_olts(
        self,
        *,
        trigger_source: str = "cron_0700",
    ) -> list[OltSyncResult]:
        """Synchronize all active OLTs in parallel (per-OLT semaphore=1)."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(OLT.id).where(OLT.is_active.is_(True)).order_by(OLT.id)
            )
            olt_ids = list(result.scalars().all())

        if not olt_ids:
            return []
        results = await asyncio.gather(
            *(self.sync_olt(olt_id, trigger_source=trigger_source) for olt_id in olt_ids)
        )
        return list(results)

    async def _scrape_mikrotik_router(
        self,
        router: MikrotikRouter,
    ) -> list[PPPSessionInfo] | Exception:
        try:
            mt_client = self._mikrotik_factory(
                host=router.host,
                port=router.api_port,
                username=router.username,
                password=router.password_enc,
                use_ssl=router.use_ssl,
            )
            return await mt_client.afetch_all_pppoe_users()
        except Exception as exc:
            logger.exception("MikroTik sync failed for router %s", router.name)
            return exc

    async def sync_all_full(
        self,
        *,
        trigger_source: str = "manual",
    ) -> FullSyncReport:
        """Run an A-to-Z sync: MikroTik PPPoE users into DB + all active OLTs into DB."""
        started = time.monotonic()
        errors: list[str] = []
        total_ppp_users = 0
        online_ppp_users = 0

        async with self._session_factory() as session:
            routers = await list_mikrotik_routers(session, active_only=True)

        if routers:
            merged_by_user: dict[str, PPPSessionInfo] = {}
            any_router_succeeded = False
            outcomes = await asyncio.gather(*(self._scrape_mikrotik_router(r) for r in routers))
            for router, outcome in zip(routers, outcomes, strict=True):
                if isinstance(outcome, Exception):
                    errors.append(f"MikroTik {router.name}: {outcome}")
                    continue
                any_router_succeeded = True
                for user in outcome:
                    existing = merged_by_user.get(user.username)
                    if existing is None or (user.online and not existing.online):
                        merged_by_user[user.username] = user

            if any_router_succeeded:
                combined_users = list(merged_by_user.values())
                total_ppp_users = len(combined_users)
                online_ppp_users = sum(1 for u in combined_users if u.online)
                async with self._session_factory() as session:
                    await upsert_ppp_users(session, combined_users)
        else:
            try:
                mt_client = self._mikrotik_factory(
                    host=settings.mikrotik_host,
                    port=settings.mikrotik_port,
                    username=settings.mikrotik_username,
                    password=settings.mikrotik_password,
                    use_ssl=settings.mikrotik_use_ssl,
                )
                ppp_users = await mt_client.afetch_all_pppoe_users()
                total_ppp_users = len(ppp_users)
                online_ppp_users = sum(1 for u in ppp_users if u.online)
                async with self._session_factory() as session:
                    await upsert_ppp_users(session, ppp_users)
            except Exception as exc:
                logger.exception("MikroTik bulk PPPoE sync failed")
                errors.append(f"MikroTik sync failed: {exc}")

        olt_results = await self.sync_all_active_olts(trigger_source=trigger_source)
        for res in olt_results:
            if res.status == "failed" and res.error_message:
                errors.append(f"OLT {res.olt_name}: {res.error_message}")

        # Auto-correct shifted/mismatched ONU names on ANT Bogura / Office HSGQ OLTs
        onu_names_updated = 0
        async with self._session_factory() as session:
            office_hsgq_olts = (
                await session.execute(select(OLT).where(OLT.is_active.is_(True)))
            ).scalars().all()
            auto_name_olt_ids = [
                o.id
                for o in office_hsgq_olts
                if o.brand.lower() == "hsgq_epon"
                and is_zero_latency_label(o.name)
                and bool(getattr(o, "web_username", None))
                and bool(getattr(o, "web_password_enc", None))
            ]

        for olt_id in auto_name_olt_ids:
            try:
                name_res = await self.sync_hsgq_onu_names(olt_id)
                onu_names_updated += int(name_res.get("updated", 0))
                for err in name_res.get("errors", []) or []:
                    errors.append(f"ONU Name Sync ({name_res.get('olt_name', olt_id)}): {err}")
            except Exception as exc:
                logger.exception("Auto ONU name sync failed for olt_id=%s", olt_id)
                errors.append(f"ONU Name Sync (olt_id={olt_id}): {exc}")

        duration_s = round(time.monotonic() - started, 3)
        return FullSyncReport(
            total_ppp_users=total_ppp_users,
            online_ppp_users=online_ppp_users,
            olt_results=olt_results,
            duration_s=duration_s,
            errors=errors,
            onu_names_updated=onu_names_updated,
        )

    async def sync_hsgq_onu_names(
        self,
        olt_name_or_id: str | int,
    ) -> dict[str, Any]:
        """Push matched MikroTik PPPoE usernames to HSGQ ONU Name fields (ANT Bogura/Office only)."""
        async with self._session_factory() as session:
            if isinstance(olt_name_or_id, int) or str(olt_name_or_id).strip().isdigit():
                olt = await session.get(OLT, int(olt_name_or_id))
            else:
                olt = (
                    await session.execute(
                        select(OLT).where(OLT.name == str(olt_name_or_id).strip()).limit(1)
                    )
                ).scalar_one_or_none()

            if olt is None:
                return {"ok": False, "error": f"OLT '{olt_name_or_id}' not found."}
            if olt.brand.lower() != "hsgq_epon":
                return {
                    "ok": False,
                    "error": f"OLT '{olt.name}' is '{olt.brand}'; ONU name sync is only supported for HSGQ EPON OLTs.",
                }
            if not is_zero_latency_label(olt.name):
                return {
                    "ok": False,
                    "error": f"OLT '{olt.name}' is not an ANT Bogura / Office OLT; ONU name write is restricted to office OLTs.",
                }

            ppp_rows = (await session.execute(select(PppUser))).scalars().all()
            mac_to_user: dict[str, str] = {}
            for pu in ppp_rows:
                if pu.mac_address:
                    mac_to_user[pu.mac_address.lower()] = pu.username

            onus = (await session.execute(select(Onu).where(Onu.olt_id == olt.id))).scalars().all()
            onu_by_id = {o.id: o for o in onus}
            bindings = (
                await session.execute(select(MacBinding).where(MacBinding.olt_id == olt.id))
            ).scalars().all()

            onu_target_name: dict[int, str] = {}
            for o in onus:
                if o.onu_mac and o.onu_mac.lower() in mac_to_user:
                    onu_target_name[o.id] = mac_to_user[o.onu_mac.lower()]
            for b in bindings:
                if b.onu_id is not None and b.learned_mac.lower() in mac_to_user:
                    onu_target_name.setdefault(b.onu_id, mac_to_user[b.learned_mac.lower()])

            updates: list[tuple[int, int, str]] = []
            already_matched = 0
            for oid, target_name in onu_target_name.items():
                o = onu_by_id.get(oid)
                if o is None:
                    continue
                if (o.name or "").strip() == target_name:
                    already_matched += 1
                    continue
                updates.append((o.pon_index, o.onu_num, target_name))

            driver = self.build_driver(olt)
            olt_name = olt.name
            olt_id = olt.id

        if not hasattr(driver, "sync_onu_names"):
            return {"ok": False, "error": f"Driver for '{olt_name}' does not support ONU name sync."}

        updated, errors = await driver.sync_onu_names(updates)
        if updated > 0:
            async with self._session_factory() as session:
                onus = (
                    await session.execute(select(Onu).where(Onu.olt_id == olt_id))
                ).scalars().all()
                by_pon_onu = {(o.pon_index, o.onu_num): o for o in onus}
                for pon_id, onu_id, target_name in updates[:updated]:
                    if (pon_id, onu_id) in by_pon_onu:
                        by_pon_onu[(pon_id, onu_id)].name = target_name

        return {
            "ok": len(errors) == 0,
            "olt_name": olt_name,
            "matched_total": len(onu_target_name),
            "already_synced": already_matched,
            "attempted": len(updates),
            "updated": updated,
            "errors": errors,
        }
