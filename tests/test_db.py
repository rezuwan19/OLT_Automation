"""Unit tests for SQLAlchemy 2.0 models, sync/async sessions, and repository helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from olt_auto.db import (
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
    create_async_engine_from_url,
    create_sync_engine_from_url,
    create_sync_log,
    finish_sync_log,
    get_group_allowed_vlans,
    init_db_async,
    init_db_sync,
    list_mikrotik_routers,
    list_olts,
    list_telegram_groups,
    lookup_onu_by_mac,
    lookup_user_optical_from_db,
    normalize_mac,
    record_optical_reading,
    remove_mikrotik_router,
    remove_olt,
    remove_telegram_group,
    to_async_url,
    to_sync_url,
    upsert_full_scrape,
    upsert_mikrotik_router,
    upsert_olt,
    upsert_ppp_users,
    upsert_telegram_group_vlans,
)
from olt_auto.drivers.base import MacBindingRecord, OnuRecord, PonPortRecord


def test_url_conversions() -> None:
    assert to_async_url("sqlite:///./olt_auto.db") == "sqlite+aiosqlite:///./olt_auto.db"
    assert to_async_url("sqlite+aiosqlite:///./olt_auto.db") == "sqlite+aiosqlite:///./olt_auto.db"
    assert to_async_url("postgresql://user:pw@host/db") == "postgresql+asyncpg://user:pw@host/db"
    assert to_async_url("postgres://user:pw@host/db") == "postgresql+asyncpg://user:pw@host/db"
    assert to_sync_url("sqlite+aiosqlite:///./olt_auto.db") == "sqlite:///./olt_auto.db"
    assert to_sync_url("postgresql+asyncpg://user:pw@host/db") == "postgresql://user:pw@host/db"


def test_normalize_mac_formats() -> None:
    assert normalize_mac("AA:BB:CC:DD:EE:FF") == "aa:bb:cc:dd:ee:ff"
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == "aa:bb:cc:dd:ee:ff"
    assert normalize_mac("aabb.ccdd.eeff") == "aa:bb:cc:dd:ee:ff"
    assert normalize_mac("  AABBCCDDEEFF ") == "aa:bb:cc:dd:ee:ff"

    with pytest.raises(ValueError):
        normalize_mac("invalid-mac")
    with pytest.raises(ValueError):
        normalize_mac("")


def test_sync_engine_creates_all_tables(tmp_path) -> None:
    db_file = tmp_path / "sync_test.db"
    engine = create_sync_engine_from_url(f"sqlite:///{db_file}")
    init_db_sync(engine)

    tables = set(inspect(engine).get_table_names())
    assert tables == {
        "olts",
        "pon_ports",
        "onus",
        "optical_readings",
        "mac_bindings",
        "sync_logs",
        "mikrotik_routers",
        "ppp_users",
        "telegram_groups",
        "group_allowed_vlans",
    }

    with Session(engine) as session:
        router = MikrotikRouter(
            name="core-mt",
            host="192.168.88.1",
            api_port=8728,
            username="admin",
            password_enc="secret",
        )
        olt = OLT(name="cdata-1", host="10.0.0.2")
        session.add_all([router, olt])
        session.commit()
        assert router.id is not None
        assert olt.id is not None

    engine.dispose()


@pytest.mark.asyncio
async def test_upsert_full_scrape_and_mac_lookup(tmp_path) -> None:
    db_file = tmp_path / "async_test.db"
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    t1 = datetime(2026, 12, 26, 7, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=10)
    t3 = t2 + timedelta(minutes=5)

    async with session_factory() as session:
        olt = OLT(name="cdata-epon-1", brand="cdata", technology="epon", host="10.10.10.2")
        session.add(olt)
        await session.flush()

        ports = [
            PonPortRecord(
                card_index=0,
                port_index=1,
                port_name="EPON0/1",
                port_type="ge-epon",
                admin_status="up",
                oper_status="up",
                max_onu_support=64,
                up_onu_count=2,
                tx_power_dbm=4.5,
                rx_power_dbm=-18.2,
                bias_ma=15.0,
                vcc_mv=3300.0,
            )
        ]
        onus = [
            OnuRecord(
                device_index=16777473,
                card_index=0,
                pon_index=1,
                onu_num=1,
                onu_mac="AA-BB-CC-11-22-33",
                onu_sn="CDATA0001",
                llid_id=10,
                name="cust-1",
                oper_status="up",
                distance_m=420,
                rx_power_dbm=-19.5,
                tx_power_dbm=2.1,
                olt_rx_power_dbm=-21.0,
                bias_ma=12.3,
                voltage_mv=3280.0,
                temperature_c=41.5,
            ),
            OnuRecord(
                device_index=16777474,
                card_index=0,
                pon_index=1,
                onu_num=2,
                onu_mac="aa:bb:cc:11:22:44",
                onu_sn="CDATA0002",
                oper_status="down",
            ),
        ]
        bindings = [
            MacBindingRecord(
                device_index=16777473,
                learned_mac="0011.2233.4455",
                vlan_id=100,
                uni_port=1,
                source="onu_mac_table",
            ),
            MacBindingRecord(
                device_index=99999999,
                learned_mac="ff:ee:dd:cc:bb:aa",
            ),
        ]

        summary = await upsert_full_scrape(
            session, olt.id, ports, onus, bindings, recorded_at=t1
        )
        assert summary.ports_synced == 1
        assert summary.onus_synced == 2
        assert summary.macs_synced == 1
        assert summary.readings_recorded == 1
        await session.commit()

    # Re-scrape with updated optical power and moved MAC -> should update in-place & append reading
    async with session_factory() as session:
        ports_v2 = [
            PonPortRecord(
                card_index=0,
                port_index=1,
                port_name="EPON0/1",
                port_type="ge-epon",
                admin_status="up",
                oper_status="up",
                up_onu_count=2,
            )
        ]
        onus_v2 = [
            OnuRecord(
                device_index=16777473,
                card_index=0,
                pon_index=1,
                onu_num=1,
                onu_mac="aabb.cc11.2233",
                onu_sn="CDATA0001",
                oper_status="up",
                distance_m=425,
                rx_power_dbm=-20.1,
                tx_power_dbm=2.0,
            )
        ]
        bindings_v2 = [
            MacBindingRecord(
                device_index=16777473,
                learned_mac="00-11-22-33-44-55",
                vlan_id=200,
                uni_port=1,
                source="uni_learned",
            )
        ]
        summary2 = await upsert_full_scrape(
            session, 1, ports_v2, onus_v2, bindings_v2, recorded_at=t2
        )
        assert summary2.ports_synced == 1
        assert summary2.onus_synced == 1
        assert summary2.macs_synced == 1
        assert summary2.readings_recorded == 1
        await session.commit()

    # Verify lookup by onu_mac and learned_mac + latest optical reading
    async with session_factory() as session:
        by_onu_mac = await lookup_onu_by_mac(session, "AABBCC112233")
        assert by_onu_mac is not None
        assert by_onu_mac.match_source == "onu_mac"
        assert by_onu_mac.pon_port is not None
        assert by_onu_mac.pon_port.port_name == "EPON0/1"
        assert by_onu_mac.latest_reading is not None
        assert by_onu_mac.latest_reading.rx_power_dbm == pytest.approx(-20.1)

        by_client_mac = await lookup_onu_by_mac(session, "00:11:22:33:44:55")
        assert by_client_mac is not None
        assert by_client_mac.match_source == "mac_binding"
        assert by_client_mac.onu.id == by_onu_mac.onu.id
        assert by_client_mac.latest_reading is not None
        assert by_client_mac.latest_reading.rx_power_dbm == pytest.approx(-20.1)

        assert await lookup_onu_by_mac(session, "de:ad:be:ef:00:01") is None
        assert await lookup_onu_by_mac(session, "00:11:22:33:44:55", olt_id=999) is None

        # Record a targeted reading and ensure it becomes the latest
        await record_optical_reading(
            session,
            by_onu_mac.onu.id,
            OnuRecord(
                device_index=16777473,
                card_index=0,
                pon_index=1,
                onu_num=1,
                onu_mac="aa:bb:cc:11:22:33",
                oper_status="up",
                rx_power_dbm=-18.75,
                olt_rx_power_dbm=-20.5,
            ),
            source="targeted_get",
            recorded_at=t3,
        )
        await session.commit()

        after_targeted = await lookup_onu_by_mac(session, "0011.2233.4455")
        assert after_targeted is not None
        assert after_targeted.latest_reading is not None
        assert after_targeted.latest_reading.source == "targeted_get"
        assert after_targeted.latest_reading.rx_power_dbm == pytest.approx(-18.75)

        # Ensure no duplicate ports/onus/bindings were created and stale ONUs were pruned
        assert len((await session.execute(select(PonPort))).scalars().all()) == 1
        assert len((await session.execute(select(Onu))).scalars().all()) == 1
        assert len((await session.execute(select(MacBinding))).scalars().all()) == 1
        assert len((await session.execute(select(OpticalReading))).scalars().all()) == 3

    await engine.dispose()


@pytest.mark.asyncio
async def test_sync_logs_and_cascade_delete(tmp_path) -> None:
    db_file = tmp_path / "sync_log_test.db"
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as session:
        olt = OLT(name="cdata-2", host="10.10.10.3")
        session.add(olt)
        await session.flush()

        log = await create_sync_log(session, olt.id, trigger_source="cron_0700")
        assert log.status == "running"
        assert log.finished_at is None

        finished = await finish_sync_log(
            session,
            log.id,
            status="success",
            ports_synced=4,
            onus_synced=120,
            macs_synced=250,
        )
        assert finished is not None
        assert finished.status == "success"
        assert finished.ports_synced == 4
        assert finished.onus_synced == 120
        assert finished.macs_synced == 250
        assert finished.finished_at is not None
        await session.commit()

        await session.delete(olt)
        await session.commit()
        remaining_logs = (await session.execute(select(SyncLog))).scalars().all()
        assert remaining_logs == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_ppp_users_upsert_and_db_user_optical_lookup(tmp_path) -> None:
    db_file = tmp_path / "ppp_lookup_test.db"
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    t1 = datetime(2026, 12, 26, 7, 0, 0, tzinfo=UTC)

    async with session_factory() as session:
        olt = OLT(name="vsol-1", brand="vsol", technology="epon", host="10.20.0.2")
        session.add(olt)
        await session.flush()

        await upsert_full_scrape(
            session,
            olt.id,
            [
                PonPortRecord(
                    card_index=0,
                    port_index=1,
                    port_name="EPON0/1",
                    port_type="ge-epon",
                    admin_status="up",
                    oper_status="up",
                )
            ],
            [
                OnuRecord(
                    device_index=16777985,
                    card_index=0,
                    pon_index=1,
                    onu_num=76,
                    onu_mac="aa:bb:cc:dd:ee:01",
                    onu_sn="VSOL0076",
                    name="SHAFIQUL-KD",
                    oper_status="up",
                    distance_m=510,
                    rx_power_dbm=-19.55,
                    tx_power_dbm=2.31,
                )
            ],
            [
                MacBindingRecord(
                    device_index=16777985,
                    learned_mac="00:11:22:33:44:76",
                    vlan_id=101,
                    source="bridge_mib",
                )
            ],
            recorded_at=t1,
        )

        count = await upsert_ppp_users(
            session,
            [
                {
                    "username": "SHAFIQUL-KD",
                    "mac_address": "00-11-22-33-44-76",
                    "ip_address": "10.10.1.76",
                    "online": True,
                    "uptime": "1d2h",
                    "interface_name": "vlan101",
                    "vlan_id": 999,
                    "source": "ppp_active",
                },
                {
                    "username": "ORPHAN-USER",
                    "mac_address": "de:ad:be:ef:00:99",
                    "ip_address": None,
                    "online": False,
                    "vlan_id": 202,
                    "source": "ppp_secret",
                },
            ],
            synced_at=t1,
        )
        assert count == 2
        await session.commit()

    # Re-sync with only ORPHAN-USER -> SHAFIQUL-KD should be marked offline
    async with session_factory() as session:
        shafiqul = await lookup_user_optical_from_db(session, "shafiqul-kd")
        assert shafiqul is not None
        assert shafiqul.username == "SHAFIQUL-KD"
        assert shafiqul.vlan_id == 101  # prefers mac_bindings.vlan_id over mikrotik_vlan_id
        assert shafiqul.match_source == "mac_binding"
        assert shafiqul.onu is not None
        assert shafiqul.onu.onu_num == 76
        assert shafiqul.latest_reading is not None
        assert shafiqul.latest_reading.rx_power_dbm == pytest.approx(-19.55)

        orphan = await lookup_user_optical_from_db(session, "ORPHAN-USER")
        assert orphan is not None
        assert orphan.onu is None
        assert orphan.match_source is None
        assert orphan.vlan_id == 202  # fallback to ppp_users.mikrotik_vlan_id

        assert await lookup_user_optical_from_db(session, "UNKNOWN-USER") is None

        await upsert_ppp_users(
            session,
            [
                {
                    "username": "ORPHAN-USER",
                    "mac_address": "de:ad:be:ef:00:99",
                    "online": True,
                    "vlan_id": 202,
                }
            ],
        )
        await session.commit()

        shafiqul_row = (
            await session.execute(select(PppUser).where(PppUser.username == "SHAFIQUL-KD"))
        ).scalar_one()
        assert shafiqul_row.online is False
        assert shafiqul_row.uptime is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_telegram_group_vlan_rbac_crud(tmp_path) -> None:
    db_file = tmp_path / "tg_rbac_test.db"
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as session:
        assert await get_group_allowed_vlans(session, -100123456) is None

        group = await upsert_telegram_group_vlans(
            session, -100123456, [101, 102, 101], title="Support Team A"
        )
        assert isinstance(group, TelegramGroup)
        assert group.chat_id == -100123456
        assert group.title == "Support Team A"
        await session.commit()

        vlans = await get_group_allowed_vlans(session, -100123456)
        assert vlans == {101, 102}

        # Update allowed VLANs
        await upsert_telegram_group_vlans(session, -100123456, [201, 202])
        await session.commit()
        assert await get_group_allowed_vlans(session, -100123456) == {201, 202}

        groups = await list_telegram_groups(session)
        assert len(groups) == 1
        assert {v.vlan_id for v in groups[0].allowed_vlans} == {201, 202}

        # Remove group -> cascades GroupAllowedVlan
        assert await remove_telegram_group(session, -100123456) is True
        assert await remove_telegram_group(session, -100123456) is False
        await session.commit()

        assert await get_group_allowed_vlans(session, -100123456) is None
        assert (await session.execute(select(GroupAllowedVlan))).scalars().all() == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_olt_and_mikrotik_crud_helpers(tmp_path) -> None:
    db_file = tmp_path / "crud_test.db"
    engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{db_file}")
    await init_db_async(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as session:
        olt1 = await upsert_olt(
            session,
            name="vsol-main",
            brand="vsol_epon",
            host="10.0.0.10",
            snmp_port=267,
            snmp_community="public",
        )
        assert olt1.id is not None
        assert olt1.technology == "epon"

        # Upsert by (host, snmp_port) updates existing OLT
        olt1_updated = await upsert_olt(
            session,
            name="vsol-renamed",
            brand="vsol_epon",
            host="10.0.0.10",
            snmp_port=267,
            snmp_community="private",
        )
        assert olt1_updated.id == olt1.id
        assert olt1_updated.name == "vsol-renamed"
        assert olt1_updated.snmp_community_ro == "private"

        await upsert_olt(
            session,
            name="cdata-inactive",
            brand="cdata_epon",
            host="10.0.0.11",
            is_active=False,
        )
        assert len(await list_olts(session)) == 2
        assert len(await list_olts(session, active_only=True)) == 1

        assert await remove_olt(session, str(olt1.id)) is True
        assert await remove_olt(session, "nonexistent") is False
        assert len(await list_olts(session)) == 1

        mt1 = await upsert_mikrotik_router(
            session,
            name="core-bng",
            host="10.0.0.1",
            port=8728,
            username="olt.auto",
            password="pw1",
            use_ssl=False,
        )
        assert mt1.id is not None

        mt1_updated = await upsert_mikrotik_router(
            session,
            name="core-bng",
            host="10.0.0.2",
            port=8729,
            username="olt.auto",
            password="pw2",
            use_ssl=True,
        )
        assert mt1_updated.id == mt1.id
        assert mt1_updated.host == "10.0.0.2"
        assert mt1_updated.api_port == 8729
        assert mt1_updated.use_ssl is True

        await upsert_mikrotik_router(
            session,
            name="backup-bng",
            host="10.0.0.3",
            username="admin",
            password="pw3",
            is_active=False,
        )
        assert len(await list_mikrotik_routers(session)) == 2
        active_routers = await list_mikrotik_routers(session, active_only=True)
        assert len(active_routers) == 1
        assert active_routers[0].name == "core-bng"

        assert await remove_mikrotik_router(session, "core-bng") is True
        assert await remove_mikrotik_router(session, "core-bng") is False
        assert len(await list_mikrotik_routers(session)) == 1

    await engine.dispose()
