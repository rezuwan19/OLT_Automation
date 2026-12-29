"""HSGQ-XE04R EPON OLT SNMPv2c (+ optional Web JSON API) driver implementation.

Live-verified against HSGQ-XE04R (Firmware: HSGQ-XE04R_IR_V3.2.0C_Rel,
Enterprise OID: 1.3.6.1.4.1.50224).

Security note:
    Never walk `.1.3.6.1.4.1.50224.3.1.1` or `.1.3.6.1.4.1.50224.3.1.5` on HSGQ
    firmware. This driver only walks the port (`.3.2.1`), ONU (`.3.3.2`),
    optical DDM (`.3.3.3`), and standard `IF-MIB` columns.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import ssl
import time
from typing import Any

import httpx
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    bulk_walk_cmd,
    get_cmd,
)

from olt_auto.drivers.base import (
    BaseOLTDriver,
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
)
from olt_auto.drivers.cdata_epon import (
    format_mac,
    parse_snmp_int,
    parse_snmp_str,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Index Constants & Helpers
# ---------------------------------------------------------------------------

_HSGQ_INDEX_BASE = 16777216  # 0x01000000
_SFP_SUBINDEX = (65535, 65535)
_ONU_SUBINDEX = (0, 0)
_SENTINEL_INT32_MIN = -2147483648
_SENTINEL_INT32_MAX = 2147483647

_PON_PORT_NAME_RE = re.compile(r"^PON\s*0*(\d+)$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Live-Verified HSGQ-XE04R SNMP OIDs (Enterprise 1.3.6.1.4.1.50224)
# ---------------------------------------------------------------------------

_OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
_OID_IF_OPER_STATUS = "1.3.6.1.2.1.2.2.1.8"

# Physical Port Table (.50224.3.2.1.1.*)
_OID_PORT_NAME = "1.3.6.1.4.1.50224.3.2.1.1.2"

# EPON ONU Information Table (.50224.3.3.2.1.*)
_OID_ONU_NAME = "1.3.6.1.4.1.50224.3.3.2.1.2"
_OID_ONU_MAC = "1.3.6.1.4.1.50224.3.3.2.1.7"
_OID_ONU_OPER_STATUS = "1.3.6.1.4.1.50224.3.3.2.1.8"
_OID_ONU_DISTANCE = "1.3.6.1.4.1.50224.3.3.2.1.15"
_OID_ONU_LLID = "1.3.6.1.4.1.50224.3.3.2.1.16"

# Optical DDM Table (.50224.3.3.3.1.*) — shared by PON SFP (.65535.65535) & ONU (.0.0)
_OID_DDM_RX_POWER = "1.3.6.1.4.1.50224.3.3.3.1.4"
_OID_DDM_TX_POWER = "1.3.6.1.4.1.50224.3.3.3.1.5"
_OID_DDM_BIAS = "1.3.6.1.4.1.50224.3.3.3.1.6"
_OID_DDM_VOLTAGE = "1.3.6.1.4.1.50224.3.3.3.1.7"
_OID_DDM_TEMP = "1.3.6.1.4.1.50224.3.3.3.1.8"

_HSGQ_ONU_OPER_MAP: dict[int, str] = {
    1: "up",
    2: "down",
}

_IF_OPER_MAP: dict[int, str] = {
    1: "up",
    2: "down",
    3: "testing",
}

_DEFAULT_WEB_MAC_PATHS: tuple[str, ...] = (
    "/sw_mac_table",
    "/macmgmt?form=pon_mac",
    "/pon_mac",
)


class HSGQSNMPError(RuntimeError):
    """Raised when an SNMP operation against an HSGQ EPON OLT fails."""


def encode_hsgq_index(pon: int, onu: int = 0) -> int:
    """Encode `(pon, onu)` into HSGQ's 32-bit index `16777216 + (pon * 256) + onu`."""
    if not (0 <= pon <= 255):
        raise ValueError(f"pon out of 0..255 range: {pon}")
    if not (0 <= onu <= 255):
        raise ValueError(f"onu out of 0..255 range: {onu}")
    return _HSGQ_INDEX_BASE + (pon * 256) + onu


def decode_hsgq_index(index: int) -> tuple[int, int]:
    """Decode an HSGQ 32-bit index into `(pon_id, onu_id)`."""
    if index < _HSGQ_INDEX_BASE or index > 0xFFFFFFFF:
        raise ValueError(f"HSGQ index out of valid range: {index}")
    offset = index - _HSGQ_INDEX_BASE
    return ((offset >> 8) & 0xFF, offset & 0xFF)


def _is_missing_varbind(value: Any) -> bool:
    type_name = type(value).__name__
    return type_name in {"NoSuchObject", "NoSuchInstance", "EndOfMibView"}


def scale_hsgq_centi(
    value: Any,
    *,
    low_exclusive: int,
    high_exclusive: int,
) -> float | None:
    """Scale a centi-unit integer (`raw / 100.0`) with range & sentinel filtering."""
    if value is None or _is_missing_varbind(value):
        return None
    raw = parse_snmp_int(value)
    if raw is None or raw in (_SENTINEL_INT32_MIN, _SENTINEL_INT32_MAX):
        return None
    if not (low_exclusive < raw < high_exclusive):
        return None
    return round(raw / 100.0, 2)


def scale_hsgq_voltage_mv(value: Any) -> float | None:
    """Convert HSGQ centi-Volt reading (e.g. `330` -> 3.30 V) to millivolts (`3300.0`)."""
    volts = scale_hsgq_centi(value, low_exclusive=0, high_exclusive=1000)
    if volts is None:
        return None
    return round(volts * 1000.0, 1)


def _oid_suffix(oid: Any, base_oid: str) -> tuple[int, ...]:
    oid_str = str(oid).lstrip(".")
    base_str = base_oid.lstrip(".")
    prefix = f"{base_str}."
    if not oid_str.startswith(prefix):
        raise ValueError(f"OID {oid_str} does not start with {prefix}")
    tail = oid_str[len(prefix) :]
    return tuple(int(part) for part in tail.split("."))


class HSGQEPONDriver(BaseOLTDriver):
    """Multi-brand OLT driver for HSGQ-XE04R EPON OLTs (SNMPv2c + optional Web API)."""

    def __init__(
        self,
        host: str,
        port: int = 161,
        community: str = "public",
        timeout: float = 3.0,
        retries: int = 2,
        max_repetitions: int = 20,
        snmp_engine: SnmpEngine | None = None,
        web_port: int | None = None,
        web_use_https: bool = True,
        web_username: str | None = None,
        web_password: str | None = None,
        web_mac_path: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.community = community
        self.timeout = timeout
        self.retries = retries
        self.max_repetitions = max_repetitions
        self._explicit_snmp_engine = snmp_engine
        self._cached_loop: asyncio.AbstractEventLoop | None = None
        self._cached_engine: SnmpEngine | None = None
        self.web_port = web_port
        self.web_use_https = web_use_https
        self.web_username = web_username
        self.web_password = web_password
        self.web_mac_path = web_mac_path

    def _get_snmp_engine(self) -> SnmpEngine:
        """Return an SnmpEngine bound to the currently running asyncio event loop."""
        if self._explicit_snmp_engine is not None:
            return self._explicit_snmp_engine
        loop = asyncio.get_running_loop()
        if self._cached_loop is not loop or self._cached_engine is None or loop.is_closed():
            self._cached_loop = loop
            self._cached_engine = SnmpEngine()
        return self._cached_engine

    def _auth_data(self) -> CommunityData:
        return CommunityData(self.community, mpModel=1)

    async def _target(self) -> UdpTransportTarget:
        return await UdpTransportTarget.create(
            (self.host, self.port),
            timeout=self.timeout,
            retries=self.retries,
        )

    async def _walk_column(self, base_oid: str) -> list[tuple[tuple[int, ...], Any]]:
        """Walk a single SNMP column via GETBULK and return `(index_tuple, value)` pairs."""
        target = await self._target()
        results: list[tuple[tuple[int, ...], Any]] = []
        async for error_indication, error_status, error_index, var_binds in bulk_walk_cmd(
            self._get_snmp_engine(),
            self._auth_data(),
            target,
            ContextData(),
            0,
            self.max_repetitions,
            ObjectType(ObjectIdentity(base_oid)),
            lexicographicMode=False,
        ):
            if error_indication:
                raise HSGQSNMPError(f"SNMP walk error on {base_oid}: {error_indication}")
            if error_status:
                raise HSGQSNMPError(
                    f"SNMP walk error status on {base_oid}: "
                    f"{error_status.prettyPrint()} at index {error_index}"
                )
            for oid, val in var_binds:
                if _is_missing_varbind(val):
                    continue
                try:
                    suffix = _oid_suffix(oid, base_oid)
                except ValueError:
                    continue
                results.append((suffix, val))
        return results

    async def _walk_optional_column(self, base_oid: str) -> list[tuple[tuple[int, ...], Any]]:
        """Walk an optional column, logging a warning and returning `[]` on SNMP error."""
        try:
            return await self._walk_column(base_oid)
        except HSGQSNMPError as exc:
            logger.warning("Optional HSGQ SNMP walk failed on %s (%s): %s", self.host, base_oid, exc)
            return []

    async def _get_oids(self, oids: list[str]) -> dict[str, Any]:
        """Issue a single targeted SNMPv2c GET for the given OIDs."""
        target = await self._target()
        obj_types = [ObjectType(ObjectIdentity(oid)) for oid in oids]
        error_indication, error_status, error_index, var_binds = await get_cmd(
            self._get_snmp_engine(),
            self._auth_data(),
            target,
            ContextData(),
            *obj_types,
        )
        if error_indication:
            raise HSGQSNMPError(f"SNMP GET error: {error_indication}")
        if error_status:
            raise HSGQSNMPError(
                f"SNMP GET error status: {error_status.prettyPrint()} at index {error_index}"
            )
        return {str(oid).lstrip("."): val for oid, val in var_binds}

    async def fetch_pon_ports(self) -> list[PonPortRecord]:
        """Scrape HSGQ EPON PON ports and their OLT SFP DDM metrics (`.65535.65535`)."""
        ports: dict[int, dict[str, Any]] = {}

        for suffix, val in await self._walk_column(_OID_PORT_NAME):
            if len(suffix) != 1:
                continue
            port_idx = suffix[0]
            name = (parse_snmp_str(val) or "").strip()
            match = _PON_PORT_NAME_RE.match(name)
            if not match:
                continue
            pon_num = int(match.group(1))
            ports[pon_num] = {
                "pon_idx": port_idx,
                "card_index": 0,
                "port_index": pon_num,
                "port_name": name,
                "port_type": "ge-epon",
                "admin_status": "up",
                "oper_status": "unknown",
                "tx_power_dbm": None,
                "rx_power_dbm": None,
                "bias_ma": None,
                "vcc_mv": None,
            }

        # Enrich oper_status from IF-MIB (PON01..PON04)
        if_names: dict[int, str] = {}
        for suffix, val in await self._walk_optional_column(_OID_IF_DESCR):
            if len(suffix) == 1:
                if_names[suffix[0]] = (parse_snmp_str(val) or "").strip()

        if if_names:
            for suffix, val in await self._walk_optional_column(_OID_IF_OPER_STATUS):
                if len(suffix) != 1:
                    continue
                descr = if_names.get(suffix[0], "")
                match = _PON_PORT_NAME_RE.match(descr)
                if not match:
                    continue
                pon_num = int(match.group(1))
                if pon_num in ports:
                    code = parse_snmp_int(val)
                    if code is not None:
                        ports[pon_num]["oper_status"] = _IF_OPER_MAP.get(code, "unknown")

        # Enrich OLT PON SFP optical DDM (.{ponIdx}.65535.65535)
        for pon_num, entry in ports.items():
            pon_idx = entry["pon_idx"]
            sub = f"{pon_idx}.{_SFP_SUBINDEX[0]}.{_SFP_SUBINDEX[1]}"
            oid_rx = f"{_OID_DDM_RX_POWER}.{sub}"
            oid_tx = f"{_OID_DDM_TX_POWER}.{sub}"
            oid_bias = f"{_OID_DDM_BIAS}.{sub}"
            oid_volt = f"{_OID_DDM_VOLTAGE}.{sub}"
            try:
                vals = await self._get_oids([oid_rx, oid_tx, oid_bias, oid_volt])
            except HSGQSNMPError as exc:
                logger.warning("HSGQ SFP DDM GET failed for PON%s: %s", pon_num, exc)
                continue
            entry["rx_power_dbm"] = scale_hsgq_centi(
                vals.get(oid_rx), low_exclusive=-6000, high_exclusive=0
            )
            entry["tx_power_dbm"] = scale_hsgq_centi(
                vals.get(oid_tx), low_exclusive=-5000, high_exclusive=5000
            )
            entry["bias_ma"] = scale_hsgq_centi(
                vals.get(oid_bias), low_exclusive=0, high_exclusive=100000
            )
            entry["vcc_mv"] = scale_hsgq_voltage_mv(vals.get(oid_volt))

        records: list[PonPortRecord] = []
        for pon_num in sorted(ports):
            data = dict(ports[pon_num])
            data.pop("pon_idx", None)
            records.append(PonPortRecord(**data))
        return records

    async def fetch_all_onus(self) -> list[OnuRecord]:
        """Scrape all EPON ONUs, status, distance, LLID, and `.0.0` optical DDM metrics."""
        onus: dict[int, dict[str, Any]] = {}

        def _ensure_onu(device_index: int) -> dict[str, Any] | None:
            if device_index not in onus:
                try:
                    pon_num, onu_num = decode_hsgq_index(device_index)
                except ValueError:
                    return None
                if onu_num == 0:
                    return None
                onus[device_index] = {
                    "device_index": device_index,
                    "card_index": 0,
                    "pon_index": pon_num,
                    "onu_num": onu_num,
                    "onu_mac": "",
                    "onu_sn": None,
                    "llid_id": None,
                    "name": None,
                    "oper_status": "unknown",
                    "distance_m": None,
                    "rx_power_dbm": None,
                    "tx_power_dbm": None,
                    "olt_rx_power_dbm": None,
                    "bias_ma": None,
                    "voltage_mv": None,
                    "temperature_c": None,
                }
            return onus[device_index]

        for suffix, val in await self._walk_column(_OID_ONU_MAC):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                mac = format_mac(val)
                if mac:
                    entry["onu_mac"] = mac
                    entry["onu_sn"] = mac.replace(":", "")

        for suffix, val in await self._walk_column(_OID_ONU_OPER_STATUS):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                code = parse_snmp_int(val)
                if code is not None:
                    entry["oper_status"] = _HSGQ_ONU_OPER_MAP.get(code, "unknown")

        for suffix, val in await self._walk_optional_column(_OID_ONU_NAME):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["name"] = parse_snmp_str(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_DISTANCE):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["distance_m"] = parse_snmp_int(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_LLID):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["llid_id"] = parse_snmp_int(val)

        # Optical DDM table (.50224.3.3.3.1.*) — keep only ONU entries ending in `.0.0`
        for suffix, val in await self._walk_optional_column(_OID_DDM_RX_POWER):
            if (
                len(suffix) == 3
                and (suffix[1], suffix[2]) == _ONU_SUBINDEX
                and (entry := _ensure_onu(suffix[0])) is not None
            ):
                entry["rx_power_dbm"] = scale_hsgq_centi(
                    val, low_exclusive=-6000, high_exclusive=0
                )

        for suffix, val in await self._walk_optional_column(_OID_DDM_TX_POWER):
            if (
                len(suffix) == 3
                and (suffix[1], suffix[2]) == _ONU_SUBINDEX
                and (entry := _ensure_onu(suffix[0])) is not None
            ):
                entry["tx_power_dbm"] = scale_hsgq_centi(
                    val, low_exclusive=-5000, high_exclusive=5000
                )

        for suffix, val in await self._walk_optional_column(_OID_DDM_BIAS):
            if (
                len(suffix) == 3
                and (suffix[1], suffix[2]) == _ONU_SUBINDEX
                and (entry := _ensure_onu(suffix[0])) is not None
            ):
                entry["bias_ma"] = scale_hsgq_centi(
                    val, low_exclusive=0, high_exclusive=100000
                )

        for suffix, val in await self._walk_optional_column(_OID_DDM_VOLTAGE):
            if (
                len(suffix) == 3
                and (suffix[1], suffix[2]) == _ONU_SUBINDEX
                and (entry := _ensure_onu(suffix[0])) is not None
            ):
                entry["voltage_mv"] = scale_hsgq_voltage_mv(val)

        for suffix, val in await self._walk_optional_column(_OID_DDM_TEMP):
            if (
                len(suffix) == 3
                and (suffix[1], suffix[2]) == _ONU_SUBINDEX
                and (entry := _ensure_onu(suffix[0])) is not None
            ):
                entry["temperature_c"] = scale_hsgq_centi(
                    val, low_exclusive=-4000, high_exclusive=12000
                )

        return [OnuRecord(**onus[idx]) for idx in sorted(onus)]

    async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
        """Fetch learned client MAC bindings via optional HSGQ Web JSON API.

        HSGQ-XE04R does not expose BRIDGE-MIB or PON MAC Table over SNMP.
        When Web API credentials (`web_username`, `web_password`) are not set,
        returns `[]` cleanly so SNMP-only sync succeeds without error.
        """
        if not self.web_username or not self.web_password:
            return []

        scheme = "https" if self.web_use_https else "http"
        port = self.web_port or (443 if self.web_use_https else 80)
        base_url = f"{scheme}://{self.host}:{port}"

        key_md5 = hashlib.md5(
            f"{self.web_username}:{self.web_password}".encode()
        ).hexdigest()
        val_b64 = base64.b64encode(self.web_password.encode()).decode("ascii")
        login_payload = {
            "method": "set",
            "param": {
                "name": self.web_username,
                "key": key_md5,
                "value": val_b64,
                "captcha_v": "",
                "captcha_f": "",
            },
        }

        paths = (self.web_mac_path,) if self.web_mac_path else _DEFAULT_WEB_MAC_PATHS
        verify: bool | ssl.SSLContext = False
        if self.web_use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
            verify = ctx

        try:
            async with httpx.AsyncClient(verify=verify, timeout=self.timeout + 10.0) as client:
                login_resp = await client.post(
                    f"{base_url}/userlogin?form=login",
                    json=login_payload,
                )
                login_resp.raise_for_status()
                token = login_resp.headers.get("X-Token") or login_resp.headers.get("x-token")
                if not token:
                    logger.warning("HSGQ Web API login on %s returned no X-Token", self.host)
                    return []

                headers = {"X-Token": token, "Connection": "close"}
                rows: list[dict[str, Any]] = []
                sw_vlan_by_mac: dict[str, int] = {}
                sw_vlan_by_port: dict[int, int] = {}
                if not self.web_mac_path:
                    # Live-verified HSGQ-XE04R flow: trigger /pon_mac?form=table then read /pon_mac_table?t=<ms>
                    try:
                        await client.get(f"{base_url}/pon_mac?form=table", headers=headers)
                        ts = int(time.time() * 1000)
                        pm_resp = await client.get(
                            f"{base_url}/pon_mac_table?t={ts}",
                            headers=headers,
                        )
                        if pm_resp.status_code == 200:
                            payload = pm_resp.json()
                            data = payload.get("data") if isinstance(payload, dict) else payload
                            if isinstance(data, list) and data:
                                rows = [r for r in data if isinstance(r, dict)]
                    except (httpx.HTTPError, ValueError, OSError):
                        pass

                    # Enrich real customer VLANs from /switch_mac?form=table -> /sw_mac_table?t=<ms>
                    try:
                        await client.get(f"{base_url}/switch_mac?form=table", headers=headers)
                        ts2 = int(time.time() * 1000)
                        sw_resp = await client.get(
                            f"{base_url}/sw_mac_table?t={ts2}",
                            headers=headers,
                        )
                        if sw_resp.status_code == 200:
                            sw_payload = sw_resp.json()
                            sw_data = (
                                sw_payload.get("data")
                                if isinstance(sw_payload, dict)
                                else sw_payload
                            )
                            if isinstance(sw_data, list):
                                for sw_row in sw_data:
                                    if not isinstance(sw_row, dict):
                                        continue
                                    sw_mac = format_mac(
                                        sw_row.get("macaddr") or sw_row.get("mac")
                                    )
                                    sw_vid = sw_row.get("vlan_id") or sw_row.get("vlan")
                                    sw_port = sw_row.get("port_id")
                                    if sw_vid is not None:
                                        try:
                                            vid_int = int(sw_vid)
                                            if vid_int > 1:
                                                if sw_mac:
                                                    sw_vlan_by_mac[sw_mac] = vid_int
                                                if sw_port is not None:
                                                    p_int = int(sw_port)
                                                    if p_int > 0 and p_int not in sw_vlan_by_port:
                                                        sw_vlan_by_port[p_int] = vid_int
                                        except (TypeError, ValueError):
                                            pass
                    except (httpx.HTTPError, ValueError, OSError):
                        pass

                if not rows:
                    for path in paths:
                        resp = await client.get(f"{base_url}{path}", headers=headers)
                        if resp.status_code != 200:
                            continue
                        payload = resp.json()
                        data = payload.get("data") if isinstance(payload, dict) else payload
                        if isinstance(data, list) and data:
                            rows = [r for r in data if isinstance(r, dict)]
                            break
        except (httpx.HTTPError, ValueError, OSError) as exc:
            logger.warning("HSGQ Web API MAC table fetch failed on %s: %s", self.host, exc)
            return []

        bindings: list[MacBindingRecord] = []
        seen: set[tuple[int, str, int | None]] = set()
        for row in rows:
            raw_mac = row.get("macaddr") or row.get("mac") or row.get("mac_addr")
            mac = format_mac(raw_mac)
            if not mac:
                continue
            raw_pon = row.get("port_id") or row.get("pon_id") or row.get("pon")
            raw_onu = row.get("onu_id") or row.get("onu")
            try:
                pon = int(raw_pon)
                onu = int(raw_onu)
                if pon <= 0 or onu <= 0:
                    continue
                device_index = encode_hsgq_index(pon, onu)
            except (TypeError, ValueError):
                continue

            raw_vlan = row.get("vlan_id") or row.get("vlan")
            try:
                vlan_id = int(raw_vlan) if raw_vlan is not None else None
            except (TypeError, ValueError):
                vlan_id = None
            if (vlan_id is None or vlan_id <= 1) and mac in sw_vlan_by_mac:
                vlan_id = sw_vlan_by_mac[mac]
            elif (vlan_id is None or vlan_id <= 1) and pon in sw_vlan_by_port:
                vlan_id = sw_vlan_by_port[pon]

            dedup_key = (device_index, mac, vlan_id)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            bindings.append(
                MacBindingRecord(
                    device_index=device_index,
                    learned_mac=mac,
                    vlan_id=vlan_id,
                    source="hsgq_web_api",
                )
            )
        return bindings

    async def sync_onu_names(
        self,
        updates: list[tuple[int, int, str]],
    ) -> tuple[int, list[str]]:
        """Write PPPoE usernames into HSGQ ONU Name fields via Web JSON API.

        Each tuple in `updates` is `(pon_id, onu_id, target_onu_name)`.
        Requires an admin-level HSGQ Web API user (`web_username`, `web_password`).
        Returns `(updated_count, errors)`.
        """
        if not updates:
            return (0, [])
        if not self.web_username or not self.web_password:
            return (0, ["HSGQ Web API credentials are not configured on this OLT."])

        scheme = "https" if self.web_use_https else "http"
        port = self.web_port or (443 if self.web_use_https else 80)
        base_url = f"{scheme}://{self.host}:{port}"

        verify: bool | ssl.SSLContext = False
        if self.web_use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
            verify = ctx

        login_payload = {
            "method": "set",
            "param": {
                "name": self.web_username,
                "key": hashlib.md5(
                    f"{self.web_username}:{self.web_password}".encode()
                ).hexdigest(),
                "value": base64.b64encode(self.web_password.encode()).decode("ascii"),
                "captcha_v": "",
                "captcha_f": "",
            },
        }

        updated = 0
        errors: list[str] = []
        try:
            async with httpx.AsyncClient(verify=verify, timeout=self.timeout + 10.0) as client:
                login_resp = await client.post(
                    f"{base_url}/userlogin?form=login",
                    json=login_payload,
                )
                login_resp.raise_for_status()
                token = login_resp.headers.get("X-Token") or login_resp.headers.get("x-token")
                if not token:
                    return (0, ["HSGQ Web API login failed (no X-Token returned)."])

                headers = {"X-Token": token, "Connection": "close"}
                for pon_id, onu_id, target_name in updates:
                    body = {
                        "method": "set",
                        "param": {
                            "port_id": pon_id,
                            "onu_id": onu_id,
                            "flags": 8,
                            "onu_name": target_name,
                            "onu_desc": "",
                        },
                    }
                    try:
                        resp = await client.post(
                            f"{base_url}/onumgmt?form=config",
                            headers=headers,
                            json=body,
                        )
                        payload = resp.json() if resp.status_code == 200 else {}
                        code = payload.get("code") if isinstance(payload, dict) else None
                        if code == 1:
                            updated += 1
                        else:
                            msg = (
                                payload.get("message")
                                if isinstance(payload, dict)
                                else f"HTTP {resp.status_code}"
                            )
                            errors.append(f"PON{pon_id}/ONU{onu_id} ({target_name}): {msg}")
                            if code == 2:
                                # Privilege error (e.g. common user) — stop early
                                break
                    except (httpx.HTTPError, ValueError, OSError) as exc:
                        errors.append(f"PON{pon_id}/ONU{onu_id} ({target_name}): {exc}")
        except (httpx.HTTPError, ValueError, OSError) as exc:
            errors.append(f"HSGQ Web API connection failed: {exc}")

        return (updated, errors)

    async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
        """Fetch live optical DDM metrics for a single target ONU via SNMP GET (`.0.0`)."""
        pon_num, onu_num = decode_hsgq_index(device_index)
        sub = f"{device_index}.{_ONU_SUBINDEX[0]}.{_ONU_SUBINDEX[1]}"
        oid_rx = f"{_OID_DDM_RX_POWER}.{sub}"
        oid_tx = f"{_OID_DDM_TX_POWER}.{sub}"
        oid_bias = f"{_OID_DDM_BIAS}.{sub}"
        oid_volt = f"{_OID_DDM_VOLTAGE}.{sub}"
        oid_temp = f"{_OID_DDM_TEMP}.{sub}"

        results = await self._get_oids([oid_rx, oid_tx, oid_bias, oid_volt, oid_temp])
        return OnuRecord(
            device_index=device_index,
            card_index=0,
            pon_index=pon_num,
            onu_num=onu_num,
            onu_mac="",
            rx_power_dbm=scale_hsgq_centi(
                results.get(oid_rx), low_exclusive=-6000, high_exclusive=0
            ),
            tx_power_dbm=scale_hsgq_centi(
                results.get(oid_tx), low_exclusive=-5000, high_exclusive=5000
            ),
            bias_ma=scale_hsgq_centi(
                results.get(oid_bias), low_exclusive=0, high_exclusive=100000
            ),
            voltage_mv=scale_hsgq_voltage_mv(results.get(oid_volt)),
            temperature_c=scale_hsgq_centi(
                results.get(oid_temp), low_exclusive=-4000, high_exclusive=12000
            ),
        )
