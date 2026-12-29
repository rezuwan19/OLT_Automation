"""Unit tests for the HSGQ-XE04R EPON OLT driver and registry integration."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from olt_auto.drivers import (
    HSGQEPONDriver,
    HSGQSNMPError,
    decode_hsgq_index,
    encode_hsgq_index,
    get_driver,
    list_supported_brands,
    scale_hsgq_centi,
    scale_hsgq_voltage_mv,
)
from olt_auto.drivers.hsgq_epon import (
    _OID_DDM_BIAS,
    _OID_DDM_RX_POWER,
    _OID_DDM_TEMP,
    _OID_DDM_TX_POWER,
    _OID_DDM_VOLTAGE,
    _OID_IF_DESCR,
    _OID_IF_OPER_STATUS,
    _OID_ONU_DISTANCE,
    _OID_ONU_LLID,
    _OID_ONU_MAC,
    _OID_ONU_NAME,
    _OID_ONU_OPER_STATUS,
    _OID_PORT_NAME,
)
from olt_auto.telegram.parser import parse_add_olt_args


class _FakeOctets:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def asOctets(self) -> bytes:
        return self._raw


class TestHSGQIndexAndScaling:
    def test_encode_and_decode_index(self) -> None:
        assert encode_hsgq_index(1, 0) == 16777472
        assert encode_hsgq_index(2, 0) == 16777728
        assert encode_hsgq_index(1, 5) == 16777477
        assert encode_hsgq_index(2, 4) == 16777732

        assert decode_hsgq_index(16777472) == (1, 0)
        assert decode_hsgq_index(16777477) == (1, 5)
        assert decode_hsgq_index(16777732) == (2, 4)

    def test_index_validation(self) -> None:
        with pytest.raises(ValueError):
            encode_hsgq_index(-1, 1)
        with pytest.raises(ValueError):
            encode_hsgq_index(1, 256)
        with pytest.raises(ValueError):
            decode_hsgq_index(100)

    def test_scaling_and_sentinels(self) -> None:
        assert scale_hsgq_centi(-1661, low_exclusive=-6000, high_exclusive=0) == -16.61
        assert scale_hsgq_centi(232, low_exclusive=-5000, high_exclusive=5000) == 2.32
        assert scale_hsgq_centi(2100, low_exclusive=-4000, high_exclusive=12000) == 21.0
        assert scale_hsgq_centi(-2147483648, low_exclusive=-6000, high_exclusive=0) is None
        assert scale_hsgq_centi(0, low_exclusive=-6000, high_exclusive=0) is None
        assert scale_hsgq_centi(-6000, low_exclusive=-6000, high_exclusive=0) is None
        assert scale_hsgq_voltage_mv(330) == 3300.0
        assert scale_hsgq_voltage_mv(0) is None


class TestHSGQEPONDriver:
    @pytest.mark.asyncio
    async def test_fetch_pon_ports_and_sfp_ddm(self) -> None:
        driver = HSGQEPONDriver(host="10.0.0.10", port=161, community="public")
        pon1_idx = encode_hsgq_index(1, 0)
        pon2_idx = encode_hsgq_index(2, 0)

        walk_data: dict[str, list[tuple[tuple[int, ...], Any]]] = {
            _OID_PORT_NAME: [
                ((pon1_idx,), "PON1"),
                ((pon2_idx,), "PON2"),
                ((16778496,), "GE1"),
                ((16779520,), "XGE1"),
            ],
            _OID_IF_DESCR: [
                ((1,), "PON01"),
                ((2,), "PON02"),
                ((5,), "GE01"),
            ],
            _OID_IF_OPER_STATUS: [
                ((1,), 1),
                ((2,), 2),
            ],
        }

        async def _fake_walk(base_oid: str) -> list[tuple[tuple[int, ...], Any]]:
            return walk_data.get(base_oid, [])

        async def _fake_get(oids: list[str]) -> dict[str, Any]:
            if f"{pon1_idx}.65535.65535" in oids[0]:
                return {
                    f"{_OID_DDM_RX_POWER}.{pon1_idx}.65535.65535": -2147483648,
                    f"{_OID_DDM_TX_POWER}.{pon1_idx}.65535.65535": 750,
                    f"{_OID_DDM_BIAS}.{pon1_idx}.65535.65535": 2500,
                    f"{_OID_DDM_VOLTAGE}.{pon1_idx}.65535.65535": 331,
                }
            return {}

        with (
            patch.object(driver, "_walk_column", side_effect=_fake_walk),
            patch.object(driver, "_get_oids", side_effect=_fake_get),
        ):
            ports = await driver.fetch_pon_ports()

        assert len(ports) == 2
        assert ports[0].port_index == 1
        assert ports[0].port_name == "PON1"
        assert ports[0].oper_status == "up"
        assert ports[0].tx_power_dbm == 7.5
        assert ports[0].rx_power_dbm is None
        assert ports[0].bias_ma == 25.0
        assert ports[0].vcc_mv == 3310.0
        assert ports[1].port_index == 2
        assert ports[1].oper_status == "down"

    @pytest.mark.asyncio
    async def test_fetch_all_onus_filters_sfp_and_parses_ddm(self) -> None:
        driver = HSGQEPONDriver(host="10.0.0.10", port=161, community="public")
        onu_idx = encode_hsgq_index(1, 5)  # 16777477
        pon1_idx = encode_hsgq_index(1, 0)  # 16777472 (SFP row should be skipped)

        walk_data: dict[str, list[tuple[tuple[int, ...], Any]]] = {
            _OID_ONU_MAC: [((onu_idx,), _FakeOctets(bytes.fromhex("826612609b80")))],
            _OID_ONU_OPER_STATUS: [((onu_idx,), 1)],
            _OID_ONU_NAME: [((onu_idx,), "ONU01/05")],
            _OID_ONU_DISTANCE: [((onu_idx,), 108)],
            _OID_ONU_LLID: [((onu_idx,), 5)],
            _OID_DDM_RX_POWER: [
                ((pon1_idx, 65535, 65535), -1000),
                ((onu_idx, 0, 0), -1661),
            ],
            _OID_DDM_TX_POWER: [((onu_idx, 0, 0), 232)],
            _OID_DDM_BIAS: [((onu_idx, 0, 0), 1250)],
            _OID_DDM_VOLTAGE: [((onu_idx, 0, 0), 330)],
            _OID_DDM_TEMP: [((onu_idx, 0, 0), 2100)],
        }

        async def _fake_walk(base_oid: str) -> list[tuple[tuple[int, ...], Any]]:
            return walk_data.get(base_oid, [])

        with patch.object(driver, "_walk_column", side_effect=_fake_walk):
            onus = await driver.fetch_all_onus()

        assert len(onus) == 1
        onu = onus[0]
        assert onu.device_index == 16777477
        assert onu.pon_index == 1
        assert onu.onu_num == 5
        assert onu.onu_mac == "82:66:12:60:9b:80"
        assert onu.onu_sn == "826612609b80"
        assert onu.name == "ONU01/05"
        assert onu.oper_status == "up"
        assert onu.distance_m == 108
        assert onu.llid_id == 5
        assert onu.rx_power_dbm == -16.61
        assert onu.tx_power_dbm == 2.32
        assert onu.bias_ma == 12.5
        assert onu.voltage_mv == 3300.0
        assert onu.temperature_c == 21.0

    @pytest.mark.asyncio
    async def test_fetch_onu_optical_power_targeted_get(self) -> None:
        driver = HSGQEPONDriver(host="10.0.0.10", port=161, community="public")
        idx = encode_hsgq_index(1, 5)
        expected_oids = [
            f"{_OID_DDM_RX_POWER}.{idx}.0.0",
            f"{_OID_DDM_TX_POWER}.{idx}.0.0",
            f"{_OID_DDM_BIAS}.{idx}.0.0",
            f"{_OID_DDM_VOLTAGE}.{idx}.0.0",
            f"{_OID_DDM_TEMP}.{idx}.0.0",
        ]

        mock_get = AsyncMock(
            return_value={
                expected_oids[0]: -1661,
                expected_oids[1]: 232,
                expected_oids[2]: 1100,
                expected_oids[3]: 328,
                expected_oids[4]: 2100,
            }
        )
        with patch.object(driver, "_get_oids", mock_get):
            rec = await driver.fetch_onu_optical_power(idx)

        mock_get.assert_awaited_once_with(expected_oids)
        assert rec.pon_index == 1
        assert rec.onu_num == 5
        assert rec.rx_power_dbm == -16.61
        assert rec.tx_power_dbm == 2.32
        assert rec.bias_ma == 11.0
        assert rec.voltage_mv == 3280.0
        assert rec.temperature_c == 21.0

    @pytest.mark.asyncio
    async def test_fetch_mac_bindings_snmp_only_returns_empty(self) -> None:
        driver = HSGQEPONDriver(host="10.0.0.10")
        assert await driver.fetch_mac_bindings() == []

    @pytest.mark.asyncio
    async def test_fetch_mac_bindings_hybrid_web_api(self) -> None:
        driver = HSGQEPONDriver(
            host="10.0.0.10",
            web_port=443,
            web_username="admin",
            web_password="secret",
        )
        login_resp = MagicMock()
        login_resp.headers = {"X-Token": "tok-123"}
        login_resp.raise_for_status = MagicMock()

        mac_resp = MagicMock()
        mac_resp.status_code = 200
        mac_resp.json.return_value = {
            "data": [
                {"port_id": 1, "onu_id": 5, "macaddr": "0C:EF:15:A1:C4:DA", "vlan_id": 1445},
                {"port_id": 0, "onu_id": 0, "macaddr": "AA:BB:CC:DD:EE:FF", "vlan_id": 1},
            ]
        }

        fake_client = AsyncMock()
        fake_client.post.return_value = login_resp
        fake_client.get.return_value = mac_resp
        fake_cm = AsyncMock()
        fake_cm.__aenter__.return_value = fake_client

        with patch("olt_auto.drivers.hsgq_epon.httpx.AsyncClient", return_value=fake_cm):
            bindings = await driver.fetch_mac_bindings()

        assert len(bindings) == 1
        assert bindings[0].device_index == encode_hsgq_index(1, 5)
        assert bindings[0].learned_mac == "0c:ef:15:a1:c4:da"
        assert bindings[0].vlan_id == 1445
        assert bindings[0].source == "hsgq_web_api"

    @pytest.mark.asyncio
    async def test_snmp_error_raises_hsgq_snmp_error(self) -> None:
        driver = HSGQEPONDriver(host="10.0.0.10")

        async def _fake_get_cmd(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
            return ("No SNMP response received before timeout", 0, 0, [])

        with (
            patch("olt_auto.drivers.hsgq_epon.get_cmd", side_effect=_fake_get_cmd),
            pytest.raises(HSGQSNMPError),
        ):
            await driver.fetch_onu_optical_power(encode_hsgq_index(1, 5))


class TestHSGQRegistryAndTelegramAlias:
    def test_hsgq_registered_and_telegram_aliases(self) -> None:
        assert "hsgq_epon" in list_supported_brands()
        drv = get_driver("hsgq_epon", host="10.0.0.10")
        assert isinstance(drv, HSGQEPONDriver)

        parsed1 = parse_add_olt_args(["HSGQ-1", "HSGQ", "10.0.0.10", "161", "public"])
        assert parsed1.brand == "hsgq_epon"
        parsed2 = parse_add_olt_args(["HSGQ-2", "HSGQ-XE04R", "10.0.0.11"])
        assert parsed2.brand == "hsgq_epon"
