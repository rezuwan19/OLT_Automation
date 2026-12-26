"""Unit tests for VSOLEPONDriver and registry integration."""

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
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
    VSOLEPONDriver,
    VSOLSNMPError,
    get_driver,
    list_supported_brands,
    pack_device_index,
    parse_vsol_float,
    parse_vsol_power_dbm,
    parse_vsol_voltage_mv,
)
from olt_auto.drivers.vsol_epon import (
    _OID_ONU_BIAS,
    _OID_ONU_DESCR,
    _OID_ONU_DISTANCE,
    _OID_ONU_LINE_STATUS,
    _OID_ONU_LLID,
    _OID_ONU_MAC,
    _OID_ONU_MAC_ADDR,
    _OID_ONU_MAC_VLAN,
    _OID_ONU_RX_POWER,
    _OID_ONU_SN_ID,
    _OID_ONU_TEMP,
    _OID_ONU_TX_POWER,
    _OID_ONU_VOLTAGE,
    _OID_PON_PORT_ADMIN_STATUS,
    _OID_PON_PORT_DESCR,
    _OID_PON_PORT_LINK_STATUS,
    _OID_PON_SFP_BIAS,
    _OID_PON_SFP_TX_POWER,
    _OID_PON_SFP_VOLTAGE,
    _OID_SWITCH_MAC_ADDR,
    _OID_SWITCH_MAC_PORT_ID,
    _OID_SWITCH_MAC_VLAN,
)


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


def _fake_getnext_walk(table: dict[str, list[tuple[str, Any]]]):
    """Build an async-generator replacement for pysnmp.hlapi.v3arch.asyncio.walk_cmd."""

    async def _walk(
        snmp_engine,
        auth_data,
        target,
        context_data,
        var_bind,
        **kwargs,
    ):
        base_oid = _extract_oid(var_bind)
        for oid, val in table.get(base_oid, []):
            yield (None, 0, 0, ((ObjectIdentifier(oid), val),))

    return _walk


class TestVSOLParsers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (OctetString("-19.45"), -19.45),
            (OctetString("-19.45 dBm"), -19.45),
            (OctetString("+2.15 dBm"), 2.15),
            (OctetString("42.50 C"), 42.5),
            (OctetString("12.34 mA"), 12.34),
            (OctetString("0.00"), 0.0),
            (42.5, 42.5),
            (OctetString("N/A"), None),
            (OctetString("n/a"), None),
            (OctetString("--"), None),
            (OctetString(""), None),
            (OctetString("NONE"), None),
            (None, None),
            (NoSuchInstance(), None),
            (NoSuchObject(), None),
            (EndOfMibView(), None),
        ],
    )
    def test_parse_vsol_float(self, raw: Any, expected: float | None) -> None:
        assert parse_vsol_float(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (OctetString("1.70 mW (2.31 dBm)"), 2.31),
            (OctetString("0.01 mW (-19.55 dBm)"), -19.55),
            (OctetString("-19.45 dBm"), -19.45),
            (OctetString("-19.45"), -19.45),
            (OctetString("N/A"), None),
            (OctetString("--"), None),
            (NoSuchInstance(), None),
            (None, None),
        ],
    )
    def test_parse_vsol_power_dbm(self, raw: Any, expected: float | None) -> None:
        assert parse_vsol_power_dbm(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (OctetString("3.31"), 3310.0),
            (OctetString("3.30 V"), 3300.0),
            (OctetString("3300"), 3300.0),
            (OctetString("N/A"), None),
            (NoSuchInstance(), None),
        ],
    )
    def test_parse_vsol_voltage_mv(self, raw: Any, expected: float | None) -> None:
        assert parse_vsol_voltage_mv(raw) == expected


class TestVSOLEPONDriver:
    async def test_fetch_pon_ports(self) -> None:
        table = {
            _OID_PON_PORT_DESCR: [
                (f"{_OID_PON_PORT_DESCR}.1", OctetString("EPON0/1")),
                (f"{_OID_PON_PORT_DESCR}.2", OctetString("")),
            ],
            _OID_PON_PORT_ADMIN_STATUS: [
                (f"{_OID_PON_PORT_ADMIN_STATUS}.1", Integer32(1)),
                (f"{_OID_PON_PORT_ADMIN_STATUS}.2", Integer32(0)),
            ],
            _OID_PON_PORT_LINK_STATUS: [
                (f"{_OID_PON_PORT_LINK_STATUS}.1", Integer32(1)),
                (f"{_OID_PON_PORT_LINK_STATUS}.2", Integer32(0)),
            ],
            _OID_PON_SFP_VOLTAGE: [
                (f"{_OID_PON_SFP_VOLTAGE}.1", OctetString("3.31 V")),
                (f"{_OID_PON_SFP_VOLTAGE}.2", OctetString("--")),
            ],
            _OID_PON_SFP_BIAS: [
                (f"{_OID_PON_SFP_BIAS}.1", OctetString("16.20 mA")),
            ],
            _OID_PON_SFP_TX_POWER: [
                (f"{_OID_PON_SFP_TX_POWER}.1", OctetString("4.52 dBm")),
            ],
        }
        drv = VSOLEPONDriver("127.0.0.1", community="public")
        with (
            patch("olt_auto.drivers.vsol_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            ports = await drv.fetch_pon_ports()

        assert ports == [
            PonPortRecord(
                card_index=0,
                port_index=1,
                port_name="EPON0/1",
                port_type="ge-epon",
                admin_status="enable",
                oper_status="up",
                max_onu_support=None,
                up_onu_count=None,
                tx_power_dbm=4.52,
                rx_power_dbm=None,
                bias_ma=16.2,
                vcc_mv=3310.0,
            ),
            PonPortRecord(
                card_index=0,
                port_index=2,
                port_name="PON 0/2",
                port_type="ge-epon",
                admin_status="disable",
                oper_status="down",
                max_onu_support=None,
                up_onu_count=None,
                tx_power_dbm=None,
                rx_power_dbm=None,
                bias_ma=None,
                vcc_mv=None,
            ),
        ]

    async def test_fetch_all_onus(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 1)
        dev2 = pack_device_index(1, 0, 2, 3)
        table = {
            _OID_ONU_MAC: [
                (f"{_OID_ONU_MAC}.1.1", OctetString(bytes.fromhex("001122334455"))),
                (f"{_OID_ONU_MAC}.2.3", OctetString("AA-BB-CC-DD-EE-FF")),
            ],
            _OID_ONU_DESCR: [
                (f"{_OID_ONU_DESCR}.1.1", OctetString("Client-1")),
                (f"{_OID_ONU_DESCR}.2.3", OctetString("N/A")),
            ],
            _OID_ONU_LINE_STATUS: [
                (f"{_OID_ONU_LINE_STATUS}.1.1", Integer32(1)),
                (f"{_OID_ONU_LINE_STATUS}.2.3", Integer32(0)),
            ],
            _OID_ONU_DISTANCE: [
                (f"{_OID_ONU_DISTANCE}.1.1", Integer32(950)),
                (f"{_OID_ONU_DISTANCE}.2.3", Integer32(0)),
            ],
            _OID_ONU_LLID: [
                (f"{_OID_ONU_LLID}.1.1", Integer32(1)),
            ],
            _OID_ONU_SN_ID: [
                (f"{_OID_ONU_SN_ID}.1.1", OctetString("VSOL123456")),
            ],
            _OID_ONU_TEMP: [
                (f"{_OID_ONU_TEMP}.1.1", OctetString("41.25 C")),
                (f"{_OID_ONU_TEMP}.2.3", OctetString("--")),
            ],
            _OID_ONU_VOLTAGE: [
                (f"{_OID_ONU_VOLTAGE}.1.1", OctetString("3.29")),
            ],
            _OID_ONU_BIAS: [
                (f"{_OID_ONU_BIAS}.1.1", OctetString("11.50 mA")),
            ],
            _OID_ONU_TX_POWER: [
                (f"{_OID_ONU_TX_POWER}.1.1", OctetString("1.70 mW (2.31 dBm)")),
            ],
            _OID_ONU_RX_POWER: [
                (f"{_OID_ONU_RX_POWER}.1.1", OctetString("0.01 mW (-19.55 dBm)")),
            ],
        }
        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.vsol_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            onus = await drv.fetch_all_onus()

        assert onus == [
            OnuRecord(
                device_index=dev1,
                card_index=0,
                pon_index=1,
                onu_num=1,
                onu_mac="00:11:22:33:44:55",
                onu_sn="VSOL123456",
                llid_id=1,
                name="Client-1",
                oper_status="up",
                distance_m=950,
                rx_power_dbm=-19.55,
                tx_power_dbm=2.31,
                olt_rx_power_dbm=None,
                bias_ma=11.5,
                voltage_mv=3290.0,
                temperature_c=41.25,
            ),
            OnuRecord(
                device_index=dev2,
                card_index=0,
                pon_index=2,
                onu_num=3,
                onu_mac="aa:bb:cc:dd:ee:ff",
                onu_sn=None,
                llid_id=None,
                name=None,
                oper_status="down",
                distance_m=0,
                rx_power_dbm=None,
                tx_power_dbm=None,
                olt_rx_power_dbm=None,
                bias_ma=None,
                voltage_mv=None,
                temperature_c=None,
            ),
        ]

    async def test_fetch_mac_bindings(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 4)
        table = {
            _OID_ONU_MAC_VLAN: [
                (f"{_OID_ONU_MAC_VLAN}.1.4.1", Integer32(100)),
                (f"{_OID_ONU_MAC_VLAN}.1.4.2", Integer32(200)),
            ],
            _OID_ONU_MAC_ADDR: [
                (
                    f"{_OID_ONU_MAC_ADDR}.1.4.1",
                    OctetString(bytes.fromhex("112233445566")),
                ),
                (f"{_OID_ONU_MAC_ADDR}.1.4.2", OctetString("AA:BB:CC:11:22:33")),
            ],
        }
        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.vsol_epon.bulk_walk_cmd", side_effect=_fake_walk(table)),
            patch("olt_auto.drivers.vsol_epon.walk_cmd", side_effect=_fake_getnext_walk({})),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            bindings = await drv.fetch_mac_bindings()

        assert bindings == [
            MacBindingRecord(
                device_index=dev1,
                learned_mac="11:22:33:44:55:66",
                vlan_id=100,
                uni_port=None,
                source="onu_mac_table",
            ),
            MacBindingRecord(
                device_index=dev1,
                learned_mac="aa:bb:cc:11:22:33",
                vlan_id=200,
                uni_port=None,
                source="onu_mac_table",
            ),
        ]

    async def test_fetch_mac_bindings_mac_addr_table_fallback(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 76)
        switch_table = {
            _OID_SWITCH_MAC_VLAN: [
                (f"{_OID_SWITCH_MAC_VLAN}.1", Integer32(101)),
                (f"{_OID_SWITCH_MAC_VLAN}.2", Integer32(102)),
                (f"{_OID_SWITCH_MAC_VLAN}.3", Integer32(103)),
                (f"{_OID_SWITCH_MAC_VLAN}.4", Integer32(104)),
            ],
            _OID_SWITCH_MAC_PORT_ID: [
                (f"{_OID_SWITCH_MAC_PORT_ID}.1", OctetString("EPON0/1:76")),
                (f"{_OID_SWITCH_MAC_PORT_ID}.2", OctetString("GE1")),
                (f"{_OID_SWITCH_MAC_PORT_ID}.3", OctetString("CPU")),
                (f"{_OID_SWITCH_MAC_PORT_ID}.4", OctetString("EPON0/2")),
            ],
            _OID_SWITCH_MAC_ADDR: [
                (f"{_OID_SWITCH_MAC_ADDR}.1", OctetString(bytes.fromhex("aabbccddeeff"))),
                (f"{_OID_SWITCH_MAC_ADDR}.2", OctetString(bytes.fromhex("112233445566"))),
                (f"{_OID_SWITCH_MAC_ADDR}.3", OctetString(bytes.fromhex("223344556677"))),
                (f"{_OID_SWITCH_MAC_ADDR}.4", OctetString(bytes.fromhex("334455667788"))),
            ],
        }
        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch(
                "olt_auto.drivers.vsol_epon.bulk_walk_cmd",
                side_effect=AssertionError("onuMacTable must be skipped when macAddrTable has rows"),
            ),
            patch(
                "olt_auto.drivers.vsol_epon.walk_cmd",
                side_effect=_fake_getnext_walk(switch_table),
            ),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            bindings = await drv.fetch_mac_bindings()

        assert bindings == [
            MacBindingRecord(
                device_index=dev1,
                learned_mac="aa:bb:cc:dd:ee:ff",
                vlan_id=101,
                uni_port=None,
                source="mac_addr_table",
            ),
        ]

    async def test_fetch_mac_bindings_tolerates_onu_mac_table_timeout(self) -> None:
        async def _timeout_walk(*args, **kwargs):
            yield ("No SNMP response received before timeout", 0, 0, ())

        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.vsol_epon.bulk_walk_cmd", side_effect=_timeout_walk),
            patch("olt_auto.drivers.vsol_epon.walk_cmd", side_effect=_timeout_walk),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
            pytest.raises(VSOLSNMPError, match="No SNMP response"),
        ):
            await drv.fetch_mac_bindings()

    async def test_optional_column_timeouts_do_not_fail_pon_ports_or_mac_bindings(self) -> None:
        dev1 = pack_device_index(1, 0, 1, 76)

        async def _pon_walk(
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
            if base_oid in (_OID_PON_SFP_VOLTAGE, _OID_PON_PORT_DESCR):
                yield ("No SNMP response received before timeout", 0, 0, ())
                return
            if base_oid == _OID_PON_PORT_LINK_STATUS:
                yield (None, 0, 0, ((ObjectIdentifier(f"{base_oid}.1"), Integer32(1)),))

        async def _mac_getnext(snmp_engine, auth_data, target, context_data, var_bind, **kwargs):
            base_oid = _extract_oid(var_bind)
            if base_oid == _OID_SWITCH_MAC_VLAN:
                yield ("No SNMP response received before timeout", 0, 0, ())
                return
            if base_oid == _OID_SWITCH_MAC_PORT_ID:
                yield (None, 0, 0, ((ObjectIdentifier(f"{base_oid}.1"), OctetString("EPON0/1:76")),))
            elif base_oid == _OID_SWITCH_MAC_ADDR:
                yield (
                    None,
                    0,
                    0,
                    ((ObjectIdentifier(f"{base_oid}.1"), OctetString(bytes.fromhex("aabbccddeeff"))),),
                )

        drv = VSOLEPONDriver("127.0.0.1", inter_walk_delay=0.0)
        with (
            patch("olt_auto.drivers.vsol_epon.bulk_walk_cmd", side_effect=_pon_walk),
            patch("olt_auto.drivers.vsol_epon.walk_cmd", side_effect=_mac_getnext),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            ports = await drv.fetch_pon_ports()
            bindings = await drv.fetch_mac_bindings()

        assert ports == [
            PonPortRecord(
                card_index=0,
                port_index=1,
                port_name="PON 0/1",
                port_type="ge-epon",
                admin_status="unknown",
                oper_status="up",
                max_onu_support=None,
                up_onu_count=None,
                tx_power_dbm=None,
                rx_power_dbm=None,
                bias_ma=None,
                vcc_mv=None,
            )
        ]
        assert bindings == [
            MacBindingRecord(
                device_index=dev1,
                learned_mac="aa:bb:cc:dd:ee:ff",
                vlan_id=None,
                uni_port=None,
                source="mac_addr_table",
            )
        ]

    async def test_fetch_onu_optical_power_uses_targeted_get_only(self) -> None:
        dev1 = pack_device_index(1, 0, 3, 12)
        expected_oids = [
            f"{_OID_ONU_TEMP}.3.12",
            f"{_OID_ONU_VOLTAGE}.3.12",
            f"{_OID_ONU_BIAS}.3.12",
            f"{_OID_ONU_TX_POWER}.3.12",
            f"{_OID_ONU_RX_POWER}.3.12",
        ]
        captured_oids: list[str] = []

        async def _fake_get(snmp_engine, auth_data, target, context_data, *var_binds):
            for vb in var_binds:
                captured_oids.append(_extract_oid(vb))
            return (
                None,
                0,
                0,
                (
                    (ObjectIdentifier(f"{_OID_ONU_TEMP}.3.12"), OctetString("40.10 C")),
                    (ObjectIdentifier(f"{_OID_ONU_VOLTAGE}.3.12"), OctetString("3.32 V")),
                    (ObjectIdentifier(f"{_OID_ONU_BIAS}.3.12"), OctetString("13.40 mA")),
                    (ObjectIdentifier(f"{_OID_ONU_TX_POWER}.3.12"), OctetString("1.70 mW (2.31 dBm)")),
                    (ObjectIdentifier(f"{_OID_ONU_RX_POWER}.3.12"), OctetString("0.01 mW (-19.55 dBm)")),
                ),
            )

        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.vsol_epon.get_cmd", side_effect=_fake_get),
            patch(
                "olt_auto.drivers.vsol_epon.bulk_walk_cmd",
                side_effect=AssertionError("bulk_walk_cmd must not be called"),
            ),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
        ):
            record = await drv.fetch_onu_optical_power(dev1)

        assert captured_oids == expected_oids
        assert record == OnuRecord(
            device_index=dev1,
            card_index=0,
            pon_index=3,
            onu_num=12,
            onu_mac="",
            rx_power_dbm=-19.55,
            tx_power_dbm=2.31,
            olt_rx_power_dbm=None,
            bias_ma=13.4,
            voltage_mv=3320.0,
            temperature_c=40.1,
        )

    async def test_snmp_error_raises_vsol_snmp_error(self) -> None:
        async def _fake_get_error(snmp_engine, auth_data, target, context_data, *var_binds):
            return ("No SNMP response received before timeout", 0, 0, ())

        drv = VSOLEPONDriver("127.0.0.1")
        with (
            patch("olt_auto.drivers.vsol_epon.get_cmd", side_effect=_fake_get_error),
            patch("olt_auto.drivers.vsol_epon.UdpTransportTarget.create", new=AsyncMock()),
            pytest.raises(VSOLSNMPError, match="No SNMP response"),
        ):
            await drv.fetch_onu_optical_power(pack_device_index(1, 0, 1, 1))

    def test_snmp_engine_recreated_across_asyncio_run_calls(self) -> None:
        drv = VSOLEPONDriver("127.0.0.1")
        engines: list[Any] = []

        async def _grab_engine() -> None:
            engines.append(drv._get_snmp_engine())

        asyncio.run(_grab_engine())
        asyncio.run(_grab_engine())

        assert len(engines) == 2
        assert engines[0] is not engines[1]


class TestVSOLRegistry:
    def test_vsol_epon_registered(self) -> None:
        assert "vsol_epon" in list_supported_brands()
        drv = get_driver("VSOL EPON", host="192.168.1.10", port=161, community="public")
        assert isinstance(drv, VSOLEPONDriver)
        assert isinstance(drv, BaseOLTDriver)
        assert drv.host == "192.168.1.10"
