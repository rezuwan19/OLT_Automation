"""Unit tests for MikroTikClient and MAC address normalization."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest
import routeros_api.exceptions

from olt_auto.mikrotik import (
    MikroTikClient,
    MikroTikConnectionError,
    PPPSessionInfo,
    normalize_mac,
    parse_vlan_from_interface,
)


class TestNormalizeMac:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("aa:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF"),
            ("AA:BB:CC:DD:EE:FF", "AA:BB:CC:DD:EE:FF"),
            ("aa-bb-cc-dd-ee-ff", "AA:BB:CC:DD:EE:FF"),
            ("aabb.ccdd.eeff", "AA:BB:CC:DD:EE:FF"),
            ("aabbccddeeff", "AA:BB:CC:DD:EE:FF"),
            ("  aA:bB-cC.dD eE:fF  ", "AA:BB:CC:DD:EE:FF"),
        ],
    )
    def test_valid_mac_formats(self, raw: str, expected: str) -> None:
        assert normalize_mac(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "aa:bb:cc:dd:ee",
            "aa:bb:cc:dd:ee:ff:00",
            "gg:hh:ii:jj:kk:ll",
            "192.168.10.50",
        ],
    )
    def test_invalid_mac_formats(self, raw: str) -> None:
        with pytest.raises(ValueError, match="Invalid MAC address"):
            normalize_mac(raw)

    def test_non_string_mac_raises(self) -> None:
        with pytest.raises(TypeError, match="Invalid MAC address"):
            normalize_mac(None)  # type: ignore[arg-type]


def _make_mock_pool(
    active_rows: list[dict[str, str]] | None = None,
    secret_rows: list[dict[str, str]] | None = None,
    vlan_rows: list[dict[str, str]] | Exception | None = None,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    """Create a mocked RouterOsApiPool, /ppp/active resource, and /ppp/secret resource."""
    active_resource = MagicMock()
    active_resource.get.return_value = active_rows or []

    secret_resource = MagicMock()
    secret_resource.get.return_value = secret_rows or []

    vlan_resource = MagicMock()
    if isinstance(vlan_rows, Exception):
        vlan_resource.get.side_effect = vlan_rows
    else:
        vlan_resource.get.return_value = vlan_rows or []

    api = MagicMock()

    def get_resource(path: str) -> MagicMock:
        if path == "/ppp/active":
            return active_resource
        if path == "/ppp/secret":
            return secret_resource
        if path == "/interface/vlan":
            return vlan_resource
        raise AssertionError(f"Unexpected resource path: {path}")

    api.get_resource.side_effect = get_resource

    pool = MagicMock()
    pool.get_api.return_value = api
    return pool, active_resource, secret_resource


class TestMikroTikClientConfig:
    def test_invalid_timeout_raises(self) -> None:
        with pytest.raises(ValueError, match="timeout must be positive"):
            MikroTikClient(timeout=0)


class TestResolveByUsername:
    def test_active_pppoe_session_found(self) -> None:
        pool, active_res, secret_res = _make_mock_pool(
            active_rows=[
                {
                    "name": "alice",
                    "service": "pppoe",
                    "caller-id": "aa-bb-cc-11-22-33",
                    "address": "10.10.0.25",
                    "uptime": "1d02h30m",
                }
            ]
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool) as pool_cls:
            client = MikroTikClient(host="10.0.0.1", port=8728, username="u", password="p", timeout=5.0)
            result = client.resolve_by_username("alice")

        pool_cls.assert_called_once_with(
            host="10.0.0.1",
            username="u",
            password="p",
            port=8728,
            plaintext_login=True,
            use_ssl=False,
        )
        pool.set_timeout.assert_called_once_with(5.0)
        pool.disconnect.assert_called_once()
        active_res.get.assert_called_once_with(service="pppoe", name="alice")
        secret_res.get.assert_not_called()

        assert result == PPPSessionInfo(
            username="alice",
            mac_address="AA:BB:CC:11:22:33",
            ip_address="10.10.0.25",
            uptime="1d02h30m",
            online=True,
            source="ppp_active",
            service="pppoe",
        )

    def test_offline_fallback_uses_last_caller_id_first(self) -> None:
        pool, active_res, secret_res = _make_mock_pool(
            active_rows=[],
            secret_rows=[
                {
                    "name": "bob",
                    "service": "pppoe",
                    "last-caller-id": "1122.3344.5566",
                    "caller-id": "aa:bb:cc:dd:ee:ff",
                    "remote-address": "10.10.0.99",
                }
            ],
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            result = MikroTikClient().resolve_by_username("bob")

        active_res.get.assert_called_once_with(service="pppoe", name="bob")
        secret_res.get.assert_called_once_with(name="bob")
        pool.disconnect.assert_called_once()

        assert result == PPPSessionInfo(
            username="bob",
            mac_address="11:22:33:44:55:66",
            ip_address="10.10.0.99",
            uptime=None,
            online=False,
            source="ppp_secret",
            service="pppoe",
        )

    def test_offline_fallback_uses_caller_id_when_no_last_caller_id(self) -> None:
        pool, _, _ = _make_mock_pool(
            active_rows=[],
            secret_rows=[
                {
                    "name": "carol",
                    "service": "any",
                    "caller-id": "00:11:22:33:44:55",
                }
            ],
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            result = MikroTikClient().resolve_by_username("carol")

        assert result is not None
        assert result.mac_address == "00:11:22:33:44:55"
        assert result.online is False
        assert result.source == "ppp_secret"

    def test_offline_secret_with_non_pppoe_service_or_missing_mac_returns_none(self) -> None:
        pool, _, _ = _make_mock_pool(
            active_rows=[],
            secret_rows=[
                {"name": "vpn_user", "service": "l2tp", "last-caller-id": "00:11:22:33:44:55"},
                {"name": "unlocked", "service": "pppoe", "caller-id": ""},
            ],
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            assert MikroTikClient().resolve_by_username("vpn_user") is None

    def test_empty_username_raises(self) -> None:
        with pytest.raises(ValueError, match="username must not be empty"):
            MikroTikClient().resolve_by_username("   ")


class TestResolveByIp:
    def test_active_pppoe_session_by_ip(self) -> None:
        pool, active_res, secret_res = _make_mock_pool(
            active_rows=[
                {
                    "name": "dave",
                    "service": "pppoe",
                    "caller-id": "de:ad:be:ef:00:01",
                    "address": "172.16.1.10",
                    "uptime": "5m12s",
                }
            ]
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            result = MikroTikClient().resolve_by_ip("172.16.1.10")

        active_res.get.assert_called_once_with(service="pppoe", address="172.16.1.10")
        secret_res.get.assert_not_called()
        assert result == PPPSessionInfo(
            username="dave",
            mac_address="DE:AD:BE:EF:00:01",
            ip_address="172.16.1.10",
            uptime="5m12s",
            online=True,
            source="ppp_active",
            service="pppoe",
        )

    def test_offline_fallback_by_remote_address(self) -> None:
        pool, active_res, secret_res = _make_mock_pool(
            active_rows=[],
            secret_rows=[
                {
                    "name": "eve",
                    "service": "pppoe",
                    "last-caller-id": "aa:bb:cc:00:11:22",
                    "remote-address": "172.16.1.99",
                }
            ],
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            result = MikroTikClient().resolve_by_ip("172.16.1.99")

        active_res.get.assert_called_once_with(service="pppoe", address="172.16.1.99")
        secret_res.get.assert_called_once_with(**{"remote-address": "172.16.1.99"})
        assert result is not None
        assert result.username == "eve"
        assert result.mac_address == "AA:BB:CC:00:11:22"
        assert result.online is False

    def test_empty_ip_raises(self) -> None:
        with pytest.raises(ValueError, match="ip_address must not be empty"):
            MikroTikClient().resolve_by_ip("")


class TestResolvePppoeAndAsync:
    def test_requires_username_or_ip(self) -> None:
        with pytest.raises(ValueError, match="Either username or ip_address"):
            MikroTikClient().resolve_pppoe()

    def test_falls_back_from_username_to_ip(self) -> None:
        client = MikroTikClient()
        expected = PPPSessionInfo(username="u1", mac_address="AA:BB:CC:DD:EE:FF", ip_address="10.0.0.2")
        with (
            patch.object(client, "resolve_by_username", return_value=None) as by_user,
            patch.object(client, "resolve_by_ip", return_value=expected) as by_ip,
        ):
            result = client.resolve_pppoe(username="u1", ip_address="10.0.0.2")

        by_user.assert_called_once_with("u1")
        by_ip.assert_called_once_with("10.0.0.2")
        assert result == expected

    def test_async_wrappers(self) -> None:
        pool, _, _ = _make_mock_pool(
            active_rows=[
                {
                    "name": "async_user",
                    "service": "pppoe",
                    "caller-id": "aa:bb:cc:dd:ee:ff",
                    "address": "10.20.30.40",
                    "uptime": "10s",
                }
            ]
        )

        async def _run() -> tuple[PPPSessionInfo | None, PPPSessionInfo | None, PPPSessionInfo | None]:
            client = MikroTikClient()
            return (
                await client.aresolve_by_username("async_user"),
                await client.aresolve_by_ip("10.20.30.40"),
                await client.aresolve_pppoe(username="async_user"),
            )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            res_user, res_ip, res_both = asyncio.run(_run())

        assert res_user is not None and res_user.mac_address == "AA:BB:CC:DD:EE:FF"
        assert res_ip is not None and res_ip.mac_address == "AA:BB:CC:DD:EE:FF"
        assert res_both is not None and res_both.mac_address == "AA:BB:CC:DD:EE:FF"


class TestErrorHandling:
    def test_connection_timeout_raises_mikrotik_connection_error_and_disconnects(self) -> None:
        pool = MagicMock()
        pool.get_api.side_effect = TimeoutError("timed out")

        with (
            patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool),
            pytest.raises(MikroTikConnectionError, match="timed out"),
        ):
            MikroTikClient(timeout=2.5).resolve_by_username("alice")

        pool.set_timeout.assert_called_once_with(2.5)
        pool.disconnect.assert_called_once()

    def test_routeros_api_query_error_raises_mikrotik_connection_error(self) -> None:
        pool, active_res, _ = _make_mock_pool()
        active_res.get.side_effect = routeros_api.exceptions.RouterOsApiCommunicationError(
            "api failure",
            b"!trap=message=failure",
        )

        with (
            patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool),
            pytest.raises(MikroTikConnectionError, match="MikroTik query failed"),
        ):
            MikroTikClient().resolve_by_ip("10.0.0.5")

        pool.disconnect.assert_called_once()


class TestParseVlanFromInterface:
    @pytest.mark.parametrize(
        ("iface", "expected"),
        [
            ("vlan101", 101),
            ("vlan-202", 202),
            ("VLAN_303", 303),
            ("ether1.404", 404),
            ("sfp-sfpplus1.1050", 1050),
            ("<pppoe-alice>", None),
            ("vlan5000", None),
            (None, None),
        ],
    )
    def test_regex_vlan_parsing(self, iface: str | None, expected: int | None) -> None:
        assert parse_vlan_from_interface(iface) == expected

    def test_vlan_map_takes_precedence(self) -> None:
        assert parse_vlan_from_interface("custom-uplink", {"custom-uplink": 777}) == 777


class TestFetchAllPppoeUsers:
    def test_merges_active_and_secret_and_maps_vlan(self) -> None:
        pool, active_res, secret_res = _make_mock_pool(
            active_rows=[
                {
                    "name": "alice",
                    "service": "pppoe",
                    "caller-id": "aa-bb-cc-11-22-33",
                    "address": "10.10.0.10",
                    "uptime": "2h",
                    "interface": "bridge-knd",
                }
            ],
            secret_rows=[
                {
                    "name": "alice",
                    "service": "pppoe",
                    "last-caller-id": "aa:bb:cc:11:22:33",
                    "remote-address": "10.10.0.10",
                },
                {
                    "name": "bob",
                    "service": "pppoe",
                    "last-caller-id": "1122.3344.5566",
                    "interface": "ether1.205",
                },
                {
                    "name": "carol",
                    "service": "any",
                    "caller-id": "",
                },
                {
                    "name": "l2tp_user",
                    "service": "l2tp",
                    "caller-id": "00:11:22:33:44:55",
                },
            ],
            vlan_rows=[{"name": "bridge-knd", "vlan-id": "101"}],
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            users = MikroTikClient().fetch_all_pppoe_users()

        active_res.get.assert_called_once_with(service="pppoe")
        secret_res.get.assert_called_once_with()
        pool.disconnect.assert_called_once()

        by_name = {u.username: u for u in users}
        assert set(by_name) == {"alice", "bob", "carol"}
        assert by_name["alice"].online is True
        assert by_name["alice"].mac_address == "AA:BB:CC:11:22:33"
        assert by_name["alice"].vlan_id == 101
        assert by_name["bob"].online is False
        assert by_name["bob"].mac_address == "11:22:33:44:55:66"
        assert by_name["bob"].vlan_id == 205
        assert by_name["carol"].online is False
        assert by_name["carol"].mac_address is None

    def test_interface_vlan_permission_error_is_ignored(self) -> None:
        pool, _, _ = _make_mock_pool(
            active_rows=[
                {
                    "name": "alice",
                    "service": "pppoe",
                    "caller-id": "aa:bb:cc:dd:ee:ff",
                    "interface": "vlan150",
                }
            ],
            vlan_rows=routeros_api.exceptions.RouterOsApiCommunicationError(
                "not enough permissions",
                b"!trap=message=not enough permissions",
            ),
        )

        with patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool):
            users = asyncio.run(MikroTikClient().afetch_all_pppoe_users())

        assert len(users) == 1
        assert users[0].vlan_id == 150

    def test_bulk_fetch_error_raises_mikrotik_connection_error(self) -> None:
        pool, active_res, _ = _make_mock_pool()
        active_res.get.side_effect = TimeoutError("bulk timeout")

        with (
            patch("olt_auto.mikrotik.client.routeros_api.RouterOsApiPool", return_value=pool),
            pytest.raises(MikroTikConnectionError, match="bulk PPPoE fetch failed"),
        ):
            MikroTikClient().fetch_all_pppoe_users()

        pool.disconnect.assert_called_once()
