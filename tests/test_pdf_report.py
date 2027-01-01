"""Tests for Admin-only OLT & per-PON PDF report generation and Telegram handlers."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from olt_auto.db.models import OLT
from olt_auto.db.repository import (
    get_olt_pon_report_data,
    upsert_full_scrape,
    upsert_ppp_users,
)
from olt_auto.db.session import create_async_engine_from_url, init_db_async
from olt_auto.drivers.base import MacBindingRecord, OnuRecord, PonPortRecord
from olt_auto.services.lookup_service import LookupService
from olt_auto.services.pdf_report import build_olt_pon_pdf
from olt_auto.services.sync_service import SyncService
from olt_auto.telegram.handlers import TelegramBotHandlers

ADMIN_CHAT_ID = 999001
GROUP_CHAT_ID = -100555666


@pytest.mark.asyncio
async def test_olt_and_pon_pdf_report_generation_and_admin_only_telegram(tmp_path: Path) -> None:
    db_file = tmp_path / "pdf_report_test.db"
    engine = create_async_engine_from_url(f"sqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def session_scope():
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    async with session_scope() as session:
        olt = OLT(
            name="ANT_BOGURA_OF1",
            brand="hsgq_epon",
            technology="epon",
            host="10.0.0.10",
            snmp_port=161,
            snmp_community_ro="public",
        )
        session.add(olt)
        await session.flush()
        olt_id = olt.id

        await upsert_full_scrape(
            session,
            olt_id,
            pon_ports=[
                PonPortRecord(0, 1, "PON1", "ge-epon", "up", "up"),
                PonPortRecord(0, 2, "PON2", "ge-epon", "up", "up"),
            ],
            onus=[
                OnuRecord(
                    device_index=16777473,
                    card_index=0,
                    pon_index=1,
                    onu_num=1,
                    onu_mac="aa:bb:cc:00:01:01",
                    name="1001",
                    oper_status="up",
                    distance_m=320,
                    rx_power_dbm=-18.45,
                    tx_power_dbm=2.15,
                    temperature_c=38.2,
                ),
                OnuRecord(
                    device_index=16777474,
                    card_index=0,
                    pon_index=1,
                    onu_num=2,
                    onu_mac="aa:bb:cc:00:01:02",
                    name="ONU1/2",
                    oper_status="down",
                    distance_m=None,
                    rx_power_dbm=None,
                    tx_power_dbm=None,
                    temperature_c=None,
                ),
                OnuRecord(
                    device_index=16777729,
                    card_index=0,
                    pon_index=2,
                    onu_num=1,
                    onu_mac="aa:bb:cc:00:02:01",
                    name="2001",
                    oper_status="up",
                    distance_m=950,
                    rx_power_dbm=-27.10,
                    tx_power_dbm=1.95,
                    temperature_c=42.5,
                ),
            ],
            mac_bindings=[
                MacBindingRecord(16777473, "11:22:33:44:55:01", vlan_id=200),
                MacBindingRecord(16777729, "11:22:33:44:55:02", vlan_id=200),
            ],
        )
        await upsert_ppp_users(
            session,
            [
                {"username": "1001", "mac_address": "11:22:33:44:55:01", "online": True},
                {"username": "2001", "mac_address": "11:22:33:44:55:02", "online": True},
            ],
        )

    # 1. Repository data check (Full OLT vs single PON)
    async with session_scope() as session:
        full_data = await get_olt_pon_report_data(session, "ANT_BOGURA_OF1")
        pon1_data = await get_olt_pon_report_data(session, "ANT_BOGURA_OF1", pon_index=1)

    assert full_data is not None
    assert full_data.available_pons == [1, 2]
    assert len(full_data.rows_by_pon[1]) == 2
    assert len(full_data.rows_by_pon[2]) == 1
    assert full_data.rows_by_pon[1][0].pppoe_username == "1001"
    assert full_data.rows_by_pon[1][0].rx_power_dbm == -18.45

    assert pon1_data is not None
    assert list(pon1_data.rows_by_pon.keys()) == [1]

    # 2. PDF generation produces valid PDF headers
    full_pdf = build_olt_pon_pdf(full_data)
    pon1_pdf = build_olt_pon_pdf(pon1_data)
    assert full_pdf.startswith(b"%PDF-")
    assert pon1_pdf.startswith(b"%PDF-")
    assert len(full_pdf) > 1000
    assert len(pon1_pdf) > 1000

    # 3. Telegram Admin-only enforcement & document delivery
    handlers = TelegramBotHandlers(
        admin_chat_id=ADMIN_CHAT_ID,
        sync_service=AsyncMock(spec=SyncService),
        lookup_service=LookupService(session_factory=session_scope),
        session_factory=session_scope,
    )

    # Non-admin group is blocked from /report
    grp_replies: list[str] = []
    grp_msg = SimpleNamespace(
        text="/report ANT_BOGURA_OF1 1",
        reply_text=AsyncMock(side_effect=lambda txt, **kw: grp_replies.append(txt)),
        reply_document=AsyncMock(),
    )
    grp_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=GROUP_CHAT_ID),
        effective_message=grp_msg,
        callback_query=None,
    )
    await handlers.handle_report(grp_upd, SimpleNamespace(args=["ANT_BOGURA_OF1", "1"]))
    assert "Unauthorized" in grp_replies[0]
    grp_msg.reply_document.assert_not_awaited()

    # Admin gets PDF document for /report ANT_BOGURA_OF1 1
    adm_docs: list[tuple] = []
    adm_msg = SimpleNamespace(
        text="/report ANT_BOGURA_OF1 1",
        reply_text=AsyncMock(),
        reply_document=AsyncMock(side_effect=lambda **kw: adm_docs.append((kw["document"], kw["caption"]))),
    )
    adm_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=ADMIN_CHAT_ID),
        effective_message=adm_msg,
        callback_query=None,
    )
    await handlers.handle_report(adm_upd, SimpleNamespace(args=["ANT_BOGURA_OF1", "1"]))
    assert len(adm_docs) == 1
    doc_file, caption = adm_docs[0]
    assert doc_file.filename.startswith("ANT_BOGURA_OF1_PON1_")
    assert doc_file.filename.endswith(".pdf")
    assert "PON 1" in caption

    await engine.dispose()


@pytest.mark.asyncio
async def test_cdata_nibble_pon_index_mapping(tmp_path: Path) -> None:
    """C-Data OLTs store PON 1..4 as 0, 16, 32, 48; report data must map them to 1..4."""
    db_file = tmp_path / "cdata_report.db"
    engine = create_async_engine_from_url(f"sqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def session_scope():
        async with session_factory() as s, s.begin():
            yield s

    async with session_scope() as session:
        olt = OLT(
            name="KARIBUL-1",
            brand="cdata_epon",
            technology="epon",
            host="10.0.0.2",
            snmp_port=161,
            snmp_community_ro="public",
        )
        session.add(olt)
        await session.flush()

        await upsert_full_scrape(
            session,
            olt.id,
            pon_ports=[],
            onus=[
                OnuRecord(
                    device_index=21495809,
                    card_index=1,
                    pon_index=0,
                    onu_num=1,
                    onu_mac="6c:68:a4:6f:8d:2c",
                    name="epon 0/1/1 onu 1",
                    oper_status="up",
                    rx_power_dbm=-19.5,
                ),
                OnuRecord(
                    device_index=21499905,
                    card_index=1,
                    pon_index=16,
                    onu_num=1,
                    onu_mac="4c:46:d1:1d:9e:b4",
                    name="epon 0/1/2 onu 1",
                    oper_status="up",
                    rx_power_dbm=-21.0,
                ),
                OnuRecord(
                    device_index=21504001,
                    card_index=1,
                    pon_index=32,
                    onu_num=1,
                    onu_mac="4c:46:d1:1d:cc:a4",
                    name="epon 0/1/3 onu 1",
                    oper_status="up",
                    rx_power_dbm=-22.5,
                ),
                OnuRecord(
                    device_index=21508097,
                    card_index=1,
                    pon_index=48,
                    onu_num=1,
                    onu_mac="b4:64:15:c4:e7:54",
                    name="epon 0/1/4 onu 1",
                    oper_status="up",
                    rx_power_dbm=-23.5,
                ),
            ],
            mac_bindings=[],
        )

    async with session_scope() as session:
        full_data = await get_olt_pon_report_data(session, "KARIBUL-1")
        pon1_data = await get_olt_pon_report_data(session, "KARIBUL-1", pon_index=1)
        pon4_data = await get_olt_pon_report_data(session, "KARIBUL-1", pon_index=4)

    assert full_data is not None
    assert full_data.available_pons == [1, 2, 3, 4]
    assert pon1_data is not None and len(pon1_data.rows_by_pon[1]) == 1
    assert pon4_data is not None and len(pon4_data.rows_by_pon[4]) == 1
    assert build_olt_pon_pdf(pon1_data).startswith(b"%PDF-")

    # Re-sync with PON 4 ONU removed -> stale ONU must be pruned from DB
    async with session_scope() as session:
        await upsert_full_scrape(
            session,
            olt.id,
            pon_ports=[],
            onus=[
                OnuRecord(
                    device_index=21495809,
                    card_index=1,
                    pon_index=0,
                    onu_num=1,
                    onu_mac="6c:68:a4:6f:8d:2c",
                    name="epon 0/1/1 onu 1",
                    oper_status="up",
                    rx_power_dbm=-19.5,
                ),
            ],
            mac_bindings=[],
        )

    async with session_scope() as session:
        after_prune = await get_olt_pon_report_data(session, "KARIBUL-1")

    assert after_prune is not None
    assert after_prune.available_pons == [1]
    assert len(after_prune.rows_by_pon[1]) == 1

    await engine.dispose()
