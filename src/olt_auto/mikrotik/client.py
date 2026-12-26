"""MikroTik RouterOS API client for resolving PPPoE sessions to MAC addresses."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import routeros_api
import routeros_api.exceptions

from olt_auto.config import settings

logger = logging.getLogger(__name__)

_HEX_12_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
_MAC_SEPARATORS_RE = re.compile(r"[:\-\.\s]")
_ALLOWED_SECRET_SERVICES = {"", "pppoe", "any"}
_VLAN_IFACE_RE = re.compile(r"(?:vlan[-_]?(\d{1,4})|\.(\d{1,4})(?:$|[^\d]))", re.IGNORECASE)


class MikroTikError(Exception):
    """Base exception for MikroTik client errors."""


class MikroTikConnectionError(MikroTikError):
    """Raised when connecting to or querying the MikroTik RouterOS API fails."""


@dataclass(slots=True)
class PPPSessionInfo:
    """Normalized PPPoE subscriber session or secret record from MikroTik."""

    username: str
    mac_address: str | None = None
    ip_address: str | None = None
    uptime: str | None = None
    online: bool = True
    source: str = "ppp_active"
    service: str = "pppoe"
    interface_name: str | None = None
    vlan_id: int | None = None


def normalize_mac(mac: str) -> str:
    """Normalize a MAC address to uppercase colon-separated AA:BB:CC:DD:EE:FF."""
    if not isinstance(mac, str):
        raise TypeError(f"Invalid MAC address: {mac!r}")
    cleaned = _MAC_SEPARATORS_RE.sub("", mac.strip())
    if not _HEX_12_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    upper = cleaned.upper()
    return ":".join(upper[i : i + 2] for i in range(0, 12, 2))


def parse_vlan_from_interface(
    interface_name: str | None,
    vlan_map: dict[str, int] | None = None,
) -> int | None:
    """Extract a 802.1Q VLAN ID (1..4094) from /interface/vlan map or interface name."""
    if not interface_name or not isinstance(interface_name, str):
        return None
    name = interface_name.strip()
    if not name:
        return None
    if vlan_map:
        mapped = vlan_map.get(name) or vlan_map.get(name.lower())
        if mapped is not None and 1 <= mapped <= 4094:
            return mapped
    match = _VLAN_IFACE_RE.search(name)
    if not match:
        return None
    raw_vid = match.group(1) or match.group(2)
    vid = int(raw_vid)
    return vid if 1 <= vid <= 4094 else None


def _try_normalize_mac(raw_mac: Any) -> str | None:
    """Return normalized MAC or None if empty/invalid."""
    if not raw_mac or not isinstance(raw_mac, str):
        return None
    try:
        return normalize_mac(raw_mac)
    except ValueError:
        logger.debug("Ignoring non-MAC caller-id value: %r", raw_mac)
        return None


class MikroTikClient:
    """Synchronous/async-friendly MikroTik RouterOS API client for PPPoE MAC lookup."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        use_ssl: bool | None = None,
        plaintext_login: bool = True,
        timeout: float = 10.0,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.host = host if host is not None else settings.mikrotik_host
        self.port = port if port is not None else settings.mikrotik_port
        self.username = username if username is not None else settings.mikrotik_username
        self.password = password if password is not None else settings.mikrotik_password
        self.use_ssl = use_ssl if use_ssl is not None else settings.mikrotik_use_ssl
        self.plaintext_login = plaintext_login
        self.timeout = timeout

    @contextmanager
    def _api_session(self) -> Iterator[Any]:
        """Open a RouterOS API pool with timeout and guarantee clean disconnect."""
        pool = routeros_api.RouterOsApiPool(
            host=self.host,
            username=self.username,
            password=self.password,
            port=self.port,
            plaintext_login=self.plaintext_login,
            use_ssl=self.use_ssl,
        )
        try:
            pool.set_timeout(self.timeout)
            api = pool.get_api()
            yield api
        except (routeros_api.exceptions.RouterOsApiError, OSError, TimeoutError) as exc:
            raise MikroTikConnectionError(
                f"MikroTik RouterOS API error ({self.host}:{self.port}): {exc}"
            ) from exc
        finally:
            try:
                pool.disconnect()
            except Exception:
                logger.debug("Ignoring error during RouterOS pool disconnect", exc_info=True)

    @staticmethod
    def _parse_active_rows(
        rows: list[dict[str, Any]],
        fallback_username: str | None = None,
    ) -> PPPSessionInfo | None:
        for row in rows:
            mac = _try_normalize_mac(row.get("caller-id"))
            if mac is None:
                continue
            return PPPSessionInfo(
                username=row.get("name") or fallback_username or "",
                mac_address=mac,
                ip_address=row.get("address") or None,
                uptime=row.get("uptime") or None,
                online=True,
                source="ppp_active",
                service=row.get("service") or "pppoe",
            )
        return None

    @staticmethod
    def _parse_secret_rows(
        rows: list[dict[str, Any]],
        fallback_username: str | None = None,
        fallback_ip: str | None = None,
    ) -> PPPSessionInfo | None:
        for row in rows:
            service = (row.get("service") or "").lower()
            if service not in _ALLOWED_SECRET_SERVICES:
                continue
            raw_mac = row.get("last-caller-id") or row.get("caller-id")
            mac = _try_normalize_mac(raw_mac)
            if mac is None:
                continue
            return PPPSessionInfo(
                username=row.get("name") or fallback_username or "",
                mac_address=mac,
                ip_address=row.get("remote-address") or fallback_ip,
                uptime=None,
                online=False,
                source="ppp_secret",
                service=row.get("service") or "pppoe",
            )
        return None

    def _query_with_fallback(
        self,
        *,
        active_filters: dict[str, str],
        secret_filters: dict[str, str],
        fallback_username: str | None = None,
        fallback_ip: str | None = None,
        target_label: str,
    ) -> PPPSessionInfo | None:
        with self._api_session() as api:
            try:
                active_rows = api.get_resource("/ppp/active").get(
                    service="pppoe",
                    **active_filters,
                )
                result = self._parse_active_rows(
                    active_rows,
                    fallback_username=fallback_username,
                )
                if result is not None:
                    return result

                secret_rows = api.get_resource("/ppp/secret").get(**secret_filters)
                return self._parse_secret_rows(
                    secret_rows,
                    fallback_username=fallback_username,
                    fallback_ip=fallback_ip,
                )
            except (routeros_api.exceptions.RouterOsApiError, OSError, TimeoutError) as exc:
                raise MikroTikConnectionError(
                    f"MikroTik query failed for {target_label}: {exc}"
                ) from exc

    def resolve_by_username(self, username: str) -> PPPSessionInfo | None:
        """Resolve a PPPoE username to its MAC address via /ppp/active with /ppp/secret fallback."""
        clean_username = username.strip()
        if not clean_username:
            raise ValueError("username must not be empty")

        return self._query_with_fallback(
            active_filters={"name": clean_username},
            secret_filters={"name": clean_username},
            fallback_username=clean_username,
            target_label=f"username {clean_username!r}",
        )

    def resolve_by_ip(self, ip_address: str) -> PPPSessionInfo | None:
        """Resolve a PPP IP address to its MAC address via /ppp/active with /ppp/secret fallback."""
        clean_ip = ip_address.strip()
        if not clean_ip:
            raise ValueError("ip_address must not be empty")

        return self._query_with_fallback(
            active_filters={"address": clean_ip},
            secret_filters={"remote-address": clean_ip},
            fallback_ip=clean_ip,
            target_label=f"IP {clean_ip!r}",
        )

    def resolve_pppoe(
        self,
        *,
        username: str | None = None,
        ip_address: str | None = None,
    ) -> PPPSessionInfo | None:
        """Resolve by PPPoE username and/or PPP IP address."""
        has_user = bool(username and username.strip())
        has_ip = bool(ip_address and ip_address.strip())
        if not has_user and not has_ip:
            raise ValueError("Either username or ip_address must be provided")

        if has_user:
            assert username is not None
            result = self.resolve_by_username(username)
            if result is not None or not has_ip:
                return result

        assert ip_address is not None
        return self.resolve_by_ip(ip_address)

    async def aresolve_by_username(self, username: str) -> PPPSessionInfo | None:
        """Async wrapper around resolve_by_username for FastAPI/asyncio callers."""
        return await asyncio.to_thread(self.resolve_by_username, username)

    async def aresolve_by_ip(self, ip_address: str) -> PPPSessionInfo | None:
        """Async wrapper around resolve_by_ip for FastAPI/asyncio callers."""
        return await asyncio.to_thread(self.resolve_by_ip, ip_address)

    async def aresolve_pppoe(
        self,
        *,
        username: str | None = None,
        ip_address: str | None = None,
    ) -> PPPSessionInfo | None:
        """Async wrapper around resolve_pppoe for FastAPI/asyncio callers."""
        return await asyncio.to_thread(
            self.resolve_pppoe,
            username=username,
            ip_address=ip_address,
        )

    @staticmethod
    def _build_vlan_map(vlan_rows: list[dict[str, Any]]) -> dict[str, int]:
        vlan_map: dict[str, int] = {}
        for row in vlan_rows:
            name = (row.get("name") or "").strip()
            raw_vid = row.get("vlan-id")
            if not name or raw_vid is None:
                continue
            try:
                vid = int(str(raw_vid).strip())
            except ValueError:
                continue
            if 1 <= vid <= 4094:
                vlan_map[name] = vid
                vlan_map[name.lower()] = vid
        return vlan_map

    def fetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
        """Fetch all PPPoE secrets and active sessions in one RouterOS API session."""
        with self._api_session() as api:
            try:
                active_rows = api.get_resource("/ppp/active").get(service="pppoe")
                secret_rows = api.get_resource("/ppp/secret").get()
            except (routeros_api.exceptions.RouterOsApiError, OSError, TimeoutError) as exc:
                raise MikroTikConnectionError(
                    f"MikroTik bulk PPPoE fetch failed ({self.host}:{self.port}): {exc}"
                ) from exc

            vlan_map: dict[str, int] = {}
            try:
                vlan_rows = api.get_resource("/interface/vlan").get()
                vlan_map = self._build_vlan_map(vlan_rows)
            except (routeros_api.exceptions.RouterOsApiError, OSError, TimeoutError) as exc:
                logger.debug("Skipping /interface/vlan lookup (%s)", exc)

        users_by_name: dict[str, PPPSessionInfo] = {}

        for row in secret_rows:
            service = (row.get("service") or "").lower()
            if service not in _ALLOWED_SECRET_SERVICES:
                continue
            username = (row.get("name") or "").strip()
            if not username:
                continue
            mac = _try_normalize_mac(row.get("last-caller-id") or row.get("caller-id"))
            iface = (row.get("interface") or "").strip() or None
            vlan_id = parse_vlan_from_interface(iface, vlan_map)
            users_by_name[username] = PPPSessionInfo(
                username=username,
                mac_address=mac,
                ip_address=row.get("remote-address") or None,
                uptime=None,
                online=False,
                source="ppp_secret",
                service=row.get("service") or "pppoe",
                interface_name=iface,
                vlan_id=vlan_id,
            )

        for row in active_rows:
            username = (row.get("name") or "").strip()
            if not username:
                continue
            existing = users_by_name.get(username)
            mac = _try_normalize_mac(row.get("caller-id"))
            if mac is None and existing is not None:
                mac = existing.mac_address
            iface = (row.get("interface") or "").strip() or None
            vlan_id = parse_vlan_from_interface(iface, vlan_map)
            if iface is None and existing is not None:
                iface = existing.interface_name
            if vlan_id is None and existing is not None:
                vlan_id = existing.vlan_id
            users_by_name[username] = PPPSessionInfo(
                username=username,
                mac_address=mac,
                ip_address=row.get("address") or None,
                uptime=row.get("uptime") or None,
                online=True,
                source="ppp_active",
                service=row.get("service") or "pppoe",
                interface_name=iface,
                vlan_id=vlan_id,
            )

        return list(users_by_name.values())

    async def afetch_all_pppoe_users(self) -> list[PPPSessionInfo]:
        """Async wrapper around fetch_all_pppoe_users for FastAPI/asyncio callers."""
        return await asyncio.to_thread(self.fetch_all_pppoe_users)
