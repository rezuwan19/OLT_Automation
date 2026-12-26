"""Targeted ONU optical power lookup service (PPP/IP/MAC -> PON/ONU -> single SNMP GET)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select

from olt_auto.config import settings
from olt_auto.db.models import OLT, MikrotikRouter, PppUser
from olt_auto.db.repository import (
    DbUserOpticalResult,
    OnuLookupResult,
    list_mikrotik_routers,
    lookup_onu_by_mac,
    lookup_user_optical_from_db,
    normalize_mac,
    record_optical_reading,
)
from olt_auto.db.session import async_session_scope
from olt_auto.drivers.base import BaseOLTDriver, OnuRecord
from olt_auto.drivers.registry import get_driver
from olt_auto.mikrotik.client import MikroTikClient, MikroTikError, PPPSessionInfo

logger = logging.getLogger(__name__)


class LookupError(Exception):
    """Base error for targeted optical power lookups."""


class LookupValidationError(LookupError):
    """Raised when lookup input parameters are invalid."""


class LookupNotFoundError(LookupError):
    """Raised when the PPPoE session or ONU MAC cannot be resolved."""


@dataclass(slots=True)
class DbUserLookupResult:
    """Structured DB-first lookup result with VLAN RBAC enforcement."""

    username: str
    status: Literal[
        "ok",
        "not_found",
        "unauthorized_vlan",
        "no_onu_match",
        "offline",
        "needs_sync",
    ]
    vlan_id: int | None = None
    data: DbUserOpticalResult | None = None


@dataclass(slots=True)
class TargetOnuOpticalResult:
    """Single-ONU optical power lookup response."""

    query_mac: str
    pppoe_username: str | None
    ppp_ip: str | None
    match_source: str
    olt_id: int
    olt_name: str
    card_index: int
    pon_index: int
    pon_port_name: str | None
    onu_num: int
    device_index: int
    onu_mac: str
    onu_sn: str | None
    oper_status: str
    rx_power_dbm: float | None
    tx_power_dbm: float | None
    olt_rx_power_dbm: float | None
    bias_ma: float | None
    voltage_mv: float | None
    temperature_c: float | None
    cached: bool
    recorded_at: datetime


class LookupService:
    """Resolves PPPoE/IP/MAC to a single ONU and fetches only that ONU's optical power."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] = async_session_scope,
        driver_factory: Callable[..., BaseOLTDriver] = get_driver,
        mikrotik_factory: Callable[..., MikroTikClient] | None = None,
        cooldown_seconds: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._driver_factory = driver_factory
        self._mikrotik_factory = mikrotik_factory or self._default_mikrotik_factory
        self._cooldown_seconds = (
            cooldown_seconds
            if cooldown_seconds is not None
            else settings.onu_lookup_cooldown_seconds
        )
        self._in_flight: dict[int, asyncio.Task[TargetOnuOpticalResult]] = {}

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

    def _build_driver(self, olt: OLT) -> BaseOLTDriver:
        driver_key = f"{olt.brand}_{olt.technology}".lower()
        return self._driver_factory(
            driver_key,
            host=olt.host,
            port=olt.snmp_port,
            community=olt.snmp_community_ro,
            timeout=settings.olt_snmp_timeout_seconds,
        )

    async def _resolve_mac_from_mikrotik(
        self,
        *,
        pppoe_user: str | None,
        ppp_ip: str | None,
    ) -> PPPSessionInfo:
        async with self._session_factory() as session:
            router = (
                await session.execute(
                    select(MikrotikRouter)
                    .where(MikrotikRouter.is_active.is_(True))
                    .order_by(MikrotikRouter.id)
                    .limit(1)
                )
            ).scalar_one_or_none()

        if router is not None:
            client = self._mikrotik_factory(
                host=router.host,
                port=router.api_port,
                username=router.username,
                password=router.password_enc,
                use_ssl=router.use_ssl,
            )
        else:
            client = self._mikrotik_factory(
                host=settings.mikrotik_host,
                port=settings.mikrotik_port,
                username=settings.mikrotik_username,
                password=settings.mikrotik_password,
                use_ssl=settings.mikrotik_use_ssl,
            )

        ppp_session = await client.aresolve_pppoe(username=pppoe_user, ip_address=ppp_ip)
        if ppp_session is None or not ppp_session.mac_address:
            raise LookupNotFoundError(
                "No active PPPoE session or MAC address found on MikroTik for the given query."
            )
        return ppp_session

    def _is_within_cooldown(self, lookup: OnuLookupResult) -> bool:
        if self._cooldown_seconds <= 0 or lookup.latest_reading is None:
            return False
        recorded_at = lookup.latest_reading.recorded_at
        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(tzinfo=UTC)
        age_seconds = (datetime.now(UTC) - recorded_at).total_seconds()
        return age_seconds < self._cooldown_seconds

    @staticmethod
    def _from_cached(
        lookup: OnuLookupResult,
        *,
        query_mac: str,
        pppoe_username: str | None,
        ppp_ip: str | None,
    ) -> TargetOnuOpticalResult:
        reading = lookup.latest_reading
        recorded_at = reading.recorded_at if reading is not None else lookup.onu.updated_at
        return TargetOnuOpticalResult(
            query_mac=query_mac,
            pppoe_username=pppoe_username,
            ppp_ip=ppp_ip,
            match_source=lookup.match_source,
            olt_id=lookup.olt.id,
            olt_name=lookup.olt.name,
            card_index=lookup.onu.card_index,
            pon_index=lookup.onu.pon_index,
            pon_port_name=lookup.pon_port.port_name if lookup.pon_port else None,
            onu_num=lookup.onu.onu_num,
            device_index=lookup.onu.device_index,
            onu_mac=lookup.onu.onu_mac,
            onu_sn=lookup.onu.onu_sn,
            oper_status=lookup.onu.oper_status,
            rx_power_dbm=reading.rx_power_dbm if reading else None,
            tx_power_dbm=reading.tx_power_dbm if reading else None,
            olt_rx_power_dbm=reading.olt_rx_power_dbm if reading else None,
            bias_ma=reading.bias_ma if reading else None,
            voltage_mv=reading.voltage_mv if reading else None,
            temperature_c=reading.temperature_c if reading else None,
            cached=True,
            recorded_at=recorded_at,
        )

    async def lookup_optical_power(
        self,
        *,
        pppoe_user: str | None = None,
        ppp_ip: str | None = None,
        mac: str | None = None,
        olt_id: int | None = None,
        force_refresh: bool = False,
    ) -> TargetOnuOpticalResult:
        """Resolve a subscriber to one ONU and return only that ONU's optical power."""
        if not any([pppoe_user, ppp_ip, mac]):
            raise LookupValidationError("Provide at least one of pppoe_user, ppp_ip, or mac.")

        resolved_user = pppoe_user
        resolved_ip = ppp_ip
        raw_mac = mac

        if not raw_mac:
            ppp_session = await self._resolve_mac_from_mikrotik(
                pppoe_user=pppoe_user,
                ppp_ip=ppp_ip,
            )
            raw_mac = ppp_session.mac_address
            resolved_user = ppp_session.username or resolved_user
            resolved_ip = ppp_session.ip_address or resolved_ip

        try:
            canonical_mac = normalize_mac(raw_mac or "")
        except ValueError as exc:
            raise LookupValidationError(f"Invalid MAC address: {raw_mac!r}") from exc

        async with self._session_factory() as session:
            lookup = await lookup_onu_by_mac(session, canonical_mac, olt_id=olt_id)

        if lookup is None:
            raise LookupNotFoundError(
                f"MAC {canonical_mac} not found in local OLT database. Run a full OLT sync first."
            )

        if not force_refresh and self._is_within_cooldown(lookup):
            return self._from_cached(
                lookup,
                query_mac=canonical_mac,
                pppoe_username=resolved_user,
                ppp_ip=resolved_ip,
            )

        onu_id = lookup.onu.id
        existing_task = self._in_flight.get(onu_id)
        if existing_task is not None and not existing_task.done():
            return await existing_task

        task = asyncio.create_task(
            self._fetch_and_persist_target_onu(
                lookup,
                query_mac=canonical_mac,
                pppoe_username=resolved_user,
                ppp_ip=resolved_ip,
            )
        )
        self._in_flight[onu_id] = task
        try:
            return await task
        finally:
            if self._in_flight.get(onu_id) is task:
                self._in_flight.pop(onu_id, None)

    async def _fetch_and_persist_target_onu(
        self,
        lookup: OnuLookupResult,
        *,
        query_mac: str,
        pppoe_username: str | None,
        ppp_ip: str | None,
    ) -> TargetOnuOpticalResult:
        driver = self._build_driver(lookup.olt)
        fresh: OnuRecord = await driver.fetch_onu_optical_power(lookup.onu.device_index)

        async with self._session_factory() as session:
            reading = await record_optical_reading(
                session,
                lookup.onu.id,
                fresh,
                source="targeted_get",
            )
            recorded_at = reading.recorded_at

        return TargetOnuOpticalResult(
            query_mac=query_mac,
            pppoe_username=pppoe_username,
            ppp_ip=ppp_ip,
            match_source=lookup.match_source,
            olt_id=lookup.olt.id,
            olt_name=lookup.olt.name,
            card_index=lookup.onu.card_index,
            pon_index=lookup.onu.pon_index,
            pon_port_name=lookup.pon_port.port_name if lookup.pon_port else None,
            onu_num=lookup.onu.onu_num,
            device_index=lookup.onu.device_index,
            onu_mac=lookup.onu.onu_mac,
            onu_sn=fresh.onu_sn or lookup.onu.onu_sn,
            oper_status=fresh.oper_status if fresh.oper_status != "unknown" else lookup.onu.oper_status,
            rx_power_dbm=fresh.rx_power_dbm,
            tx_power_dbm=fresh.tx_power_dbm,
            olt_rx_power_dbm=fresh.olt_rx_power_dbm,
            bias_ma=fresh.bias_ma,
            voltage_mv=fresh.voltage_mv,
            temperature_c=fresh.temperature_c,
            cached=False,
            recorded_at=recorded_at,
        )

    @staticmethod
    def _evaluate_db_result(
        username: str,
        raw: DbUserOpticalResult | None,
        *,
        allowed_vlans: set[int] | None,
        is_admin: bool,
    ) -> DbUserLookupResult:
        if raw is None:
            return DbUserLookupResult(username=username, status="not_found")

        if not is_admin and (
            allowed_vlans is None or raw.vlan_id is None or raw.vlan_id not in allowed_vlans
        ):
            return DbUserLookupResult(
                username=raw.username,
                status="unauthorized_vlan",
                vlan_id=None,
                data=None,
            )

        if raw.onu is None:
            return DbUserLookupResult(
                username=raw.username,
                status="no_onu_match",
                vlan_id=raw.vlan_id,
                data=raw,
            )

        return DbUserLookupResult(
            username=raw.username,
            status="ok",
            vlan_id=raw.vlan_id,
            data=raw,
        )

    async def lookup_user_from_db(
        self,
        username: str,
        *,
        allowed_vlans: set[int] | None = None,
        is_admin: bool = False,
    ) -> DbUserLookupResult:
        """DB-only lookup by PPPoE username with strict VLAN RBAC (never hits OLT/MikroTik)."""
        cleaned = username.strip()
        if not cleaned:
            return DbUserLookupResult(username=username, status="not_found")

        async with self._session_factory() as session:
            raw = await lookup_user_optical_from_db(session, cleaned)
        return self._evaluate_db_result(
            cleaned,
            raw,
            allowed_vlans=allowed_vlans,
            is_admin=is_admin,
        )

    async def lookup_bulk_from_db(
        self,
        usernames: Sequence[str],
        *,
        allowed_vlans: set[int] | None = None,
        is_admin: bool = False,
    ) -> list[DbUserLookupResult]:
        """DB-only bulk lookup by PPPoE usernames with strict VLAN RBAC."""
        results: list[DbUserLookupResult] = []
        async with self._session_factory() as session:
            for username in usernames:
                cleaned = username.strip()
                if not cleaned:
                    results.append(DbUserLookupResult(username=username, status="not_found"))
                    continue
                raw = await lookup_user_optical_from_db(session, cleaned)
                results.append(
                    self._evaluate_db_result(
                        cleaned,
                        raw,
                        allowed_vlans=allowed_vlans,
                        is_admin=is_admin,
                    )
                )
        return results

    async def _fetch_active_mikrotik_sessions(self) -> dict[str, PPPSessionInfo]:
        """Fetch online PPPoE sessions across all active MikroTik routers (or .env fallback)."""
        async with self._session_factory() as session:
            routers = await list_mikrotik_routers(session, active_only=True)

        clients: list[tuple[str, Any]] = []
        if routers:
            for router in routers:
                clients.append(
                    (
                        router.name,
                        self._mikrotik_factory(
                            host=router.host,
                            port=router.api_port,
                            username=router.username,
                            password=router.password_enc,
                            use_ssl=router.use_ssl,
                        ),
                    )
                )
        else:
            clients.append(
                (
                    "default",
                    self._mikrotik_factory(
                        host=settings.mikrotik_host,
                        port=settings.mikrotik_port,
                        username=settings.mikrotik_username,
                        password=settings.mikrotik_password,
                        use_ssl=settings.mikrotik_use_ssl,
                    ),
                )
            )

        async def _poll_one(name: str, client: Any) -> list[PPPSessionInfo]:
            try:
                return await client.afetch_all_pppoe_users()
            except (MikroTikError, OSError, TimeoutError, RuntimeError) as exc:
                logger.warning("MikroTik active-check failed for %s: %s", name, exc)
                return []

        batches = await asyncio.gather(*(_poll_one(name, client) for name, client in clients))
        active_by_user: dict[str, PPPSessionInfo] = {}
        for batch in batches:
            for user in batch:
                if user.online and user.username:
                    active_by_user[user.username.strip().lower()] = user
        return active_by_user

    @staticmethod
    def _build_synthetic_db_result(
        active_user: PPPSessionInfo,
        onu_match: OnuLookupResult,
        existing_db: DbUserOpticalResult | None,
    ) -> DbUserOpticalResult:
        if existing_db is not None:
            ppp_user = existing_db.ppp_user
            vlan_id = (
                existing_db.vlan_id
                if existing_db.vlan_id is not None
                else active_user.vlan_id
            )
        else:
            norm_mac = None
            if active_user.mac_address:
                try:
                    norm_mac = normalize_mac(active_user.mac_address)
                except ValueError:
                    norm_mac = active_user.mac_address.strip().lower()
            ppp_user = PppUser(
                username=active_user.username,
                mac_address=norm_mac,
                ip_address=active_user.ip_address,
                service=active_user.service,
                interface_name=active_user.interface_name,
                mikrotik_vlan_id=active_user.vlan_id,
                online=True,
                uptime=active_user.uptime,
                source=active_user.source,
            )
            vlan_id = active_user.vlan_id

        return DbUserOpticalResult(
            username=ppp_user.username,
            ppp_user=ppp_user,
            olt=onu_match.olt,
            pon_port=onu_match.pon_port,
            onu=onu_match.onu,
            latest_reading=onu_match.latest_reading,
            vlan_id=vlan_id,
            match_source=onu_match.match_source,
        )

    async def lookup_bulk_with_active_check(
        self,
        usernames: Sequence[str],
        *,
        allowed_vlans: set[int] | None = None,
        is_admin: bool = False,
    ) -> list[DbUserLookupResult]:
        """Check live MikroTik active PPPoE status, enforce VLAN RBAC, and read DB optical power."""
        active_by_user = await self._fetch_active_mikrotik_sessions()
        results: list[DbUserLookupResult] = []

        async with self._session_factory() as session:
            for username in usernames:
                cleaned = username.strip()
                if not cleaned:
                    results.append(
                        DbUserLookupResult(
                            username=username,
                            status="not_found",
                            vlan_id=None,
                            data=None,
                        )
                    )
                    continue

                db_res = await lookup_user_optical_from_db(session, cleaned)
                active_user = active_by_user.get(cleaned.lower())

                # User is NOT online in MikroTik
                if active_user is None:
                    effective_vlan = db_res.vlan_id if db_res is not None else None
                    if db_res is not None and (
                        is_admin
                        or (
                            allowed_vlans is not None
                            and effective_vlan is not None
                            and effective_vlan in allowed_vlans
                        )
                    ):
                        results.append(
                            DbUserLookupResult(
                                username=db_res.username,
                                status="offline",
                                vlan_id=None,
                                data=None,
                            )
                        )
                    else:
                        results.append(
                            DbUserLookupResult(
                                username=cleaned,
                                status="not_found",
                                vlan_id=None,
                                data=None,
                            )
                        )
                    continue

                # User IS online in MikroTik; if DB had no ONU match, try matching by live MAC
                effective_data = db_res
                if (
                    (effective_data is None or effective_data.onu is None)
                    and active_user.mac_address
                ):
                    try:
                        onu_match = await lookup_onu_by_mac(session, active_user.mac_address)
                    except ValueError:
                        onu_match = None
                    if onu_match is not None:
                        effective_data = self._build_synthetic_db_result(
                            active_user,
                            onu_match,
                            effective_data,
                        )

                effective_vlan: int | None = None
                if effective_data is not None and effective_data.vlan_id is not None:
                    effective_vlan = effective_data.vlan_id
                elif active_user.vlan_id is not None:
                    effective_vlan = active_user.vlan_id

                if not is_admin and (
                    allowed_vlans is None
                    or (effective_vlan is not None and effective_vlan not in allowed_vlans)
                ):
                    results.append(
                        DbUserLookupResult(
                            username=active_user.username,
                            status="not_found",
                            vlan_id=None,
                            data=None,
                        )
                    )
                    continue

                reading = effective_data.latest_reading if effective_data is not None else None
                has_optical = reading is not None and (
                    reading.rx_power_dbm is not None or reading.tx_power_dbm is not None
                )
                vlan_authorized = is_admin or (
                    allowed_vlans is not None
                    and effective_vlan is not None
                    and effective_vlan in allowed_vlans
                )

                if has_optical and vlan_authorized and effective_data is not None:
                    results.append(
                        DbUserLookupResult(
                            username=effective_data.username,
                            status="ok",
                            vlan_id=effective_vlan,
                            data=effective_data,
                        )
                    )
                else:
                    results.append(
                        DbUserLookupResult(
                            username=active_user.username,
                            status="needs_sync",
                            vlan_id=effective_vlan,
                            data=None,
                        )
                    )

        return results
