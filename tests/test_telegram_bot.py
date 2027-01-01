"""Comprehensive tests for Telegram parser, formatter, handlers, VLAN RBAC, and bot builder."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram.error import TimedOut

from olt_auto.db.models import OLT, Base
from olt_auto.db.repository import (
    list_olts,
    upsert_full_scrape,
    upsert_ppp_users,
    upsert_telegram_group_vlans,
)
from olt_auto.drivers.base import MacBindingRecord, OnuRecord, PonPortRecord
from olt_auto.mikrotik.client import PPPSessionInfo
from olt_auto.services.lookup_service import DbUserLookupResult, LookupService
from olt_auto.services.sync_service import FullSyncReport, OltSyncResult, SyncService
from olt_auto.telegram.bot import build_telegram_app, send_sync_report_to_admin
from olt_auto.telegram.formatter import (
    format_bulk_results,
    format_groups_list,
    format_lookup_result,
    format_lookup_results,
    format_mikrotiks_list,
    format_olts_list,
    format_optical_card,
    format_status_report,
    format_sync_report,
    signal_badge,
    split_telegram_message,
)
from olt_auto.telegram.handlers import TelegramBotHandlers, compute_group_delay_seconds
from olt_auto.telegram.parser import (
    parse_add_mikrotik_args,
    parse_add_olt_args,
    parse_allow_group_args,
    parse_command_query,
    parse_lookup_message,
    parse_name_or_id_args,
    parse_natural_query,
    parse_remove_group_args,
)
from olt_auto.telegram.probe import OltProbeResult, format_timeticks

ADMIN_CHAT_ID = 999000111
GROUP_A_CHAT_ID = -100111222333
GROUP_UNAUTH_CHAT_ID = -100999888777


def _make_update(chat_id: int, text: str) -> tuple[SimpleNamespace, list[tuple[str, dict]]]:
    """Create a lightweight fake Telegram Update capturing reply_text calls."""
    replies: list[tuple[str, dict]] = []

    async def _reply_text(msg: str, **kwargs: object) -> None:
        replies.append((msg, kwargs))

    message = SimpleNamespace(text=text, reply_text=_reply_text)
    chat = SimpleNamespace(id=chat_id)
    update = SimpleNamespace(effective_chat=chat, effective_message=message)
    return update, replies


def _make_context(
    args: list[str] | None = None,
    bot_data: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(args=args or [], bot_data=bot_data if bot_data is not None else {})


def _make_callback_update(
    chat_id: int,
    data: str,
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """Create a lightweight fake Telegram CallbackQuery Update."""
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=chat_id)
    update = SimpleNamespace(effective_chat=chat, callback_query=query, effective_message=None)
    return update, query


@pytest.fixture
async def db_env() -> AsyncIterator[tuple[object, LookupService]]:
    """Create an isolated in-memory SQLite DB seeded with 2 VLANs, 1 OLT, 2 ONUs, 2 PPPoE users."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    @asynccontextmanager
    async def session_scope() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    recorded_at = datetime(2026, 12, 26, 7, 0, 0, tzinfo=UTC)

    async with session_scope() as session:
        olt = OLT(
            name="vsol-epon-01",
            brand="vsol",
            technology="epon",
            host="10.0.0.10",
            snmp_port=161,
            snmp_community_ro="public",
            is_active=True,
        )
        session.add(olt)
        await session.flush()

        await upsert_full_scrape(
            session,
            olt.id,
            pon_ports=[
                PonPortRecord(
                    card_index=0,
                    port_index=1,
                    port_name="EPON0/1",
                    port_type="ge-epon",
                    admin_status="up",
                    oper_status="up",
                )
            ],
            onus=[
                OnuRecord(
                    device_index=101,
                    card_index=0,
                    pon_index=1,
                    onu_num=76,
                    onu_mac="aa:bb:cc:dd:ee:01",
                    oper_status="up",
                    distance_m=1450,
                    rx_power_dbm=-19.55,
                    tx_power_dbm=2.10,
                    olt_rx_power_dbm=-21.30,
                    bias_ma=15.0,
                    voltage_mv=3330.0,
                    temperature_c=47.0,
                ),
                OnuRecord(
                    device_index=102,
                    card_index=0,
                    pon_index=1,
                    onu_num=77,
                    onu_mac="aa:bb:cc:dd:ee:02",
                    oper_status="up",
                    distance_m=2300,
                    rx_power_dbm=-26.40,
                    tx_power_dbm=1.95,
                    bias_ma=14.2,
                    voltage_mv=3310.0,
                    temperature_c=44.5,
                ),
            ],
            mac_bindings=[
                MacBindingRecord(
                    device_index=101,
                    learned_mac="11:22:33:44:55:01",
                    vlan_id=101,
                    source="mac_addr_table",
                ),
                MacBindingRecord(
                    device_index=102,
                    learned_mac="11:22:33:44:55:02",
                    vlan_id=202,
                    source="mac_addr_table",
                ),
            ],
            recorded_at=recorded_at,
        )

    await upsert_ppp_users(
        session,
        [
            PPPSessionInfo(
                username="SHAFIQUL-KD",
                mac_address="11:22:33:44:55:01",
                ip_address="100.64.1.10",
                online=True,
                vlan_id=101,
                interface_name="vlan101",
            ),
            PPPSessionInfo(
                username="AZIZUL-KS",
                mac_address="11:22:33:44:55:02",
                ip_address="100.64.2.20",
                online=True,
                vlan_id=202,
                interface_name="vlan202",
            ),
            PPPSessionInfo(
                username="AHSHAN-KND",
                mac_address="11:22:33:44:55:03",
                ip_address="100.64.1.30",
                online=False,
                vlan_id=101,
                interface_name="vlan101",
            ),
        ],
        synced_at=recorded_at,
    )

    await upsert_telegram_group_vlans(
        session,
        GROUP_A_CHAT_ID,
        [101],
        title="Zone A Support",
    )

    fake_mt_users = [
        PPPSessionInfo(
            username="SHAFIQUL-KD",
            mac_address="11:22:33:44:55:01",
            ip_address="100.64.1.10",
            online=True,
            vlan_id=101,
            interface_name="vlan101",
        ),
        PPPSessionInfo(
            username="AZIZUL-KS",
            mac_address="11:22:33:44:55:02",
            ip_address="100.64.2.20",
            online=True,
            vlan_id=202,
            interface_name="vlan202",
        ),
        PPPSessionInfo(
            username="AHSHAN-KND",
            mac_address="11:22:33:44:55:03",
            ip_address="100.64.1.30",
            online=False,
            vlan_id=101,
            interface_name="vlan101",
        ),
    ]

    def _fake_mt_factory(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(afetch_all_pppoe_users=AsyncMock(return_value=fake_mt_users))

    lookup_service = LookupService(
        session_factory=session_scope,
        mikrotik_factory=_fake_mt_factory,
    )
    yield session_scope, lookup_service
    await engine.dispose()


# ---------------------------------------------------------------------------
# Parser Tests
# ---------------------------------------------------------------------------


def test_parse_command_query_single_and_bulk() -> None:
    single = parse_command_query("/power SHAFIQUL-KD")
    assert single.is_query is True
    assert single.source == "command"
    assert single.usernames == ["SHAFIQUL-KD"]
    assert single.truncated is False

    bulk = parse_command_query("/laser@MyOltBot SHAFIQUL-KD, AZIZUL-KS\nRAHIM-01; shafiqul-kd")
    assert bulk.is_query is True
    assert bulk.usernames == ["SHAFIQUL-KD", "AZIZUL-KS", "RAHIM-01"]
    assert bulk.total_requested == 3

    empty = parse_command_query("/onu")
    assert empty.is_query is True
    assert empty.usernames == []

    unrelated = parse_command_query("/sync")
    assert unrelated.is_query is False


def test_parse_command_query_respects_bulk_cap() -> None:
    users = " ".join(f"USER-{i}" for i in range(1, 10))
    parsed = parse_command_query(f"/power {users}", max_users=4)
    assert parsed.is_query is True
    assert parsed.usernames == ["USER-1", "USER-2", "USER-3", "USER-4"]
    assert parsed.truncated is True
    assert parsed.total_requested == 9


def test_parse_natural_query_variants() -> None:
    q1 = parse_natural_query("SHAFIQUL-KD laser")
    assert q1.is_query is True
    assert q1.source == "natural"
    assert q1.usernames == ["SHAFIQUL-KD"]

    q2 = parse_natural_query("laser SHAFIQUL-KD, AZIZUL-KS")
    assert q2.is_query is True
    assert q2.usernames == ["SHAFIQUL-KD", "AZIZUL-KS"]

    q3 = parse_natural_query("please check optical power:\n1. SHAFIQUL-KD\n2. AZIZUL-KS")
    assert q3.is_query is True
    assert q3.usernames == ["SHAFIQUL-KD", "AZIZUL-KS"]

    assert parse_natural_query("hello good morning everyone").is_query is False
    assert parse_natural_query("laser power").is_query is False
    assert parse_lookup_message("/laser USER-A").usernames == ["USER-A"]


def test_parse_allow_and_remove_group_args() -> None:
    parsed = parse_allow_group_args(["-100123456", "101,102,101", "Zone", "North"])
    assert parsed.chat_id == -100123456
    assert parsed.vlan_ids == [101, 102]
    assert parsed.title == "Zone North"

    with pytest.raises(ValueError, match="Usage"):
        parse_allow_group_args(["-100123456"])
    with pytest.raises(ValueError, match="out of valid range"):
        parse_allow_group_args(["-100123456", "5000"])

    assert parse_remove_group_args(["-100123456"]) == -100123456
    with pytest.raises(ValueError, match="Usage"):
        parse_remove_group_args([])


# ---------------------------------------------------------------------------
# Formatter Tests
# ---------------------------------------------------------------------------


def test_signal_badge_thresholds() -> None:
    assert signal_badge(-19.55, "up") == ("🟢", "Good")
    assert signal_badge(-25.0, "up") == ("🟢", "Good")
    assert signal_badge(-26.5, "up") == ("🟡", "Warning")
    assert signal_badge(-28.0, "up") == ("🟡", "Warning")
    assert signal_badge(-28.01, "up") == ("🔴", "Critical")
    assert signal_badge(-19.55, "down") == ("⚫", "Offline")
    assert signal_badge(None, "up") == ("⚫", "Offline")


def test_formatter_html_escaping_and_non_leakage() -> None:
    card = format_optical_card(
        {
            "username": "USER<1>&A",
            "olt_name": "OLT<Main>",
            "pon_port_name": "EPON0/1",
            "onu_num": 12,
            "vlan_id": 101,
            "onu_mac": "aa:bb:cc:dd:ee:01",
            "oper_status": "up",
            "rx_power_dbm": -19.55,
            "tx_power_dbm": 2.1,
            "temperature_c": 47.0,
            "voltage_mv": 3330.0,
            "bias_ma": 15.0,
            "distance_m": 1450,
            "recorded_at": datetime(2026, 12, 26, 7, 0, tzinfo=UTC),
        }
    )
    assert "USER&lt;1&gt;&amp;A" in card
    assert "OLT&lt;Main&gt;" in card
    assert "🟢" in card
    assert "-19.55 dBm" in card
    assert "2.10 dBm" in card
    assert "47.0 °C" in card
    assert "3.33 V" in card
    assert "15.0 mA" in card
    assert "1450 m (1.45 km)" in card
    assert "2026-12-26 07:00:00 UTC" in card

    denied = format_lookup_result(
        DbUserLookupResult(username="AZIZUL-KS", status="unauthorized_vlan")
    )
    assert denied == "❓ <b>AZIZUL-KS</b>: User not found"
    assert "Unauthorized" not in denied
    assert "dBm" not in denied

    missing = format_lookup_result(DbUserLookupResult(username="GHOST-1", status="not_found"))
    assert missing == "❓ <b>GHOST-1</b>: User not found"

    offline = format_lookup_result(DbUserLookupResult(username="AHSHAN-KND", status="offline"))
    assert offline == "⚫ <b>AHSHAN-KND</b>: User offline"


def test_format_bulk_and_sync_and_split() -> None:
    items = [
        DbUserLookupResult(username="U1", status="not_found"),
        DbUserLookupResult(username="U2", status="unauthorized_vlan"),
        DbUserLookupResult(username="U3", status="offline"),
    ]
    bulk = format_lookup_results(items, truncated=True, total_requested=5, max_users=3)
    assert "📋 <b>ONU Signal Level (dBm) Update</b>" in bulk
    assert "❓ <b>U1</b>: User not found" in bulk
    assert "❓ <b>U2</b>: User not found" in bulk
    assert "⚫ <b>U3</b>: User offline" in bulk
    assert "Showing first 3 of 5" in bulk
    assert format_bulk_results(items) == format_lookup_results(items)

    report = FullSyncReport(
        total_ppp_users=120,
        online_ppp_users=110,
        olt_results=[
            OltSyncResult(
                olt_id=1,
                olt_name="vsol-01",
                sync_log_id=1,
                status="success",
                ports_synced=4,
                onus_synced=115,
                macs_synced=200,
            )
        ],
        duration_s=12.34,
        errors=[],
    )
    sync_msg = format_sync_report(report)
    assert "120" in sync_msg
    assert "110" in sync_msg
    assert "vsol-01" in sync_msg

    status_msg = format_status_report(
        total_ppp_users=10,
        online_ppp_users=8,
        total_olts=2,
        active_olts=2,
        total_onus=50,
        authorized_groups=3,
    )
    assert "Authorized Groups" in status_msg
    assert format_groups_list([]) == "📋 <b>Authorized Groups</b>\nNo authorized groups configured."
    assert format_olts_list([]) == "🖥️ <b>Configured OLTs</b>\nNo OLTs found in database."

    chunks = split_telegram_message("A" * 50 + "\n\n" + "B" * 50, limit=60)
    assert len(chunks) == 2


# ---------------------------------------------------------------------------
# Handler & VLAN RBAC & Admin Auth Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_commands_auth_and_group_management(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    # Non-admin blocked from /allow_group, /groups, /sync, /status, /olts
    for fn, args in [
        (handlers.handle_allow_group, ["-100555", "105", "Rogue"]),
        (handlers.handle_remove_group, ["-100111222333"]),
        (handlers.handle_groups, []),
        (handlers.handle_sync, []),
        (handlers.handle_status, []),
        (handlers.handle_olts, []),
    ]:
        upd, replies = _make_update(GROUP_A_CHAT_ID, "/admin_cmd")
        await fn(upd, _make_context(args))
        assert len(replies) == 1
        assert "Unauthorized" in replies[0][0]

    # Admin can add a new group, list groups, check /status and /olts, and remove group
    upd, replies = _make_update(ADMIN_CHAT_ID, "/allow_group -100555 202,203 Zone B")
    await handlers.handle_allow_group(upd, _make_context(["-100555", "202,203", "Zone", "B"]))
    assert "Group Authorized" in replies[0][0]
    assert "202, 203" in replies[0][0]

    upd, replies = _make_update(ADMIN_CHAT_ID, "/groups")
    await handlers.handle_groups(upd, _make_context())
    assert "Zone A Support" in replies[0][0]
    assert "Zone B" in replies[0][0]

    upd, replies = _make_update(ADMIN_CHAT_ID, "/status")
    await handlers.handle_status(upd, _make_context())
    assert "PPPoE Users" in replies[0][0]
    assert "<code>3</code>" in replies[0][0]

    upd, replies = _make_update(ADMIN_CHAT_ID, "/olts")
    await handlers.handle_olts(upd, _make_context())
    assert "vsol-epon-01" in replies[0][0]

    upd, replies = _make_update(ADMIN_CHAT_ID, "/remove_group -100555")
    await handlers.handle_remove_group(upd, _make_context(["-100555"]))
    assert "Removed authorization" in replies[0][0]


@pytest.mark.asyncio
async def test_group_vlan_rbac_allow_deny_bulk_and_admin_bypass(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
        group_delay_enabled=False,
    )

    # 1. Group A (VLAN 101) asks for VLAN 101 user -> compact signal line
    upd, replies = _make_update(GROUP_A_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd, _make_context(["SHAFIQUL-KD"]))
    assert len(replies) == 1
    assert "📋 <b>ONU Signal Level (dBm) Update</b>" in replies[0][0]
    assert "🟢 <b>SHAFIQUL-KD</b>: Rx: -19.55 (dBm), Tx: 2.10 (dBm), Temp 47.0 °C" in replies[0][0]

    # 2. Group A (VLAN 101) asks for VLAN 202 user -> silent "User not found", NO optical leakage
    upd, replies = _make_update(GROUP_A_CHAT_ID, "/laser AZIZUL-KS")
    await handlers.handle_lookup_command(upd, _make_context(["AZIZUL-KS"]))
    assert len(replies) == 1
    assert "❓ <b>AZIZUL-KS</b>: User not found" in replies[0][0]
    assert "Unauthorized" not in replies[0][0]
    assert "-26.40" not in replies[0][0]
    assert "aa:bb:cc:dd:ee:02" not in replies[0][0]

    # 3. Bulk natural-text query in Group A: 1 allowed + 1 offline + 1 unauthorized + 1 missing
    upd, replies = _make_update(
        GROUP_A_CHAT_ID,
        "laser SHAFIQUL-KD, AHSHAN-KND, AZIZUL-KS, NO-SUCH-USER",
    )
    await handlers.handle_natural_text(upd, _make_context())
    assert len(replies) == 1
    body = replies[0][0]
    assert "🟢 <b>SHAFIQUL-KD</b>: Rx: -19.55 (dBm), Tx: 2.10 (dBm), Temp 47.0 °C" in body
    assert "⚫ <b>AHSHAN-KND</b>: User offline" in body
    assert "❓ <b>AZIZUL-KS</b>: User not found" in body
    assert "❓ <b>NO-SUCH-USER</b>: User not found" in body
    assert "-26.40" not in body

    # 4. Unauthorized group: natural text ignored silently, slash command rejected
    upd_nat, replies_nat = _make_update(GROUP_UNAUTH_CHAT_ID, "SHAFIQUL-KD laser")
    await handlers.handle_natural_text(upd_nat, _make_context())
    assert replies_nat == []

    upd_cmd, replies_cmd = _make_update(GROUP_UNAUTH_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_cmd, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_cmd) == 1
    assert "not authorized" in replies_cmd[0][0].lower()

    # 5. Admin bypasses VLAN restriction and sees BOTH VLAN 101 and VLAN 202
    upd_adm, replies_adm = _make_update(ADMIN_CHAT_ID, "/power SHAFIQUL-KD AZIZUL-KS")
    await handlers.handle_lookup_command(upd_adm, _make_context(["SHAFIQUL-KD", "AZIZUL-KS"]))
    assert len(replies_adm) == 1
    assert "🟢 <b>SHAFIQUL-KD</b>: Rx: -19.55 (dBm), Tx: 2.10 (dBm), Temp 47.0 °C" in replies_adm[0][0]
    assert "🟡 <b>AZIZUL-KS</b>: Rx: -26.40 (dBm), Tx: 1.95 (dBm), Temp 44.5 °C" in replies_adm[0][0]


@pytest.mark.asyncio
async def test_admin_sync_command_and_scheduled_notification(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    fake_report = FullSyncReport(
        total_ppp_users=50,
        online_ppp_users=45,
        olt_results=[
            OltSyncResult(
                olt_id=1,
                olt_name="vsol-epon-01",
                sync_log_id=1,
                status="success",
                ports_synced=4,
                onus_synced=48,
                macs_synced=90,
            )
        ],
        duration_s=3.5,
        errors=[],
    )
    sync_service = AsyncMock(spec=SyncService)
    sync_service.sync_all_full.return_value = fake_report

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    upd, replies = _make_update(ADMIN_CHAT_ID, "/sync")
    await handlers.handle_sync(upd, _make_context())
    sync_service.sync_all_full.assert_awaited_once_with(trigger_source="telegram_admin")
    assert len(replies) == 2
    assert "Starting full A-to-Z sync" in replies[0][0]
    assert "Full A-to-Z Sync Complete" in replies[1][0]
    assert "vsol-epon-01" in replies[1][0]

    # Test build_telegram_app & send_sync_report_to_admin
    app = build_telegram_app(
        token="123456:TEST_TOKEN_DO_NOT_USE",
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )
    assert "handlers" in app.bot_data
    assert len(app.handlers[0]) >= 9

    fake_bot = AsyncMock()
    await send_sync_report_to_admin(fake_bot, ADMIN_CHAT_ID, fake_report)
    fake_bot.send_message.assert_awaited_once()
    call_kwargs = fake_bot.send_message.call_args.kwargs
    assert call_kwargs["chat_id"] == ADMIN_CHAT_ID
    assert "Full A-to-Z Sync Complete" in call_kwargs["text"]


def test_parse_olt_and_mikrotik_admin_args() -> None:
    olt_default = parse_add_olt_args(["cdata-01", "cdata_epon", "192.168.10.2"])
    assert olt_default.name == "cdata-01"
    assert olt_default.brand == "cdata_epon"
    assert olt_default.host == "192.168.10.2"
    assert olt_default.snmp_port == 161
    assert olt_default.snmp_community == "public"

    olt_custom = parse_add_olt_args(["vsol-02", "VSOL-EPON", "10.0.0.5", "267", "private_ro"])
    assert olt_custom.brand == "vsol_epon"
    assert olt_custom.snmp_port == 267
    assert olt_custom.snmp_community == "private_ro"

    # Friendly brand aliases
    assert parse_add_olt_args(["o1", "c-data", "10.0.0.1"]).brand == "cdata_epon"
    assert parse_add_olt_args(["o2", "CDATA", "10.0.0.2"]).brand == "cdata_epon"
    assert parse_add_olt_args(["o3", "v-sol", "10.0.0.3"]).brand == "vsol_epon"
    assert parse_add_olt_args(["o4", "VSOL", "10.0.0.4"]).brand == "vsol_epon"

    assert format_timeticks(9378450) == "1d 2h 3m 4s"

    with pytest.raises(ValueError, match="Unsupported OLT brand"):
        parse_add_olt_args(["x", "unknown_vendor", "10.0.0.5"])
    with pytest.raises(ValueError, match="Usage"):
        parse_add_olt_args(["x", "vsol_epon"])

    mt = parse_add_mikrotik_args(["core-mt", "10.10.10.1", "8728", "apiuser", "S3cr3t!", "ssl"])
    assert mt.name == "core-mt"
    assert mt.port == 8728
    assert mt.use_ssl is True

    mt_nossl = parse_add_mikrotik_args(["edge-mt", "10.10.10.2", "8728", "apiuser", "pass123"])
    assert mt_nossl.use_ssl is False

    with pytest.raises(ValueError, match="Usage"):
        parse_add_mikrotik_args(["edge-mt", "10.10.10.2", "8728"])
    with pytest.raises(ValueError, match="Invalid ssl flag"):
        parse_add_mikrotik_args(["edge-mt", "10.10.10.2", "8728", "u", "p", "maybe"])

    assert parse_name_or_id_args(["42"], command="remove_olt") == 42
    assert parse_name_or_id_args(["vsol-01"], command="remove_olt") == "vsol-01"
    with pytest.raises(ValueError, match="/remove_mikrotik"):
        parse_name_or_id_args([], command="remove_mikrotik")


@pytest.mark.asyncio
async def test_admin_olt_and_mikrotik_management_commands(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    # Non-admin blocked from all new management commands
    for fn, args in [
        (handlers.handle_add_olt, ["olt-x", "cdata_epon", "10.0.0.99"]),
        (handlers.handle_remove_olt, ["vsol-epon-01"]),
        (handlers.handle_add_mikrotik, ["mt-x", "10.0.0.1", "8728", "admin", "secret"]),
        (handlers.handle_remove_mikrotik, ["mt-x"]),
        (handlers.handle_mikrotiks, []),
    ]:
        upd, replies = _make_update(GROUP_A_CHAT_ID, "/mgmt")
        await fn(upd, _make_context(args))
        assert len(replies) == 1
        assert "Unauthorized" in replies[0][0]

    # Admin /add_olt with SNMP verification + Confirm flow
    bot_data: dict = {
        "olt_probe_fn": AsyncMock(
            return_value=OltProbeResult(
                reachable=True,
                sys_name="CDATA-FD1104S",
                sys_descr="C-Data EPON OLT v2.4",
                uptime_str="12d 4h 15m 30s",
                sys_object_id="1.3.6.1.4.1.34592.1.3",
            )
        )
    }
    upd, replies = _make_update(ADMIN_CHAT_ID, "/add_olt cdata-02 c-data 10.0.0.22 161 ro_comm")
    await handlers.handle_add_olt(
        upd,
        _make_context(["cdata-02", "c-data", "10.0.0.22", "161", "ro_comm"], bot_data=bot_data),
    )
    assert len(replies) == 2
    assert "Verifying SNMP" in replies[0][0]
    preview_text, preview_kwargs = replies[1]
    assert "CDATA-FD1104S" in preview_text
    assert "C-Data EPON OLT v2.4" in preview_text
    assert "12d 4h 15m 30s" in preview_text
    assert "1.3.6.1.4.1.34592.1.3" in preview_text

    # Not saved to DB before clicking confirm
    async with session_scope() as session:
        assert [o.name for o in await list_olts(session)] == ["vsol-epon-01"]

    markup = preview_kwargs["reply_markup"]
    confirm_cb = markup.inline_keyboard[0][0].callback_data
    assert confirm_cb.startswith("olt_confirm:")

    # Non-admin cannot confirm
    unauth_cb_upd, unauth_query = _make_callback_update(GROUP_A_CHAT_ID, confirm_cb)
    await handlers.handle_olt_confirm_callback(unauth_cb_upd, _make_context(bot_data=bot_data))
    unauth_query.answer.assert_awaited_once()
    assert unauth_query.answer.call_args.kwargs.get("show_alert") is True

    # Admin clicks Confirm Add OLT -> persisted in DB
    confirm_upd, confirm_query = _make_callback_update(ADMIN_CHAT_ID, confirm_cb)
    await handlers.handle_olt_confirm_callback(confirm_upd, _make_context(bot_data=bot_data))
    confirm_query.edit_message_text.assert_awaited_once()
    saved_msg = confirm_query.edit_message_text.call_args.args[0]
    assert "OLT Saved" in saved_msg
    assert "cdata-02" in saved_msg
    assert "10.0.0.22:161" in saved_msg

    async with session_scope() as session:
        assert sorted(o.name for o in await list_olts(session)) == ["cdata-02", "vsol-epon-01"]

    # Admin /add_olt -> Cancel flow (not saved)
    upd_cancel, replies_cancel = _make_update(ADMIN_CHAT_ID, "/add_olt cdata-cancel cdata 10.0.0.24")
    await handlers.handle_add_olt(
        upd_cancel,
        _make_context(["cdata-cancel", "cdata", "10.0.0.24"], bot_data=bot_data),
    )
    cancel_cb = replies_cancel[1][1]["reply_markup"].inline_keyboard[0][1].callback_data
    assert cancel_cb.startswith("olt_cancel:")
    cancel_upd, cancel_query = _make_callback_update(ADMIN_CHAT_ID, cancel_cb)
    await handlers.handle_olt_confirm_callback(cancel_upd, _make_context(bot_data=bot_data))
    assert "Cancelled" in cancel_query.edit_message_text.call_args.args[0]
    async with session_scope() as session:
        assert "cdata-cancel" not in [o.name for o in await list_olts(session)]

    # Admin /add_olt -> SNMP probe failure (not saved)
    fail_bot_data: dict = {
        "olt_probe_fn": AsyncMock(
            return_value=OltProbeResult(
                reachable=False,
                error="No SNMP response received before timeout",
            )
        )
    }
    upd_fail, replies_fail = _make_update(ADMIN_CHAT_ID, "/add_olt dead-olt vsol 10.0.0.99")
    await handlers.handle_add_olt(
        upd_fail,
        _make_context(["dead-olt", "vsol", "10.0.0.99"], bot_data=fail_bot_data),
    )
    assert len(replies_fail) == 2
    assert "SNMP Verification Failed" in replies_fail[1][0]
    assert "not</b> saved" in replies_fail[1][0]
    async with session_scope() as session:
        assert "dead-olt" not in [o.name for o in await list_olts(session)]

    upd_bad, replies_bad = _make_update(ADMIN_CHAT_ID, "/add_olt bad-olt fake_brand 10.0.0.23")
    await handlers.handle_add_olt(upd_bad, _make_context(["bad-olt", "fake_brand", "10.0.0.23"]))
    assert "Unsupported OLT brand" in replies_bad[0][0]

    # Admin /remove_olt
    upd_rm, replies_rm = _make_update(ADMIN_CHAT_ID, "/remove_olt cdata-02")
    await handlers.handle_remove_olt(upd_rm, _make_context(["cdata-02"]))
    assert "Removed OLT" in replies_rm[0][0]

    # Admin /add_mikrotik — NEVER echoes password
    secret_pw = "SuperSecretMikroTikPass999!"
    upd_mt, replies_mt = _make_update(
        ADMIN_CHAT_ID,
        f"/add_mikrotik core-router 10.20.30.1 8729 apiadmin {secret_pw} ssl",
    )
    await handlers.handle_add_mikrotik(
        upd_mt,
        _make_context(["core-router", "10.20.30.1", "8729", "apiadmin", secret_pw, "ssl"]),
    )
    assert "MikroTik Router Saved" in replies_mt[0][0]
    assert "core-router" in replies_mt[0][0]
    assert "10.20.30.1:8729" in replies_mt[0][0]
    assert secret_pw not in replies_mt[0][0]

    # Admin /mikrotiks — lists router info and NEVER prints password
    upd_list, replies_list = _make_update(ADMIN_CHAT_ID, "/mikrotiks")
    await handlers.handle_mikrotiks(upd_list, _make_context())
    assert "core-router" in replies_list[0][0]
    assert "10.20.30.1:8729" in replies_list[0][0]
    assert "apiadmin" in replies_list[0][0]
    assert "Yes" in replies_list[0][0]
    assert secret_pw not in replies_list[0][0]

    # Admin /remove_mikrotik
    upd_rm_mt, replies_rm_mt = _make_update(ADMIN_CHAT_ID, "/remove_mikrotik core-router")
    await handlers.handle_remove_mikrotik(upd_rm_mt, _make_context(["core-router"]))
    assert "Removed MikroTik router" in replies_rm_mt[0][0]

    assert "No MikroTik routers found" in format_mikrotiks_list([])

    # Admin /help documents all new Admin commands
    upd_help, replies_help = _make_update(ADMIN_CHAT_ID, "/help")
    await handlers.handle_start_or_help(upd_help, _make_context())
    help_text = replies_help[0][0]
    for cmd in ("/add_olt", "/remove_olt", "/add_mikrotik", "/remove_mikrotik", "/mikrotiks"):
        assert cmd in help_text


@pytest.mark.asyncio
async def test_add_olt_survives_interim_telegram_timeout_and_retries(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)
    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    # First 2 calls fail with TimedOut (exhausting interim notice retry),
    # 3rd fails once on preview card, 4th succeeds on preview card retry!
    calls: list[tuple[str, dict]] = []
    attempt = 0

    async def _flaky_reply(msg: str, **kwargs: object) -> None:
        nonlocal attempt
        attempt += 1
        if attempt in (1, 2, 3):
            raise TimedOut("Simulated Telegram API ReadTimeout")
        calls.append((msg, kwargs))

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=ADMIN_CHAT_ID),
        effective_message=SimpleNamespace(
            text="/add_olt flaky-olt vsol 10.0.0.55",
            reply_text=_flaky_reply,
        ),
    )
    bot_data: dict = {
        "olt_probe_fn": AsyncMock(
            return_value=OltProbeResult(
                reachable=True,
                sys_name="VSOL-FLAKY",
                sys_descr="V1600D",
                uptime_str="1d 0h 0m 0s",
                sys_object_id="1.3.6.1.4.1.37950",
            )
        )
    }

    await handlers.handle_add_olt(
        update,
        _make_context(["flaky-olt", "vsol", "10.0.0.55"], bot_data=bot_data),
    )
    assert len(calls) == 1
    assert "VSOL-FLAKY" in calls[0][0]
    assert "reply_markup" in calls[0][1]


@pytest.mark.asyncio
async def test_concurrent_sync_returns_already_in_progress(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    started = asyncio.Event()
    release = asyncio.Event()
    fake_report = FullSyncReport(
        total_ppp_users=10,
        online_ppp_users=9,
        olt_results=[],
        duration_s=1.2,
        errors=[],
    )

    async def _slow_sync(*, trigger_source: str = "manual") -> FullSyncReport:
        del trigger_source
        started.set()
        await release.wait()
        return fake_report

    sync_service = AsyncMock(spec=SyncService)
    sync_service.sync_all_full.side_effect = _slow_sync

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    upd1, replies1 = _make_update(ADMIN_CHAT_ID, "/sync")
    upd2, replies2 = _make_update(ADMIN_CHAT_ID, "/sync")

    task1 = asyncio.create_task(handlers.handle_sync(upd1, _make_context()))
    await started.wait()

    # Second concurrent /sync should immediately return "already in progress"
    await handlers.handle_sync(upd2, _make_context())
    assert len(replies2) == 1
    assert "already in progress" in replies2[0][0].lower()

    release.set()
    await task1
    assert sync_service.sync_all_full.await_count == 1
    assert len(replies1) == 2
    assert "Full A-to-Z Sync Complete" in replies1[1][0]


@pytest.mark.asyncio
async def test_auto_sync_on_needs_sync_cache_miss(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, _ = db_env
    fake_lookup = AsyncMock(spec=LookupService)
    fresh_data = {
        "username": "NEW-USER-01",
        "oper_status": "up",
        "rx_power_dbm": -22.10,
        "tx_power_dbm": 2.30,
        "temperature_c": 38.2,
    }
    fake_lookup.lookup_bulk_with_active_check.side_effect = [
        [
            DbUserLookupResult(username="NEW-USER-01", status="needs_sync"),
            DbUserLookupResult(username="STILL-MISS", status="needs_sync"),
        ],
        [
            DbUserLookupResult(username="NEW-USER-01", status="ok", vlan_id=101, data=fresh_data),
            DbUserLookupResult(username="STILL-MISS", status="needs_sync"),
        ],
    ]
    sync_service = AsyncMock(spec=SyncService)
    sync_service.sync_all_full.return_value = FullSyncReport(
        total_ppp_users=1,
        online_ppp_users=1,
        olt_results=[],
        duration_s=1.0,
        errors=[],
    )

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=fake_lookup,
        session_factory=session_scope,
        group_delay_enabled=False,
    )

    upd, replies = _make_update(GROUP_A_CHAT_ID, "/power NEW-USER-01 STILL-MISS")
    await handlers.handle_lookup_command(upd, _make_context(["NEW-USER-01", "STILL-MISS"]))

    sync_service.sync_all_full.assert_awaited_once_with(trigger_source="auto_miss")
    assert fake_lookup.lookup_bulk_with_active_check.await_count == 2
    assert len(replies) == 2
    assert "Syncing fresh OLT data" in replies[0][0]
    assert "🟢 <b>NEW-USER-01</b>: Rx: -22.10 (dBm), Tx: 2.30 (dBm), Temp 38.2 °C" in replies[1][0]
    assert "❓ <b>STILL-MISS</b>: User not found" in replies[1][0]


@pytest.mark.asyncio
async def test_admin_menu_command_and_callbacks(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)
    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    # Non-admin blocked from /menu
    upd_unauth, replies_unauth = _make_update(GROUP_A_CHAT_ID, "/menu")
    await handlers.handle_menu(upd_unauth, _make_context())
    assert "Unauthorized" in replies_unauth[0][0]

    # Admin gets /menu quick panel with 5 buttons
    upd, replies = _make_update(ADMIN_CHAT_ID, "/menu")
    await handlers.handle_menu(upd, _make_context())
    assert "Admin Quick Panel" in replies[0][0]
    kb = replies[0][1]["reply_markup"].inline_keyboard
    callbacks = [btn.callback_data for row in kb for btn in row]
    assert set(callbacks) == {
        "menu:sync",
        "menu:status",
        "menu:olts",
        "menu:mikrotiks",
        "menu:groups",
        "menu:delays",
        "menu:report",
        "menu:help",
    }

    # Non-admin blocked on menu callback
    cb_unauth, q_unauth = _make_callback_update(GROUP_A_CHAT_ID, "menu:status")
    await handlers.handle_menu_callback(cb_unauth, _make_context())
    q_unauth.answer.assert_awaited_once()
    assert q_unauth.answer.call_args.kwargs.get("show_alert") is True

    # Admin clicks menu:olts -> replies with OLT list
    cb_replies: list[tuple[str, dict]] = []

    async def _cb_reply(msg: str, **kwargs: object) -> None:
        cb_replies.append((msg, kwargs))

    cb_query = SimpleNamespace(data="menu:olts", answer=AsyncMock())
    cb_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=ADMIN_CHAT_ID),
        callback_query=cb_query,
        effective_message=SimpleNamespace(reply_text=_cb_reply),
    )
    await handlers.handle_menu_callback(cb_upd, _make_context())
    cb_query.answer.assert_awaited_once()
    assert len(cb_replies) == 1
    assert "vsol-epon-01" in cb_replies[0][0]


def test_compute_group_delay_seconds_scaling() -> None:
    d1, eta1 = compute_group_delay_seconds(1, jitter_seconds=0)
    assert d1 == 55.0
    assert eta1 == "~1 minute"

    d2, eta2 = compute_group_delay_seconds(2, jitter_seconds=0)
    assert d2 == 85.0
    assert eta2 == "~1-2 minutes"

    d5, eta5 = compute_group_delay_seconds(5, jitter_seconds=0)
    assert d5 == 175.0
    assert eta5 == "~2-3 minutes"

    d10, eta10 = compute_group_delay_seconds(10, jitter_seconds=0)
    assert d10 == 325.0
    assert eta10 == "~5-6 minutes"

    d20, _ = compute_group_delay_seconds(20, jitter_seconds=0)
    assert d20 == 360.0

    # With jitter enabled, stays within [base-jitter, base+jitter] and >= 5.0
    dj, _ = compute_group_delay_seconds(1, base_seconds=55, jitter_seconds=10)
    assert 45.0 <= dj <= 65.0


@pytest.mark.asyncio
async def test_group_response_delay_and_admin_instant(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)
    slept: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
        group_delay_enabled=True,
        sleep_fn=_fake_sleep,
    )

    # Group chat -> sends acknowledgment, awaits delay, then sends signal update
    upd_grp, replies_grp = _make_update(GROUP_A_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_grp, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_grp) == 2
    assert any(
        phrase in replies_grp[0][0].lower()
        for phrase in ("checking", "allow", "give us")
    )
    assert "ONU Signal Level (dBm) Update" in replies_grp[1][0]
    assert "SHAFIQUL-KD" in replies_grp[1][0]
    assert len(slept) == 1
    assert slept[0] > 0.0

    # Admin private chat -> instant (no ack, no sleep)
    slept.clear()
    upd_adm, replies_adm = _make_update(ADMIN_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_adm, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_adm) == 1
    assert "ONU Signal Level (dBm) Update" in replies_adm[0][0]
    assert slept == []


@pytest.mark.asyncio
async def test_zero_latency_for_ant_bogura_and_office_and_toggles(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)
    slept: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
        group_delay_enabled=True,
        sleep_fn=_fake_sleep,
    )

    # 1. Group with "ANT Bogura" title auto-defaults to zero-latency (instant)
    bogura_chat = -100999888777
    upd_allow, _ = _make_update(ADMIN_CHAT_ID, f"/allow_group {bogura_chat} 101 ANT Bogura Support")
    await handlers.handle_allow_group(
        upd_allow,
        _make_context([str(bogura_chat), "101", "ANT", "Bogura", "Support"]),
    )

    upd_bg, replies_bg = _make_update(bogura_chat, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_bg, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_bg) == 1
    assert "ONU Signal Level (dBm) Update" in replies_bg[0][0]
    assert slept == []

    # 2. Normal group can be switched to Instant (0s) via /set_group_delay <chat_id> off
    upd_off, replies_off = _make_update(ADMIN_CHAT_ID, f"/set_group_delay {GROUP_A_CHAT_ID} off")
    await handlers.handle_set_group_delay(upd_off, _make_context([str(GROUP_A_CHAT_ID), "off"]))
    assert "Instant" in replies_off[0][0]

    slept.clear()
    upd_grp, replies_grp = _make_update(GROUP_A_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_grp, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_grp) == 1
    assert slept == []

    # 3. Re-enable group humanizer with custom 30s base, then disable at OLT level -> instant!
    upd_on, _ = _make_update(ADMIN_CHAT_ID, f"/set_group_delay {GROUP_A_CHAT_ID} 30 90")
    await handlers.handle_set_group_delay(
        upd_on, _make_context([str(GROUP_A_CHAT_ID), "30", "90"])
    )
    upd_olt_off, replies_olt_off = _make_update(ADMIN_CHAT_ID, "/set_olt_delay vsol-epon-01 off")
    await handlers.handle_set_olt_delay(upd_olt_off, _make_context(["vsol-epon-01", "off"]))
    assert "Instant" in replies_olt_off[0][0]

    slept.clear()
    upd_grp2, replies_grp2 = _make_update(GROUP_A_CHAT_ID, "/power SHAFIQUL-KD")
    await handlers.handle_lookup_command(upd_grp2, _make_context(["SHAFIQUL-KD"]))
    assert len(replies_grp2) == 1
    assert slept == []


@pytest.mark.asyncio
async def test_admin_edit_olt_group_mikrotik_and_delays(
    db_env: tuple[object, LookupService],
) -> None:
    session_scope, lookup_service = db_env
    sync_service = AsyncMock(spec=SyncService)
    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=sync_service,
        lookup_service=lookup_service,
        session_factory=session_scope,
    )

    # /edit_olt
    upd1, rep1 = _make_update(ADMIN_CHAT_ID, "/edit_olt vsol-epon-01 name Office-OLT-1")
    await handlers.handle_edit_olt(upd1, _make_context(["vsol-epon-01", "name", "Office-OLT-1"]))
    assert "OLT Updated" in rep1[0][0]

    # /edit_group
    upd2, rep2 = _make_update(ADMIN_CHAT_ID, f"/edit_group {GROUP_A_CHAT_ID} title Office Group")
    await handlers.handle_edit_group(
        upd2, _make_context([str(GROUP_A_CHAT_ID), "title", "Office", "Group"])
    )
    assert "Group Updated" in rep2[0][0]

    # /add_mikrotik then /edit_mikrotik password (must mask password!)
    upd3, _ = _make_update(ADMIN_CHAT_ID, "/add_mikrotik mt1 10.0.0.1 8728 admin oldpass")
    await handlers.handle_add_mikrotik(
        upd3, _make_context(["mt1", "10.0.0.1", "8728", "admin", "oldpass"])
    )
    upd4, rep4 = _make_update(ADMIN_CHAT_ID, "/edit_mikrotik mt1 password NewSecretPass!")
    await handlers.handle_edit_mikrotik(upd4, _make_context(["mt1", "password", "NewSecretPass!"]))
    assert "MikroTik Updated" in rep4[0][0]
    assert "NewSecretPass!" not in rep4[0][0]
    assert "********" in rep4[0][0]

    # /delays shows both OLT and Group modes
    upd5, rep5 = _make_update(ADMIN_CHAT_ID, "/delays")
    await handlers.handle_delays(upd5, _make_context([]))
    assert "Latency &amp; Humanizer Settings" in rep5[0][0]
    assert "Office-OLT-1" in rep5[0][0]
    assert "Office Group" in rep5[0][0]
