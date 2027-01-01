"""Database repository helpers for OLT scrapes, MAC lookups, and sync logs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from olt_auto.db.models import (
    OLT,
    GroupAllowedVlan,
    MacBinding,
    MikrotikRouter,
    Onu,
    OpticalReading,
    PonPort,
    PppUser,
    SyncLog,
    TelegramGroup,
    utcnow,
)
from olt_auto.drivers.base import MacBindingRecord, OnuRecord, PonPortRecord

_HEX_STRIP_RE = re.compile(r"[^0-9a-fA-F]")


def normalize_mac(mac: str) -> str:
    """Normalize any MAC address format into lowercase colon-separated aa:bb:cc:dd:ee:ff."""
    if not mac or not isinstance(mac, str):
        raise ValueError("MAC address must be a non-empty string")
    hex_digits = _HEX_STRIP_RE.sub("", mac).lower()
    if len(hex_digits) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return ":".join(hex_digits[i : i + 2] for i in range(0, 12, 2))


def _safe_normalize_mac(mac: str | None) -> str:
    """Normalize MAC if valid, otherwise return stripped lowercase fallback."""
    if not mac:
        return ""
    try:
        return normalize_mac(mac)
    except ValueError:
        return mac.strip().lower()


@dataclass(slots=True)
class ScrapeUpsertSummary:
    """Counts produced by upserting a full OLT scrape."""

    ports_synced: int
    onus_synced: int
    macs_synced: int
    readings_recorded: int


@dataclass(slots=True)
class OnuLookupResult:
    """Resolved ONU with its OLT, PON port, and latest optical reading."""

    olt: OLT
    onu: Onu
    pon_port: PonPort | None
    latest_reading: OpticalReading | None
    match_source: str


@dataclass(slots=True)
class PonOnuReportRow:
    """Single ONU row with matched PPPoE username and optical metrics for PDF reports."""

    pon_index: int
    onu_num: int
    onu_mac: str
    onu_name: str | None
    pppoe_username: str | None
    oper_status: str
    distance_m: int | None
    rx_power_dbm: float | None
    tx_power_dbm: float | None
    temperature_c: float | None
    last_reading_at: datetime | None


@dataclass(slots=True)
class OltReportData:
    """Structured OLT / PON report dataset grouped by PON index."""

    olt_id: int
    olt_name: str
    brand: str
    host: str
    last_sync_at: datetime | None
    pon_filter: int | None
    available_pons: list[int]
    rows_by_pon: dict[int, list[PonOnuReportRow]]


def _has_optical_metrics(record: OnuRecord) -> bool:
    """Return True when at least one optical metric is present on an OnuRecord."""
    return any(
        value is not None
        for value in (
            record.rx_power_dbm,
            record.tx_power_dbm,
            record.olt_rx_power_dbm,
            record.bias_ma,
            record.voltage_mv,
            record.temperature_c,
        )
    )


def _build_optical_reading(
    onu_id: int,
    record: OnuRecord,
    *,
    source: str,
    recorded_at: datetime,
) -> OpticalReading:
    """Construct an OpticalReading ORM instance from an OnuRecord."""
    return OpticalReading(
        onu_id=onu_id,
        rx_power_dbm=record.rx_power_dbm,
        tx_power_dbm=record.tx_power_dbm,
        olt_rx_power_dbm=record.olt_rx_power_dbm,
        bias_ma=record.bias_ma,
        voltage_mv=record.voltage_mv,
        temperature_c=record.temperature_c,
        source=source,
        recorded_at=recorded_at,
    )


def _apply_pon_port_record(port: PonPort, record: PonPortRecord, now: datetime) -> None:
    """Copy normalized PonPortRecord fields onto a PonPort ORM instance."""
    port.port_name = record.port_name
    port.port_type = record.port_type
    port.admin_status = record.admin_status
    port.oper_status = record.oper_status
    port.max_onu_support = record.max_onu_support
    port.up_onu_count = record.up_onu_count
    port.tx_power_dbm = record.tx_power_dbm
    port.rx_power_dbm = record.rx_power_dbm
    port.bias_ma = record.bias_ma
    port.vcc_mv = record.vcc_mv
    port.updated_at = now


def _apply_onu_record(
    onu: Onu,
    record: OnuRecord,
    pon_port_id: int | None,
    now: datetime,
) -> None:
    """Copy normalized OnuRecord fields onto an Onu ORM instance."""
    onu.pon_port_id = pon_port_id
    onu.card_index = record.card_index
    onu.pon_index = record.pon_index
    onu.onu_num = record.onu_num
    onu.onu_mac = _safe_normalize_mac(record.onu_mac)
    if record.onu_sn is not None:
        onu.onu_sn = record.onu_sn
    if record.llid_id is not None:
        onu.llid_id = record.llid_id
    if record.name is not None:
        onu.name = record.name
    onu.oper_status = record.oper_status
    if record.distance_m is not None:
        onu.distance_m = record.distance_m
    onu.updated_at = now


async def upsert_full_scrape(
    session: AsyncSession,
    olt_id: int,
    pon_ports: Sequence[PonPortRecord],
    onus: Sequence[OnuRecord],
    mac_bindings: Sequence[MacBindingRecord],
    *,
    recorded_at: datetime | None = None,
) -> ScrapeUpsertSummary:
    """Upsert PON ports, ONUs, MAC bindings, and optical readings for one OLT."""
    now = recorded_at or utcnow()

    # 1. Upsert PON ports
    existing_ports_res = await session.execute(select(PonPort).where(PonPort.olt_id == olt_id))
    port_map: dict[tuple[int, int], PonPort] = {
        (p.card_index, p.port_index): p for p in existing_ports_res.scalars().all()
    }
    ports_synced = 0
    for rec in pon_ports:
        key = (rec.card_index, rec.port_index)
        port = port_map.get(key)
        if port is None:
            port = PonPort(olt_id=olt_id, card_index=rec.card_index, port_index=rec.port_index, port_name=rec.port_name)
            session.add(port)
            port_map[key] = port
        _apply_pon_port_record(port, rec, now)
        ports_synced += 1

    await session.flush()
    port_id_map = {key: port.id for key, port in port_map.items()}

    # 2. Upsert ONUs (and prune ONUs that were deleted from the OLT since last sync)
    existing_onus_res = await session.execute(select(Onu).where(Onu.olt_id == olt_id))
    onu_map: dict[int, Onu] = {o.device_index: o for o in existing_onus_res.scalars().all()}
    seen_device_indices: set[int] = set()
    upserted_onu_records: list[tuple[Onu, OnuRecord]] = []
    onus_synced = 0

    for rec in onus:
        seen_device_indices.add(rec.device_index)
        pon_port_id = port_id_map.get((rec.card_index, rec.pon_index))
        onu = onu_map.get(rec.device_index)
        if onu is None:
            onu = Onu(
                olt_id=olt_id,
                device_index=rec.device_index,
                card_index=rec.card_index,
                pon_index=rec.pon_index,
                onu_num=rec.onu_num,
                onu_mac=_safe_normalize_mac(rec.onu_mac),
            )
            session.add(onu)
            onu_map[rec.device_index] = onu
        _apply_onu_record(onu, rec, pon_port_id, now)
        upserted_onu_records.append((onu, rec))
        onus_synced += 1

    if seen_device_indices:
        stale_device_indices = [
            dev_idx for dev_idx in onu_map if dev_idx not in seen_device_indices
        ]
        if stale_device_indices:
            stale_onu_ids = [onu_map[dev_idx].id for dev_idx in stale_device_indices]
            await session.execute(
                delete(OpticalReading).where(OpticalReading.onu_id.in_(stale_onu_ids))
            )
            await session.execute(
                delete(MacBinding).where(MacBinding.onu_id.in_(stale_onu_ids))
            )
            await session.execute(delete(Onu).where(Onu.id.in_(stale_onu_ids)))
            for dev_idx in stale_device_indices:
                onu_map.pop(dev_idx, None)

    await session.flush()
    onu_id_map = {device_index: onu.id for device_index, onu in onu_map.items()}

    # 3. Insert optical readings for ONUs with telemetry
    readings_recorded = 0
    for onu, rec in upserted_onu_records:
        if _has_optical_metrics(rec):
            session.add(_build_optical_reading(onu.id, rec, source="full_sync", recorded_at=now))
            readings_recorded += 1

    # 4. Upsert MAC bindings (and prune bindings no longer learned on the OLT)
    existing_bindings_res = await session.execute(
        select(MacBinding).where(MacBinding.olt_id == olt_id)
    )
    binding_map: dict[str, MacBinding] = {
        b.learned_mac: b for b in existing_bindings_res.scalars().all()
    }
    seen_macs: set[str] = set()
    macs_synced = 0

    for rec in mac_bindings:
        try:
            normalized_mac = normalize_mac(rec.learned_mac)
        except ValueError:
            continue

        onu_id = onu_id_map.get(rec.device_index)
        if onu_id is None:
            continue

        seen_macs.add(normalized_mac)
        binding = binding_map.get(normalized_mac)
        if binding is None:
            binding = MacBinding(
                olt_id=olt_id,
                onu_id=onu_id,
                learned_mac=normalized_mac,
                vlan_id=rec.vlan_id,
                uni_port=rec.uni_port,
                source=rec.source,
                last_seen_at=now,
            )
            session.add(binding)
            binding_map[normalized_mac] = binding
        else:
            binding.onu_id = onu_id
            binding.vlan_id = rec.vlan_id
            binding.uni_port = rec.uni_port
            binding.source = rec.source
            binding.last_seen_at = now
        macs_synced += 1

    if seen_macs:
        stale_binding_ids = [
            b.id for mac, b in binding_map.items() if mac not in seen_macs
        ]
        if stale_binding_ids:
            await session.execute(
                delete(MacBinding).where(MacBinding.id.in_(stale_binding_ids))
            )

    # 5. Touch OLT last_sync_at
    olt = await session.get(OLT, olt_id)
    if olt is not None:
        olt.last_sync_at = now

    await session.flush()
    return ScrapeUpsertSummary(
        ports_synced=ports_synced,
        onus_synced=onus_synced,
        macs_synced=macs_synced,
        readings_recorded=readings_recorded,
    )


async def lookup_onu_by_mac(
    session: AsyncSession,
    mac: str,
    *,
    olt_id: int | None = None,
) -> OnuLookupResult | None:
    """Look up an ONU, its PON port, and latest optical reading by normalized MAC.

    Checks ``onus.onu_mac`` first, then ``mac_bindings.learned_mac``.
    """
    normalized = normalize_mac(mac)

    onu_stmt = (
        select(Onu)
        .options(selectinload(Onu.olt), selectinload(Onu.pon_port))
        .where(Onu.onu_mac == normalized)
        .order_by(Onu.updated_at.desc(), Onu.id.desc())
        .limit(1)
    )
    if olt_id is not None:
        onu_stmt = onu_stmt.where(Onu.olt_id == olt_id)

    onu = (await session.execute(onu_stmt)).scalar_one_or_none()
    match_source = "onu_mac"

    if onu is None:
        binding_stmt = (
            select(MacBinding)
            .options(
                selectinload(MacBinding.onu).selectinload(Onu.olt),
                selectinload(MacBinding.onu).selectinload(Onu.pon_port),
            )
            .where(MacBinding.learned_mac == normalized)
            .order_by(MacBinding.last_seen_at.desc(), MacBinding.id.desc())
            .limit(1)
        )
        if olt_id is not None:
            binding_stmt = binding_stmt.where(MacBinding.olt_id == olt_id)

        binding = (await session.execute(binding_stmt)).scalar_one_or_none()
        if binding is None:
            return None
        onu = binding.onu
        match_source = "mac_binding"

    reading_stmt = (
        select(OpticalReading)
        .where(OpticalReading.onu_id == onu.id)
        .order_by(OpticalReading.recorded_at.desc(), OpticalReading.id.desc())
        .limit(1)
    )
    latest_reading = (await session.execute(reading_stmt)).scalar_one_or_none()

    return OnuLookupResult(
        olt=onu.olt,
        onu=onu,
        pon_port=onu.pon_port,
        latest_reading=latest_reading,
        match_source=match_source,
    )


async def record_optical_reading(
    session: AsyncSession,
    onu_id: int,
    record: OnuRecord,
    *,
    source: str = "targeted_get",
    recorded_at: datetime | None = None,
) -> OpticalReading:
    """Persist a fresh optical reading for an ONU and update its status fields."""
    now = recorded_at or utcnow()
    onu = await session.get(Onu, onu_id)
    if onu is not None:
        onu.oper_status = record.oper_status
        if record.onu_sn is not None:
            onu.onu_sn = record.onu_sn
        if record.distance_m is not None:
            onu.distance_m = record.distance_m
        onu.updated_at = now

    reading = _build_optical_reading(onu_id, record, source=source, recorded_at=now)
    session.add(reading)
    await session.flush()
    return reading


async def create_sync_log(
    session: AsyncSession,
    olt_id: int,
    trigger_source: str = "manual",
) -> SyncLog:
    """Create a running SyncLog entry for an OLT sync."""
    log = SyncLog(
        olt_id=olt_id,
        trigger_source=trigger_source,
        status="running",
        started_at=utcnow(),
    )
    session.add(log)
    await session.flush()
    return log


async def finish_sync_log(
    session: AsyncSession,
    sync_log_id: int,
    *,
    status: str,
    ports_synced: int = 0,
    onus_synced: int = 0,
    macs_synced: int = 0,
    error_message: str | None = None,
) -> SyncLog | None:
    """Finalize a SyncLog entry with counts, status, and finish timestamp."""
    log = await session.get(SyncLog, sync_log_id)
    if log is None:
        return None
    log.status = status
    log.ports_synced = ports_synced
    log.onus_synced = onus_synced
    log.macs_synced = macs_synced
    log.error_message = error_message
    log.finished_at = utcnow()
    await session.flush()
    return log


@dataclass(slots=True)
class DbUserOpticalResult:
    """DB-first subscriber lookup combining PPPoE user, ONU, PON port, optical reading, and VLAN."""

    username: str
    ppp_user: PppUser
    olt: OLT | None
    pon_port: PonPort | None
    onu: Onu | None
    latest_reading: OpticalReading | None
    vlan_id: int | None
    match_source: str | None


def _read_attr(record: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a dataclass/object or a mapping."""
    if isinstance(record, dict):
        return record.get(name, default)
    return getattr(record, name, default)


async def upsert_ppp_users(
    session: AsyncSession,
    records: Sequence[Any],
    *,
    synced_at: datetime | None = None,
) -> int:
    """Bulk-upsert synced MikroTik PPPoE users and mark missing online users offline."""
    now = synced_at or utcnow()
    existing_res = await session.execute(select(PppUser))
    user_map: dict[str, PppUser] = {u.username: u for u in existing_res.scalars().all()}

    seen_usernames: set[str] = set()
    upserted_count = 0

    for rec in records:
        raw_username = _read_attr(rec, "username")
        if not raw_username or not isinstance(raw_username, str):
            continue
        username = raw_username.strip()
        if not username:
            continue

        seen_usernames.add(username)
        raw_mac = _read_attr(rec, "mac_address")
        try:
            normalized_mac = normalize_mac(raw_mac) if raw_mac else None
        except ValueError:
            normalized_mac = None

        vlan_id = _read_attr(rec, "mikrotik_vlan_id")
        if vlan_id is None:
            vlan_id = _read_attr(rec, "vlan_id")

        online = bool(_read_attr(rec, "online", False))
        ip_address = _read_attr(rec, "ip_address")
        service = _read_attr(rec, "service") or "pppoe"
        interface_name = _read_attr(rec, "interface_name")
        uptime = _read_attr(rec, "uptime")
        source = _read_attr(rec, "source") or "ppp_active"

        user = user_map.get(username)
        if user is None:
            user = PppUser(
                username=username,
                mac_address=normalized_mac,
                ip_address=ip_address,
                service=service,
                interface_name=interface_name,
                mikrotik_vlan_id=vlan_id,
                online=online,
                uptime=uptime,
                source=source,
                last_synced_at=now,
            )
            session.add(user)
            user_map[username] = user
        else:
            user.mac_address = normalized_mac
            user.ip_address = ip_address
            user.service = service
            user.interface_name = interface_name
            user.mikrotik_vlan_id = vlan_id
            user.online = online
            user.uptime = uptime
            user.source = source
            user.last_synced_at = now
        upserted_count += 1

    for username, user in user_map.items():
        if username not in seen_usernames and user.online:
            user.online = False
            user.uptime = None
            user.last_synced_at = now

    await session.flush()
    return upserted_count


async def lookup_user_optical_from_db(
    session: AsyncSession,
    username: str,
) -> DbUserOpticalResult | None:
    """Resolve a PPPoE username to its ONU, PON port, latest optical reading, and VLAN from DB."""
    cleaned = username.strip()
    if not cleaned:
        return None

    ppp_user = (
        await session.execute(select(PppUser).where(PppUser.username == cleaned).limit(1))
    ).scalar_one_or_none()
    if ppp_user is None:
        ppp_user = (
            await session.execute(
                select(PppUser)
                .where(func.lower(PppUser.username) == cleaned.lower())
                .limit(1)
            )
        ).scalar_one_or_none()

    if ppp_user is None:
        return None

    if not ppp_user.mac_address:
        return DbUserOpticalResult(
            username=ppp_user.username,
            ppp_user=ppp_user,
            olt=None,
            pon_port=None,
            onu=None,
            latest_reading=None,
            vlan_id=ppp_user.mikrotik_vlan_id,
            match_source=None,
        )

    onu_res = await lookup_onu_by_mac(session, ppp_user.mac_address)
    if onu_res is None:
        return DbUserOpticalResult(
            username=ppp_user.username,
            ppp_user=ppp_user,
            olt=None,
            pon_port=None,
            onu=None,
            latest_reading=None,
            vlan_id=ppp_user.mikrotik_vlan_id,
            match_source=None,
        )

    normalized_mac = normalize_mac(ppp_user.mac_address)
    binding = (
        await session.execute(
            select(MacBinding)
            .where(MacBinding.learned_mac == normalized_mac)
            .order_by(MacBinding.last_seen_at.desc(), MacBinding.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    resolved_vlan = (
        binding.vlan_id
        if binding is not None and binding.vlan_id is not None
        else ppp_user.mikrotik_vlan_id
    )

    return DbUserOpticalResult(
        username=ppp_user.username,
        ppp_user=ppp_user,
        olt=onu_res.olt,
        pon_port=onu_res.pon_port,
        onu=onu_res.onu,
        latest_reading=onu_res.latest_reading,
        vlan_id=resolved_vlan,
        match_source=onu_res.match_source,
    )


_ZERO_LATENCY_KEYWORDS: tuple[str, ...] = ("ant bogura", "office")


def is_zero_latency_label(label: str | None) -> bool:
    """Return True if an OLT name or Telegram group title qualifies for auto zero-latency."""
    if not label:
        return False
    normalized = re.sub(r"[\s_\-]+", " ", label.strip().lower())
    return any(keyword in normalized for keyword in _ZERO_LATENCY_KEYWORDS)


async def upsert_telegram_group_vlans(
    session: AsyncSession,
    chat_id: int,
    vlan_ids: Sequence[int],
    title: str | None = None,
    *,
    humanizer_enabled: bool | None = None,
) -> TelegramGroup:
    """Authorize or update a Telegram group chat and replace its allowed VLAN list."""
    now = utcnow()
    group = (
        await session.execute(
            select(TelegramGroup)
            .options(selectinload(TelegramGroup.allowed_vlans))
            .where(TelegramGroup.chat_id == chat_id)
            .limit(1)
        )
    ).scalar_one_or_none()

    if group is None:
        resolved_humanizer = (
            humanizer_enabled
            if humanizer_enabled is not None
            else (not is_zero_latency_label(title))
        )
        group = TelegramGroup(
            chat_id=chat_id,
            title=title,
            is_active=True,
            humanizer_enabled=resolved_humanizer,
            created_at=now,
            updated_at=now,
        )
        session.add(group)
        await session.flush()
    else:
        group.is_active = True
        if title is not None:
            group.title = title
            if humanizer_enabled is None and is_zero_latency_label(title):
                group.humanizer_enabled = False
        if humanizer_enabled is not None:
            group.humanizer_enabled = humanizer_enabled
        group.updated_at = now
        await session.execute(
            delete(GroupAllowedVlan).where(GroupAllowedVlan.group_id == group.id)
        )
        await session.flush()

    unique_vlans = sorted({int(v) for v in vlan_ids})
    for vlan_id in unique_vlans:
        session.add(GroupAllowedVlan(group_id=group.id, vlan_id=vlan_id))

    await session.flush()
    await session.refresh(group, attribute_names=["allowed_vlans"])
    return group


async def remove_telegram_group(session: AsyncSession, chat_id: int) -> bool:
    """Remove an authorized Telegram group and its VLAN rules. Returns True if removed."""
    group = (
        await session.execute(
            select(TelegramGroup).where(TelegramGroup.chat_id == chat_id).limit(1)
        )
    ).scalar_one_or_none()
    if group is None:
        return False
    await session.delete(group)
    await session.flush()
    return True


async def get_group_allowed_vlans(session: AsyncSession, chat_id: int) -> set[int] | None:
    """Return allowed VLAN IDs for an active group, or None if unauthorized/inactive."""
    group = (
        await session.execute(
            select(TelegramGroup)
            .options(selectinload(TelegramGroup.allowed_vlans))
            .where(TelegramGroup.chat_id == chat_id, TelegramGroup.is_active.is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    if group is None:
        return None
    return {entry.vlan_id for entry in group.allowed_vlans}


async def get_telegram_group(session: AsyncSession, chat_id: int) -> TelegramGroup | None:
    """Return a TelegramGroup (with allowed_vlans loaded) by chat_id, or None."""
    return (
        await session.execute(
            select(TelegramGroup)
            .options(selectinload(TelegramGroup.allowed_vlans))
            .where(TelegramGroup.chat_id == chat_id)
            .limit(1)
        )
    ).scalar_one_or_none()


async def update_telegram_group(
    session: AsyncSession,
    chat_id: int,
    *,
    title: str | None = None,
    vlan_ids: Sequence[int] | None = None,
    humanizer_enabled: bool | None = None,
    delay_base_seconds: int | None = None,
    delay_max_seconds: int | None = None,
    clear_custom_delays: bool = False,
    is_active: bool | None = None,
) -> TelegramGroup | None:
    """Edit fields on an existing TelegramGroup. Returns None if not found."""
    group = await get_telegram_group(session, chat_id)
    if group is None:
        return None
    if title is not None:
        group.title = title
    if humanizer_enabled is not None:
        group.humanizer_enabled = humanizer_enabled
    if clear_custom_delays:
        group.delay_base_seconds = None
        group.delay_max_seconds = None
    if delay_base_seconds is not None:
        group.delay_base_seconds = delay_base_seconds
    if delay_max_seconds is not None:
        group.delay_max_seconds = delay_max_seconds
    if is_active is not None:
        group.is_active = is_active
    if vlan_ids is not None:
        await session.execute(
            delete(GroupAllowedVlan).where(GroupAllowedVlan.group_id == group.id)
        )
        await session.flush()
        for vid in sorted({int(v) for v in vlan_ids}):
            session.add(GroupAllowedVlan(group_id=group.id, vlan_id=vid))
    group.updated_at = utcnow()
    await session.flush()
    await session.refresh(group, attribute_names=["allowed_vlans"])
    return group


async def list_telegram_groups(session: AsyncSession) -> list[TelegramGroup]:
    """Return all Telegram groups with their allowed VLANs."""
    res = await session.execute(
        select(TelegramGroup)
        .options(selectinload(TelegramGroup.allowed_vlans))
        .order_by(TelegramGroup.id.asc())
    )
    return list(res.scalars().all())


async def _find_by_name_or_id(
    session: AsyncSession,
    model: type[OLT | MikrotikRouter],
    name_or_id: str | int,
) -> OLT | MikrotikRouter | None:
    """Resolve an OLT or MikrotikRouter by integer ID or name."""
    if isinstance(name_or_id, int):
        return await session.get(model, name_or_id)

    cleaned = name_or_id.strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        by_id = await session.get(model, int(cleaned))
        if by_id is not None:
            return by_id
    return (
        await session.execute(select(model).where(model.name == cleaned).limit(1))
    ).scalar_one_or_none()


async def upsert_olt(
    session: AsyncSession,
    *,
    name: str,
    brand: str,
    host: str,
    snmp_port: int = 161,
    snmp_community: str = "public",
    is_active: bool = True,
    humanizer_enabled: bool | None = None,
) -> OLT:
    """Create or update an OLT keyed by name or (host, snmp_port)."""
    clean_name = name.strip()
    clean_host = host.strip()
    clean_brand = brand.strip().lower()
    technology = "gpon" if "gpon" in clean_brand else "epon"

    olt = (
        await session.execute(select(OLT).where(OLT.name == clean_name).limit(1))
    ).scalar_one_or_none()
    if olt is None:
        olt = (
            await session.execute(
                select(OLT)
                .where(OLT.host == clean_host, OLT.snmp_port == snmp_port)
                .limit(1)
            )
        ).scalar_one_or_none()

    if olt is None:
        resolved_humanizer = (
            humanizer_enabled
            if humanizer_enabled is not None
            else (not is_zero_latency_label(clean_name))
        )
        olt = OLT(
            name=clean_name,
            brand=clean_brand,
            technology=technology,
            host=clean_host,
            snmp_port=snmp_port,
            snmp_community_ro=snmp_community,
            is_active=is_active,
            humanizer_enabled=resolved_humanizer,
        )
        session.add(olt)
    else:
        olt.name = clean_name
        olt.brand = clean_brand
        olt.technology = technology
        olt.host = clean_host
        olt.snmp_port = snmp_port
        olt.snmp_community_ro = snmp_community
        olt.is_active = is_active
        if humanizer_enabled is not None:
            olt.humanizer_enabled = humanizer_enabled
        elif is_zero_latency_label(clean_name):
            olt.humanizer_enabled = False

    await session.flush()
    return olt


async def update_olt(
    session: AsyncSession,
    name_or_id: str | int,
    *,
    name: str | None = None,
    brand: str | None = None,
    host: str | None = None,
    snmp_port: int | None = None,
    snmp_community: str | None = None,
    web_port: int | None = None,
    web_use_https: bool | None = None,
    web_username: str | None = None,
    web_password: str | None = None,
    humanizer_enabled: bool | None = None,
    is_active: bool | None = None,
) -> OLT | None:
    """Edit fields on an existing OLT by name or ID. Returns None if not found."""
    olt = await _find_by_name_or_id(session, OLT, name_or_id)
    if olt is None:
        return None
    if name is not None:
        olt.name = name.strip()
    if brand is not None:
        clean_brand = brand.strip().lower()
        olt.brand = clean_brand
        olt.technology = "gpon" if "gpon" in clean_brand else "epon"
    if host is not None:
        olt.host = host.strip()
    if snmp_port is not None:
        olt.snmp_port = snmp_port
    if snmp_community is not None:
        olt.snmp_community_ro = snmp_community
    if web_port is not None:
        olt.web_port = web_port
    if web_use_https is not None:
        olt.web_use_https = web_use_https
    if web_username is not None:
        olt.web_username = web_username.strip()
    if web_password is not None:
        olt.web_password_enc = web_password
    if humanizer_enabled is not None:
        olt.humanizer_enabled = humanizer_enabled
    if is_active is not None:
        olt.is_active = is_active
    await session.flush()
    return olt


async def remove_olt(session: AsyncSession, name_or_id: str | int) -> bool:
    """Delete an OLT by name or ID. Returns True if removed."""
    olt = await _find_by_name_or_id(session, OLT, name_or_id)
    if olt is None:
        return False
    await session.delete(olt)
    await session.flush()
    return True


async def list_olts(session: AsyncSession, *, active_only: bool = False) -> list[OLT]:
    """Return all registered OLTs ordered by ID."""
    stmt = select(OLT).order_by(OLT.id.asc())
    if active_only:
        stmt = stmt.where(OLT.is_active.is_(True))
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def upsert_mikrotik_router(
    session: AsyncSession,
    *,
    name: str,
    host: str,
    port: int = 8728,
    username: str,
    password: str,
    use_ssl: bool = False,
    is_active: bool = True,
) -> MikrotikRouter:
    """Create or update a MikroTik router keyed by name."""
    clean_name = name.strip()
    clean_host = host.strip()
    router = (
        await session.execute(
            select(MikrotikRouter).where(MikrotikRouter.name == clean_name).limit(1)
        )
    ).scalar_one_or_none()

    if router is None:
        router = MikrotikRouter(
            name=clean_name,
            host=clean_host,
            api_port=port,
            username=username,
            password_enc=password,
            use_ssl=use_ssl,
            is_active=is_active,
        )
        session.add(router)
    else:
        router.host = clean_host
        router.api_port = port
        router.username = username
        router.password_enc = password
        router.use_ssl = use_ssl
        router.is_active = is_active

    await session.flush()
    return router


async def update_mikrotik_router(
    session: AsyncSession,
    name_or_id: str | int,
    *,
    name: str | None = None,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
    use_ssl: bool | None = None,
    is_active: bool | None = None,
) -> MikrotikRouter | None:
    """Edit fields on an existing MikrotikRouter by name or ID. Returns None if not found."""
    router = await _find_by_name_or_id(session, MikrotikRouter, name_or_id)
    if router is None:
        return None
    if name is not None:
        router.name = name.strip()
    if host is not None:
        router.host = host.strip()
    if port is not None:
        router.api_port = port
    if username is not None:
        router.username = username.strip()
    if password is not None:
        router.password_enc = password
    if use_ssl is not None:
        router.use_ssl = use_ssl
    if is_active is not None:
        router.is_active = is_active
    await session.flush()
    return router


async def remove_mikrotik_router(session: AsyncSession, name_or_id: str | int) -> bool:
    """Delete a MikroTik router by name or ID. Returns True if removed."""
    router = await _find_by_name_or_id(session, MikrotikRouter, name_or_id)
    if router is None:
        return False
    await session.delete(router)
    await session.flush()
    return True


async def list_mikrotik_routers(
    session: AsyncSession,
    *,
    active_only: bool = False,
) -> list[MikrotikRouter]:
    """Return registered MikroTik routers ordered by ID."""
    stmt = select(MikrotikRouter).order_by(MikrotikRouter.id.asc())
    if active_only:
        stmt = stmt.where(MikrotikRouter.is_active.is_(True))
    res = await session.execute(stmt)
    return list(res.scalars().all())


_CDATA_ONU_PON_RE = re.compile(r"(?i)\bepon\s+\d+/\d+/(\d+)\b")


def _resolve_report_pon_number(
    brand: str,
    raw_pon_index: int,
    onu_name: str | None = None,
) -> int:
    """Convert vendor-encoded ``Onu.pon_index`` into a human-friendly 1-based PON number.

    C-Data FD1104/FD1204 EPON encodes PON 1..4 in the upper nibble of byte 2 of
    ``EponDeviceIndex`` (``0, 16, 32, 48``) while naming ONUs ``epon 0/1/<pon> onu <n>``.
    """
    if brand == "cdata_epon":
        if onu_name:
            m = _CDATA_ONU_PON_RE.search(onu_name)
            if m:
                return int(m.group(1))
        if raw_pon_index == 0 or (raw_pon_index >= 16 and raw_pon_index % 16 == 0):
            return (raw_pon_index >> 4) + 1
    return raw_pon_index


async def get_olt_pon_report_data(
    session: AsyncSession,
    olt_name_or_id: str | int,
    *,
    pon_index: int | None = None,
) -> OltReportData | None:
    """Load all ONUs, matched PPPoE usernames, and latest optical readings for an OLT/PON."""
    olt = await _find_by_name_or_id(session, OLT, olt_name_or_id)
    if olt is None:
        return None

    all_onus = (
        await session.execute(
            select(Onu)
            .where(Onu.olt_id == olt.id)
            .order_by(Onu.pon_index.asc(), Onu.onu_num.asc())
        )
    ).scalars().all()

    onu_with_pon = [
        (_resolve_report_pon_number(olt.brand, o.pon_index, o.name), o)
        for o in all_onus
    ]
    onu_with_pon.sort(key=lambda pair: (pair[0], pair[1].onu_num))

    available_pons = sorted({display_pon for display_pon, _ in onu_with_pon})
    target_pairs = (
        [(dp, o) for dp, o in onu_with_pon if dp == pon_index]
        if pon_index is not None
        else onu_with_pon
    )

    # Map normalized MAC -> PPPoE username (prefer online users when duplicate MAC exists)
    ppp_rows = (await session.execute(select(PppUser))).scalars().all()
    mac_to_ppp: dict[str, tuple[str, bool]] = {}
    for pu in ppp_rows:
        if not pu.mac_address:
            continue
        mac = pu.mac_address.lower()
        existing = mac_to_ppp.get(mac)
        if existing is None or (pu.online and not existing[1]):
            mac_to_ppp[mac] = (pu.username, pu.online)

    # Map onu_id -> matched PPPoE username via MacBinding
    bindings = (
        await session.execute(select(MacBinding).where(MacBinding.olt_id == olt.id))
    ).scalars().all()
    onu_id_to_ppp: dict[int, str] = {}
    for binding in bindings:
        if binding.onu_id is None:
            continue
        match = mac_to_ppp.get(binding.learned_mac.lower())
        if match is not None:
            onu_id_to_ppp.setdefault(binding.onu_id, match[0])

    # Load latest optical reading per ONU
    onu_ids = [o.id for _, o in target_pairs]
    latest_by_onu: dict[int, OpticalReading] = {}
    if onu_ids:
        readings = (
            await session.execute(
                select(OpticalReading)
                .where(OpticalReading.onu_id.in_(onu_ids))
                .order_by(OpticalReading.recorded_at.desc(), OpticalReading.id.desc())
            )
        ).scalars().all()
        for rd in readings:
            if rd.onu_id not in latest_by_onu:
                latest_by_onu[rd.onu_id] = rd

    rows_by_pon: dict[int, list[PonOnuReportRow]] = {}
    for display_pon, onu in target_pairs:
        pppoe_user = onu_id_to_ppp.get(onu.id)
        if pppoe_user is None and onu.onu_mac:
            m = mac_to_ppp.get(onu.onu_mac.lower())
            if m is not None:
                pppoe_user = m[0]

        reading = latest_by_onu.get(onu.id)
        row = PonOnuReportRow(
            pon_index=display_pon,
            onu_num=onu.onu_num,
            onu_mac=onu.onu_mac or "",
            onu_name=onu.name,
            pppoe_username=pppoe_user,
            oper_status=onu.oper_status or "unknown",
            distance_m=onu.distance_m,
            rx_power_dbm=reading.rx_power_dbm if reading is not None else None,
            tx_power_dbm=reading.tx_power_dbm if reading is not None else None,
            temperature_c=reading.temperature_c if reading is not None else None,
            last_reading_at=reading.recorded_at if reading is not None else None,
        )
        rows_by_pon.setdefault(display_pon, []).append(row)

    return OltReportData(
        olt_id=olt.id,
        olt_name=olt.name,
        brand=olt.brand,
        host=olt.host,
        last_sync_at=olt.last_sync_at,
        pon_filter=pon_index,
        available_pons=available_pons,
        rows_by_pon=rows_by_pon,
    )
