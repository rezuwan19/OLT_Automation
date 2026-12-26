"""Tests for SyncService, LookupService, SyncScheduler, and FastAPI routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from olt_auto.db.models import OLT, Base
from olt_auto.db.session import create_async_engine_from_url, get_async_session
from olt_auto.drivers.base import BaseOLTDriver, MacBindingRecord, OnuRecord, PonPortRecord
from olt_auto.main import app
from olt_auto.mikrotik.client import PPPSessionInfo
from olt_auto.services.lookup_service import (
    LookupNotFoundError,
    LookupService,
    LookupValidationError,
)
from olt_auto.services.scheduler import SyncScheduler
from olt_auto.services.sync_service import SyncService


class FakeOLTDriver(BaseOLTDriver):
    """In-memory mock OLT driver for testing full sync and targeted single-ONU GET."""

    def __init__(self, *, fail_on_scrape: bool = False, delay_seconds: float = 0.0) -> None:
        self.fail_on_scrape = fail_on_scrape
        self.delay_seconds = delay_seconds
        self.full_scrape_calls = 0
        self.targeted_get_calls: list[int] = []

    async def fetch_pon_ports(self) -> list[PonPortRecord]:
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.fail_on_scrape:
            raise RuntimeError("SNMP timeout on ponPortInfoTable")
        return [
            PonPortRecord(
                card_index=0,
                port_index=1,
                port_name="EPON 0/1",
                port_type="ge-epon",
                admin_status="enable",
                oper_status="up",
                max_onu_support=64,
                up_onu_count=2,
                tx_power_dbm=4.5,
                rx_power_dbm=-20.1,
                bias_ma=18.2,
                vcc_mv=3300.0,
            )
        ]

    async def fetch_all_onus(self) -> list[OnuRecord]:
        self.full_scrape_calls += 1
        return [
            OnuRecord(
                device_index=16777473,
                card_index=0,
                pon_index=1,
                onu_num=1,
                onu_mac="aa:bb:cc:dd:ee:01",
                onu_sn="CDATA0001",
                llid_id=1,
                name="Customer-A",
                oper_status="up",
                distance_m=1200,
                rx_power_dbm=-19.5,
                tx_power_dbm=2.1,
                olt_rx_power_dbm=-21.0,
                bias_ma=11.0,
                voltage_mv=3300.0,
                temperature_c=41.5,
            ),
            OnuRecord(
                device_index=16777474,
                card_index=0,
                pon_index=1,
                onu_num=2,
                onu_mac="aa:bb:cc:dd:ee:02",
                onu_sn="CDATA0002",
                llid_id=2,
                name="Customer-B",
                oper_status="up",
                distance_m=850,
                rx_power_dbm=-22.4,
                tx_power_dbm=1.9,
                olt_rx_power_dbm=-23.5,
                bias_ma=12.0,
                voltage_mv=3290.0,
                temperature_c=43.0,
            ),
        ]

    async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
        return [
            MacBindingRecord(
                device_index=16777473,
                learned_mac="11:22:33:44:55:01",
                vlan_id=100,
                uni_port=1,
                source="onu_mac_table",
            )
        ]

    async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
        self.targeted_get_calls.append(device_index)
        return OnuRecord(
            device_index=device_index,
            card_index=0,
            pon_index=1,
            onu_num=1,
            onu_mac="aa:bb:cc:dd:ee:01",
            onu_sn="CDATA0001",
            oper_status="up",
            rx_power_dbm=-18.75,
            tx_power_dbm=2.35,
            olt_rx_power_dbm=-20.5,
            bias_ma=11.2,
            voltage_mv=3310.0,
            temperature_c=40.0,
        )


class FakeMikroTikClient:
    """Mock MikroTikClient returning a predictable PPPoE session."""

    def __init__(self, **kwargs: object) -> None:
        self.queries: list[tuple[str | None, str | None]] = []

    async def afetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
        return [
            PPPSessionInfo(
                username="alice",
                mac_address="11:22:33:44:55:01",
                ip_address="10.10.10.2",
                uptime="01:23:45",
                online=True,
                source="/ppp/active",
                service="pppoe",
                interface_name="vlan100",
                vlan_id=100,
            ),
            PPPSessionInfo(
                username="bob_other_vlan",
                mac_address="aa:bb:cc:dd:ee:02",
                ip_address="10.10.20.2",
                uptime="00:10:00",
                online=True,
                source="/ppp/active",
                service="pppoe",
                interface_name="vlan200",
                vlan_id=200,
            ),
            PPPSessionInfo(
                username="charlie_no_onu",
                mac_address="de:ad:be:ef:00:99",
                ip_address=None,
                uptime=None,
                online=False,
                source="/ppp/secret",
                service="pppoe",
                interface_name="vlan100",
                vlan_id=100,
            ),
        ]

    async def aresolve_pppoe(
        self,
        *,
        username: str | None = None,
        ip_address: str | None = None,
    ) -> PPPSessionInfo | None:
        self.queries.append((username, ip_address))
        if username == "alice" or ip_address == "10.10.10.2":
            return PPPSessionInfo(
                username="alice",
                mac_address="11:22:33:44:55:01",
                ip_address="10.10.10.2",
                uptime="01:23:45",
                online=True,
                source="/ppp/active",
                service="pppoe",
            )
        return None


@pytest.fixture
async def db_session_factory(tmp_path: Path):
    """Create an isolated async SQLite DB and return an async session scope factory."""
    db_file = tmp_path / "test_olt_auto.db"
    engine = create_async_engine_from_url(f"sqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)

    @asynccontextmanager
    async def _scope() -> AsyncIterator[AsyncSession]:
        session = session_maker()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    try:
        yield _scope
    finally:
        await engine.dispose()


async def _seed_olt(session_factory, *, name: str = "cdata-test-01") -> int:
    async with session_factory() as session:
        olt = OLT(
            name=name,
            brand="cdata",
            technology="epon",
            host="192.0.2.10",
            snmp_port=161,
            snmp_community_ro="public",
            is_active=True,
        )
        session.add(olt)
        await session.flush()
        return olt.id


async def test_sync_service_full_scrape_and_singleflight(db_session_factory) -> None:
    olt_id = await _seed_olt(db_session_factory)
    driver = FakeOLTDriver(delay_seconds=0.05)
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
    )

    r1, r2 = await asyncio.gather(
        sync_service.sync_olt(olt_id, trigger_source="manual"),
        sync_service.sync_olt(olt_id, trigger_source="manual"),
    )

    assert driver.full_scrape_calls == 1
    assert r1.status == "success"
    assert r2.status == "success"
    assert (r1.coalesced or r2.coalesced) is True
    assert r1.ports_synced == 1
    assert r1.onus_synced == 2
    assert r1.macs_synced == 1
    assert r1.readings_recorded == 2


async def test_sync_service_circuit_breaker_opens_on_failure(db_session_factory) -> None:
    olt_id = await _seed_olt(db_session_factory, name="cdata-fail-01")
    failing_driver = FakeOLTDriver(fail_on_scrape=True)
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: failing_driver,
        circuit_cooldown_seconds=60,
    )

    failed = await sync_service.sync_olt(olt_id, trigger_source="manual")
    assert failed.status == "failed"
    assert "SNMP timeout" in (failed.error_message or "")

    skipped = await sync_service.sync_olt(olt_id, trigger_source="manual")
    assert skipped.status == "skipped_circuit_open"


async def test_lookup_service_ppp_to_mac_to_targeted_onu_power(db_session_factory) -> None:
    olt_id = await _seed_olt(db_session_factory)
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
    )
    await sync_service.sync_olt(olt_id, trigger_source="cron_0700")

    lookup_service = LookupService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
        cooldown_seconds=60,
    )

    # First lookup with force_refresh=True executes targeted single-ONU SNMP GET
    res1 = await lookup_service.lookup_optical_power(pppoe_user="alice", force_refresh=True)
    assert res1.cached is False
    assert res1.query_mac == "11:22:33:44:55:01"
    assert res1.pon_index == 1
    assert res1.onu_num == 1
    assert res1.onu_sn == "CDATA0001"
    assert res1.rx_power_dbm == -18.75
    assert res1.tx_power_dbm == 2.35
    assert driver.targeted_get_calls == [16777473]

    # Second lookup within cooldown returns cached reading without hitting OLT
    res2 = await lookup_service.lookup_optical_power(pppoe_user="alice")
    assert res2.cached is True
    assert res2.rx_power_dbm == -18.75
    assert driver.targeted_get_calls == [16777473]

    with pytest.raises(LookupValidationError):
        await lookup_service.lookup_optical_power()

    with pytest.raises(LookupNotFoundError):
        await lookup_service.lookup_optical_power(mac="ff:ff:ff:ff:ff:ff")


async def test_scheduler_registers_daily_0700_job(db_session_factory) -> None:
    olt_id = await _seed_olt(db_session_factory)
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
    )
    scheduler = SyncScheduler(sync_service, cron_hour=7, cron_minute=0, timezone="UTC")
    scheduler.start()
    try:
        job = scheduler.scheduler.get_job(SyncScheduler.JOB_ID)
        assert job is not None
        results = await scheduler.trigger_now(olt_id=olt_id)
        assert len(results) == 1
        assert results[0].status == "success"
    finally:
        scheduler.shutdown()


async def test_fastapi_endpoints_end_to_end(db_session_factory) -> None:
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
    )
    lookup_service = LookupService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
        cooldown_seconds=0,
    )

    async def _override_session():
        async with db_session_factory() as session:
            yield session

    app.state.sync_service = sync_service
    app.state.lookup_service = lookup_service
    app.dependency_overrides[get_async_session] = _override_session

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            create_res = await client.post(
                "/api/v1/olts",
                json={
                    "name": "cdata-api-01",
                    "brand": "cdata",
                    "technology": "epon",
                    "host": "192.0.2.20",
                    "snmp_port": 161,
                    "snmp_community_ro": "public",
                },
            )
            assert create_res.status_code == 201
            olt_id = create_res.json()["id"]

            sync_res = await client.post("/api/v1/sync/now", json={"olt_id": olt_id})
            assert sync_res.status_code == 200
            sync_body = sync_res.json()
            assert len(sync_body) == 1
            assert sync_body[0]["status"] == "success"
            assert sync_body[0]["onus_synced"] == 2

            ports_res = await client.get("/api/v1/ports", params={"olt_id": olt_id})
            assert ports_res.status_code == 200
            assert len(ports_res.json()) == 1

            onus_res = await client.get("/api/v1/onus", params={"olt_id": olt_id})
            assert onus_res.status_code == 200
            assert len(onus_res.json()) == 2

            logs_res = await client.get("/api/v1/sync/logs", params={"olt_id": olt_id})
            assert logs_res.status_code == 200
            assert logs_res.json()[0]["trigger_source"] == "manual"

            bad_lookup = await client.get("/api/v1/lookup/optical")
            assert bad_lookup.status_code == 400

            not_found = await client.get("/api/v1/lookup/optical", params={"mac": "00:11:22:33:44:55"})
            assert not_found.status_code == 404

            ok_lookup = await client.get("/api/v1/lookup/optical", params={"pppoe_user": "alice"})
            assert ok_lookup.status_code == 200
            body = ok_lookup.json()
            assert body["onu_sn"] == "CDATA0001"
            assert body["pon_index"] == 1
            assert body["onu_num"] == 1
            assert body["rx_power_dbm"] == -18.75
            assert body["cached"] is False
    finally:
        app.dependency_overrides.clear()


async def test_sync_all_full_and_db_first_vlan_rbac_lookup(db_session_factory) -> None:
    await _seed_olt(db_session_factory, name="cdata-full-01")
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
    )

    report = await sync_service.sync_all_full(trigger_source="cron_0700")
    assert report.total_ppp_users == 3
    assert report.online_ppp_users == 2
    assert len(report.olt_results) == 1
    assert report.olt_results[0].status == "success"
    assert report.errors == []

    # DB-first lookup must NEVER call MikroTik or OLT driver
    driver.targeted_get_calls.clear()
    lookup_service = LookupService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
    )

    # Allowed VLAN 100 -> ok
    res_alice = await lookup_service.lookup_user_from_db("alice", allowed_vlans={100})
    assert res_alice.status == "ok"
    assert res_alice.vlan_id == 100
    assert res_alice.data is not None
    assert res_alice.data.latest_reading is not None
    assert res_alice.data.latest_reading.rx_power_dbm == -19.5

    # Disallowed VLAN 200 -> unauthorized_vlan, zero data leaked
    res_bob = await lookup_service.lookup_user_from_db("bob_other_vlan", allowed_vlans={100})
    assert res_bob.status == "unauthorized_vlan"
    assert res_bob.vlan_id is None
    assert res_bob.data is None

    # Admin bypasses VLAN restriction
    res_bob_admin = await lookup_service.lookup_user_from_db("bob_other_vlan", is_admin=True)
    assert res_bob_admin.status == "ok"
    assert res_bob_admin.vlan_id == 200
    assert res_bob_admin.data is not None

    # Bulk lookup with mixed results
    bulk = await lookup_service.lookup_bulk_from_db(
        ["alice", "bob_other_vlan", "charlie_no_onu", "missing_user"],
        allowed_vlans={100},
    )
    assert [item.status for item in bulk] == [
        "ok",
        "unauthorized_vlan",
        "no_onu_match",
        "not_found",
    ]
    assert driver.targeted_get_calls == []


async def test_scheduler_on_sync_complete_callback(db_session_factory) -> None:
    await _seed_olt(db_session_factory, name="cdata-cb-01")
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
    )
    reports = []

    async def _on_complete(report):
        reports.append(report)

    scheduler = SyncScheduler(
        sync_service,
        cron_hour=7,
        cron_minute=0,
        timezone="UTC",
        on_sync_complete=_on_complete,
    )
    report = await scheduler._run_scheduled_sync()
    assert report.total_ppp_users == 3
    assert len(reports) == 1
    assert reports[0] is report


async def test_sync_all_full_multiple_mikrotik_routers_with_partial_failure(
    db_session_factory,
) -> None:
    from olt_auto.db.repository import upsert_mikrotik_router

    await _seed_olt(db_session_factory, name="cdata-multi-mt-01")
    async with db_session_factory() as session:
        await upsert_mikrotik_router(
            session,
            name="mt-good",
            host="192.0.2.101",
            port=8728,
            username="admin",
            password="secret",
        )
        await upsert_mikrotik_router(
            session,
            name="mt-down",
            host="192.0.2.102",
            port=8728,
            username="admin",
            password="secret",
        )

    class _PerRouterMT:
        def __init__(self, *, host: str, **kwargs: object) -> None:
            self.host = host

        async def afetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
            if self.host == "192.0.2.102":
                raise TimeoutError("RouterOS API timeout")
            return [
                PPPSessionInfo(
                    username="alice",
                    mac_address="11:22:33:44:55:01",
                    ip_address="10.10.10.2",
                    uptime="01:00:00",
                    online=True,
                    source="/ppp/active",
                    service="pppoe",
                    vlan_id=100,
                )
            ]

    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: _PerRouterMT(**kwargs),
    )

    report = await sync_service.sync_all_full(trigger_source="manual")
    assert report.total_ppp_users == 1
    assert report.online_ppp_users == 1
    assert len(report.olt_results) == 1
    assert report.olt_results[0].status == "success"
    assert len(report.errors) == 1
    assert "mt-down" in report.errors[0]


async def test_sync_all_active_olts_and_routers_run_in_parallel(
    db_session_factory,
) -> None:
    from olt_auto.db.repository import upsert_mikrotik_router

    await _seed_olt(db_session_factory, name="olt-par-1")
    await _seed_olt(db_session_factory, name="olt-par-2")
    await _seed_olt(db_session_factory, name="olt-par-3")

    async with db_session_factory() as session:
        await upsert_mikrotik_router(
            session, name="mt-par-1", host="192.0.2.111", username="admin", password="pw"
        )
        await upsert_mikrotik_router(
            session, name="mt-par-2", host="192.0.2.112", username="admin", password="pw"
        )

    mt_in_flight = 0
    mt_max_in_flight = 0
    olt_in_flight = 0
    olt_max_in_flight = 0

    class _SlowMT:
        def __init__(self, *, host: str, **kwargs: object) -> None:
            self.host = host

        async def afetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
            nonlocal mt_in_flight, mt_max_in_flight
            mt_in_flight += 1
            mt_max_in_flight = max(mt_max_in_flight, mt_in_flight)
            try:
                await asyncio.sleep(0.05)
                return [
                    PPPSessionInfo(
                        username=f"user-{self.host}",
                        mac_address="11:22:33:44:55:01",
                        ip_address="10.10.10.2",
                        uptime="01:00:00",
                        online=True,
                        source="/ppp/active",
                        service="pppoe",
                        vlan_id=100,
                    )
                ]
            finally:
                mt_in_flight -= 1

    class _SlowOLT(FakeOLTDriver):
        async def fetch_pon_ports(self) -> list[PonPortRecord]:
            nonlocal olt_in_flight, olt_max_in_flight
            olt_in_flight += 1
            olt_max_in_flight = max(olt_max_in_flight, olt_in_flight)
            try:
                await asyncio.sleep(0.15)
                return await super().fetch_pon_ports()
            finally:
                olt_in_flight -= 1

    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: _SlowOLT(),
        mikrotik_factory=lambda **kwargs: _SlowMT(**kwargs),
    )

    report = await sync_service.sync_all_full(trigger_source="manual")

    assert report.total_ppp_users == 2
    assert len(report.olt_results) == 3
    assert all(r.status == "success" for r in report.olt_results)
    assert mt_max_in_flight == 2
    assert olt_max_in_flight >= 2


async def test_lookup_bulk_with_active_check_all_states(db_session_factory) -> None:
    from olt_auto.db.repository import upsert_ppp_users

    olt_id = await _seed_olt(db_session_factory, name="cdata-active-chk-01")
    driver = FakeOLTDriver()
    sync_service = SyncService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: FakeMikroTikClient(**kwargs),
    )
    await sync_service.sync_olt(olt_id, trigger_source="manual")

    # Seed DB PPP users:
    # - alice (vlan 100, matched to ONU 1)
    # - bob_other_vlan (vlan 200, matched to ONU 2)
    # - offline_allowed (vlan 100, offline in MT)
    # - offline_unauth (vlan 200, offline in MT)
    async with db_session_factory() as session:
        await upsert_ppp_users(
            session,
            [
                PPPSessionInfo(
                    username="alice",
                    mac_address="11:22:33:44:55:01",
                    ip_address="10.10.10.2",
                    online=True,
                    vlan_id=100,
                ),
                PPPSessionInfo(
                    username="bob_other_vlan",
                    mac_address="aa:bb:cc:dd:ee:02",
                    ip_address="10.10.20.2",
                    online=True,
                    vlan_id=200,
                ),
                PPPSessionInfo(
                    username="offline_allowed",
                    mac_address="11:22:33:44:55:01",
                    ip_address=None,
                    online=False,
                    vlan_id=100,
                ),
                PPPSessionInfo(
                    username="offline_unauth",
                    mac_address="aa:bb:cc:dd:ee:02",
                    ip_address=None,
                    online=False,
                    vlan_id=200,
                ),
            ],
        )

    class _LiveMT:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def afetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
            return [
                PPPSessionInfo(
                    username="alice",
                    mac_address="11:22:33:44:55:01",
                    ip_address="10.10.10.2",
                    online=True,
                    vlan_id=100,
                ),
                PPPSessionInfo(
                    username="bob_other_vlan",
                    mac_address="aa:bb:cc:dd:ee:02",
                    ip_address="10.10.20.2",
                    online=True,
                    vlan_id=200,
                ),
                PPPSessionInfo(
                    username="new_online_user",
                    mac_address="de:ad:be:ef:12:34",
                    ip_address="10.10.10.99",
                    online=True,
                    vlan_id=100,
                ),
            ]

    lookup_service = LookupService(
        session_factory=db_session_factory,
        driver_factory=lambda brand, **kwargs: driver,
        mikrotik_factory=lambda **kwargs: _LiveMT(**kwargs),
    )

    results = await lookup_service.lookup_bulk_with_active_check(
        [
            "ALICE",
            "bob_other_vlan",
            "offline_allowed",
            "offline_unauth",
            "new_online_user",
            "totally_unknown",
        ],
        allowed_vlans={100},
        is_admin=False,
    )

    assert [r.status for r in results] == [
        "ok",           # online + cached + authorized VLAN
        "not_found",    # online + unauthorized VLAN (hidden)
        "offline",      # offline + authorized VLAN (no stale power)
        "not_found",    # offline + unauthorized VLAN (hidden)
        "needs_sync",   # online in MT + cache miss
        "not_found",    # not in MT or DB
    ]
    assert results[0].data is not None
    assert results[0].data.latest_reading is not None
    assert results[0].data.latest_reading.rx_power_dbm == -19.5
    assert results[1].data is None
    assert results[2].data is None

    # Admin sees bob_other_vlan as "ok"
    admin_res = await lookup_service.lookup_bulk_with_active_check(
        ["bob_other_vlan", "offline_unauth"],
        is_admin=True,
    )
    assert [r.status for r in admin_res] == ["ok", "offline"]
