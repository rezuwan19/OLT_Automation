"""Unit tests for CDataEPONDriver and multi-brand driver registry."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pysnmp.hlapi.v3arch.asyncio import (
    EndOfMibView,
    Integer32,
    NoSuchInstance,
    NoSuchObject,
    ObjectIdentifier,
    ObjectType,
    OctetString,
)

from olt_auto.drivers import (
    BaseOLTDriver,
    CDataEPONDriver,
    CDataSNMPError,
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
    UnsupportedOLTBrandError,
    driver,
    get_driver,
    list_supported_brands,
    pack_device_index,
    register_driver,
    scale_centi,
    unpack_device_index,
)
from olt_auto.drivers.cdata_epon import (
    _OID_ONU_BIAS_CURRENT,
    _OID_ONU_DISTANCE,
    _OID_ONU_LLID,
    _OID_ONU_MAC,
    _OID_ONU_MAC_ADDR_DEVICE_INDEX,
    _OID_ONU_NAME,
    _OID_ONU_OPER_STATUS,
    _OID_ONU_RX_POWER,
    _OID_ONU_SN,
    _OID_ONU_TEMPERATURE,
    _OID_ONU_TX_POWER,
    _OID_ONU_VOLTAGE,
    _OID_PON_ADMIN_STATUS,
    _OID_PON_MAX_ONU,
    _OID_PON_OP_BIAS,
    _OID_PON_OP_RX_OF_ONU,
    _OID_PON_OP_RX_POWER,
    _OID_PON_OP_TX_POWER,
    _OID_PON_OP_VCC,
    _OID_PON_OPER_STATUS,
    _OID_PON_PORT_NAME,
    _OID_PON_PORT_TYPE,
    _OID_PON_UP_ONU,
    _OID_UNI_LEARNED_MAC_ADDR,
    format_mac,
    parse_onu_sn,
)
from olt_auto.drivers.registry import _DRIVER_REGISTRY


def _extract_oid(var_bind: ObjectType) -> str:
    """Extract numeric OID string from an unresolved pysnmp ObjectType."""
    match = re.search(r"ObjectIdentity\('([^']+)'\)", repr(var_bind))
    assert match is not None, f"Unexpected ObjectType repr: {var_bind!r}"
    return match.group(1).lstrip(".")


def _fake_walk(table: dict[str, list[tuple[str, Any]]]):
    """Build an async-generator replacement for pysnmp.hlapi.v3arch.asyncio.bulk_walk_cmd."""

    async def _walk(
        snmp_engine,
        auth_data,
        target,
        context_data,
        non_repeaters,
        max_repetitions,
        var_bind,
        **kwargs,
    ):
        base_oid = _extract_oid(var_bind)
        rows = table.get(base_oid, [])
        if not rows:
            return
        var_binds = tuple((ObjectIdentifier(oid), val) for oid, val in rows)
        yield (None, 0, 0, var_binds)

    return _walk


class TestIndexAndScaling:
    def test_pack_and_unpack_device_index(self) -> None:
        assert pack_device_index(1, 0, 1, 0) == 16777472
        assert pack_device_index(1, 0, 1, 1) == 16777473
        assert pack_device_index(1, 1, 2, 5) == 16843269

        assert unpack_device_index(16777472) == (1, 0, 1, 0)
        assert unpack_device_index(16777473) == (1, 0, 1, 1)
        assert unpack_device_index(16843269) == (1, 1, 2, 5)

    def test_pack_unpack_validation(self) -> None:
        with pytest.raises(ValueError):
            pack_device_index(256, 0, 1, 1)
        with pytest.raises(ValueError):
            pack_device_index(1, -1, 1, 1)
        with pytest.raises(ValueError):
            unpack_device_index(-1)
        with pytest.raises(ValueError):
            unpack_device_index(0x100000000)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (-1850, -18.5),
            (230, 2.3),
            (0, 0.0),
            (Integer32(4250), 42.5),
            ("1250", 12.5),
            (2147483647, None),
            (-2147483648, None),
            (Integer32(2147483647), None),
            ("2147483647", None),
            ("N/A", None),
            ("n/a", None),
            ("--", None),
            ("", None),
            (None, None),
            (NoSuchInstance(), None),
            (NoSuchObject(), None),
            (EndOfMibView(), None),
        ],
    )
    def test_scale_centi(self, raw: Any, expected: float | None) -> None:
        assert scale_centi(raw) == expected

    def test_format_mac(self) -> None:
        assert format_mac(OctetString(bytes.fromhex("aabbccddeeff"))) == "aa:bb:cc:dd:ee:ff"
        assert format_mac(b"\x00\x11\x22\x33\x44\x55") == "00:11:22:33:44:55"
        assert format_mac("AA-BB-CC-11-22-33") == "aa:bb:cc:11:22:33"
        assert format_mac("0x001122334455") == "00:11:22:33:44:55"
        assert format_mac(NoSuchInstance()) == ""

    def test_parse_onu_sn_ascii_and_binary(self) -> None:
        assert parse_onu_sn(OctetString("CDATA123456")) == "CDATA123456"
        assert parse_onu_sn(OctetString(b"LF\xd1\x1d`\x08")) == "4c46d11d6008"
        assert parse_onu_sn(OctetString(b"\x00\x00\x00\x00\x00\x00")) is None
        assert parse_onu_sn(NoSuchInstance()) is None


class TestCDataEPONDriver:
    async def test_fetch_pon_ports(self) -> None:
        table = {
            _OID_PON_PORT_TYPE: [(f"{_OID_PON_PORT_TYPE}.1.0.1", Integer32(1))],
            _OID_PON_OPER_STATUS: [(f"{_OID_PON_OPER_STATUS}.1.0.1", Integer32(1))],
            _OID_PON_ADMIN_STATUS: [(f"{_OID_PON_ADMIN_STATUS}.1.0.1", Integer32(1))],
            _OID_PON_MAX_ONU: [(f"{_OID_PON_MAX_ONU}.1.0.1", Integer32(64))],
            _OID_PON_UP_ONU: [(f"{_OID_PON_UP_ONU}.1.0.1", Integer32(12))],
            _OID_PON_PORT_NAME: [(f"{_OID_PON_PORT_NAME}.1.0.1", OctetString("EPON0/1"))],
            _OID_PON_OP_VCC: [(f"{_OID_PON_OP_VCC}.1.0.1", Integer32(330000))],
            _OID_PON_OP_BIAS: [(f"{_OID_PON_OP_BIAS}.1.0.1", Integer32(1540))],
            _OID_PON_OP_TX_POWER: [(f"{_OID_PON_OP_TX_POWER}.1.0.1", Integer32(512))],
            _OID_PON_OP_RX_POWER: [(f"{_OID_PON_OP_RX_POWER}.1.0.1", Integer32(2147483647))],
        }
        drv = CDataEPONDriver("127.0.0.1", port=266, community="public")
        with (
            patch("olt_auto.drivers.cdata_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.cdata_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            ports = await drv.fetch_pon_ports()

        assert len(ports) == 1
        assert ports[0] == PonPortRecord(
            card_index=0,
            port_index=1,
            port_name="EPON0/1",
            port_type="ge-epon",
            admin_status="enable",
            oper_status="up",
            max_onu_support=64,
            up_onu_count=12,
            tx_power_dbm=5.12,
            rx_power_dbm=None,
            bias_ma=15.4,
            vcc_mv=3300.0,
        )

    async def test_fetch_all_onus(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 1)  # 16777473
        dev2 = pack_device_index(1, 0, 1, 2)  # 16777474
        olt_only = pack_device_index(1, 0, 1, 0)  # should be skipped

        table = {
            _OID_ONU_MAC: [
                (f"{_OID_ONU_MAC}.{dev1}", OctetString(bytes.fromhex("001122334455"))),
                (f"{_OID_ONU_MAC}.{dev2}", OctetString(bytes.fromhex("aabbccddeeff"))),
            ],
            _OID_ONU_NAME: [
                (f"{_OID_ONU_NAME}.{dev1}", OctetString("Customer-A")),
                (f"{_OID_ONU_NAME}.{dev2}", OctetString("N/A")),
            ],
            _OID_ONU_OPER_STATUS: [
                (f"{_OID_ONU_OPER_STATUS}.{dev1}", Integer32(1)),
                (f"{_OID_ONU_OPER_STATUS}.{dev2}", Integer32(2)),
            ],
            _OID_ONU_DISTANCE: [
                (f"{_OID_ONU_DISTANCE}.{dev1}", Integer32(1420)),
                (f"{_OID_ONU_DISTANCE}.{dev2}", Integer32(2147483647)),
            ],
            _OID_ONU_LLID: [
                (f"{_OID_ONU_LLID}.{dev1}", Integer32(1)),
            ],
            _OID_ONU_SN: [
                (f"{_OID_ONU_SN}.{dev1}", OctetString("CDATA123456")),
            ],
            _OID_ONU_RX_POWER: [
                (f"{_OID_ONU_RX_POWER}.{dev1}.0.1", Integer32(-1850)),
                (f"{_OID_ONU_RX_POWER}.{olt_only}.65535.65535", Integer32(200)),
            ],
            _OID_ONU_TX_POWER: [(f"{_OID_ONU_TX_POWER}.{dev1}.0.1", Integer32(230))],
            _OID_ONU_BIAS_CURRENT: [(f"{_OID_ONU_BIAS_CURRENT}.{dev1}.0.1", Integer32(1250))],
            _OID_ONU_VOLTAGE: [(f"{_OID_ONU_VOLTAGE}.{dev1}.0.1", Integer32(330000))],
            _OID_ONU_TEMPERATURE: [(f"{_OID_ONU_TEMPERATURE}.{dev1}.0.1", Integer32(4250))],
            _OID_PON_OP_RX_OF_ONU: [(f"{_OID_PON_OP_RX_OF_ONU}.{dev1}", Integer32(-2110))],
        }
        drv = CDataEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.cdata_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.cdata_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            onus = await drv.fetch_all_onus()

        assert len(onus) == 2
        assert onus[0] == OnuRecord(
            device_index=dev1,
            card_index=0,
            pon_index=1,
            onu_num=1,
            onu_mac="00:11:22:33:44:55",
            onu_sn="CDATA123456",
            llid_id=1,
            name="Customer-A",
            oper_status="up",
            distance_m=1420,
            rx_power_dbm=-18.5,
            tx_power_dbm=2.3,
            olt_rx_power_dbm=-21.1,
            bias_ma=12.5,
            voltage_mv=3300.0,
            temperature_c=42.5,
        )
        assert onus[1].device_index == dev2
        assert onus[1].oper_status == "down"
        assert onus[1].name is None
        assert onus[1].distance_m is None

    async def test_fetch_mac_bindings(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 3)
        table = {
            _OID_ONU_MAC_ADDR_DEVICE_INDEX: [
                (f"{_OID_ONU_MAC_ADDR_DEVICE_INDEX}.170.187.204.221.238.255.100", Integer32(dev1)),
            ],
            _OID_UNI_LEARNED_MAC_ADDR: [
                (
                    f"{_OID_UNI_LEARNED_MAC_ADDR}.{dev1}.0.2.1",
                    OctetString(bytes.fromhex("112233445566")),
                ),
            ],
        }
        drv = CDataEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.cdata_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.cdata_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            bindings = await drv.fetch_mac_bindings()

        assert bindings == [
            MacBindingRecord(
                device_index=dev1,
                learned_mac="aa:bb:cc:dd:ee:ff",
                vlan_id=100,
                uni_port=None,
                source="onu_mac_table",
            ),
            MacBindingRecord(
                device_index=dev1,
                learned_mac="11:22:33:44:55:66",
                vlan_id=None,
                uni_port=2,
                source="uni_learned_mac_table",
            ),
        ]

    async def test_fetch_onu_optical_power_uses_targeted_get_only(self) -> None:
        dev1 = pack_device_index(1, 0, 2, 7)
        other_dev = pack_device_index(1, 0, 2, 8)
        expected_ddm_prefixes = [
            f"{_OID_ONU_RX_POWER}.{dev1}",
            f"{_OID_ONU_TX_POWER}.{dev1}",
            f"{_OID_ONU_BIAS_CURRENT}.{dev1}",
            f"{_OID_ONU_VOLTAGE}.{dev1}",
            f"{_OID_ONU_TEMPERATURE}.{dev1}",
        ]
        expected_olt_rx_oid = f"{_OID_PON_OP_RX_OF_ONU}.{dev1}"

        captured_next_oids: list[str] = []
        captured_get_oids: list[str] = []

        async def _fake_next(snmp_engine, auth_data, target, context_data, *var_binds):
            for vb in var_binds:
                captured_next_oids.append(_extract_oid(vb))
            return (
                None,
                0,
                0,
                (
                    # Simulates .0.0 sub-index on live C-Data OLTs
                    (ObjectIdentifier(f"{_OID_ONU_RX_POWER}.{dev1}.0.0"), Integer32(-1925)),
                    (ObjectIdentifier(f"{_OID_ONU_TX_POWER}.{dev1}.0.0"), Integer32(215)),
                    (ObjectIdentifier(f"{_OID_ONU_BIAS_CURRENT}.{dev1}.0.0"), Integer32(1100)),
                    (ObjectIdentifier(f"{_OID_ONU_VOLTAGE}.{dev1}.0.0"), Integer32(-2147483648)),
                    # Simulates missing metric for dev1 where GETNEXT spills into next ONU
                    (ObjectIdentifier(f"{_OID_ONU_TEMPERATURE}.{other_dev}.0.0"), Integer32(3980)),
                ),
            )

        async def _fake_get(snmp_engine, auth_data, target, context_data, *var_binds):
            for vb in var_binds:
                captured_get_oids.append(_extract_oid(vb))
            return (
                None,
                0,
                0,
                ((ObjectIdentifier(expected_olt_rx_oid), Integer32(-2050)),),
            )

        drv = CDataEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.cdata_epon.next_cmd", side_effect=_fake_next),
            patch("olt_auto.drivers.cdata_epon.get_cmd", side_effect=_fake_get),
            patch(
                "olt_auto.drivers.cdata_epon.bulk_walk_cmd",
                side_effect=AssertionError("bulk_walk_cmd must not be called"),
            ),
            patch("olt_auto.drivers.cdata_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            rec = await drv.fetch_onu_optical_power(dev1)

        assert captured_next_oids == expected_ddm_prefixes
        assert captured_get_oids == [expected_olt_rx_oid]
        assert rec.device_index == dev1
        assert rec.card_index == 0
        assert rec.pon_index == 2
        assert rec.onu_num == 7
        assert rec.rx_power_dbm == -19.25
        assert rec.tx_power_dbm == 2.15
        assert rec.bias_ma == 11.0
        assert rec.voltage_mv is None
        assert rec.temperature_c is None
        assert rec.olt_rx_power_dbm == -20.5

    async def test_snmp_error_raises_cdata_snmp_error(self) -> None:
        async def _err_get(*args, **kwargs):
            return ("Request timed out", 0, 0, ())

        async def _ok_next(*args, **kwargs):
            return (None, 0, 0, ())

        drv = CDataEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.cdata_epon.get_cmd", side_effect=_err_get),
            patch("olt_auto.drivers.cdata_epon.next_cmd", side_effect=_ok_next),
            patch("olt_auto.drivers.cdata_epon.UdpTransportTarget.create", new=AsyncMock()),
            pytest.raises(CDataSNMPError, match="Request timed out"),
        ):
            await drv.fetch_onu_optical_power(pack_device_index(1, 0, 1, 1))

    def test_snmp_engine_recreated_across_asyncio_run_calls(self) -> None:
        drv = CDataEPONDriver("127.0.0.1")

        async def _get_engine_id() -> int:
            return id(drv._get_snmp_engine())

        first_id = asyncio.run(_get_engine_id())
        second_id = asyncio.run(_get_engine_id())
        assert first_id != second_id


class TestDriverRegistry:
    def test_cdata_epon_registered_by_default(self) -> None:
        assert "cdata_epon" in list_supported_brands()
        drv = get_driver("C-Data EPON", host="10.0.0.1", port=266, community="public")
        assert isinstance(drv, CDataEPONDriver)
        assert drv.host == "10.0.0.1"
        assert drv.port == 266

    def test_future_brand_registration_and_cleanup(self) -> None:
        brand_key = "dummy_future_epon"
        previous = _DRIVER_REGISTRY.get(brand_key)

        @driver(brand_key)
        class DummyFutureDriver(BaseOLTDriver):
            def __init__(self, host: str) -> None:
                self.host = host

            async def fetch_pon_ports(self) -> list[PonPortRecord]:
                return []

            async def fetch_all_onus(self) -> list[OnuRecord]:
                return []

            async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
                return []

            async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
                raise NotImplementedError

        try:
            inst = get_driver(brand_key, host="10.0.0.2")
            assert isinstance(inst, DummyFutureDriver)
            assert inst.host == "10.0.0.2"
        finally:
            if previous is None:
                _DRIVER_REGISTRY.pop(brand_key, None)
            else:
                _DRIVER_REGISTRY[brand_key] = previous

    def test_unknown_brand_and_invalid_class(self) -> None:
        with pytest.raises(UnsupportedOLTBrandError):
            get_driver("unknown_brand", host="10.0.0.1")

        with pytest.raises(TypeError):
            register_driver("bad_driver", object)  # type: ignore[arg-type]
