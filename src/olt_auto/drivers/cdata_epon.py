"""C-Data EPON OLT SNMP driver using pysnmp v3arch asyncio API."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    EndOfMibView,
    NoSuchInstance,
    NoSuchObject,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    bulk_walk_cmd,
    get_cmd,
    next_cmd,
)

from olt_auto.drivers.base import (
    BaseOLTDriver,
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
)

logger = logging.getLogger(__name__)

# Sentinel values returned by C-Data / NSCRTV SNMP agents when a metric is N/A.
_SENTINEL_INT_VALUES = frozenset({2147483647, -2147483648})
_SENTINEL_STR_VALUES = frozenset({"", "N/A", "NA", "--", "NULL", "NONE"})

# NSCRTV-FTTX-EPON-MIB (1.3.6.1.4.1.17409.2.3)
_PON_PORT_INFO_ENTRY = "1.3.6.1.4.1.17409.2.3.3.1.1"
_OID_PON_PORT_TYPE = f"{_PON_PORT_INFO_ENTRY}.4"
_OID_PON_OPER_STATUS = f"{_PON_PORT_INFO_ENTRY}.5"
_OID_PON_ADMIN_STATUS = f"{_PON_PORT_INFO_ENTRY}.6"
_OID_PON_MAX_ONU = f"{_PON_PORT_INFO_ENTRY}.7"
_OID_PON_UP_ONU = f"{_PON_PORT_INFO_ENTRY}.8"
_OID_PON_PORT_NAME = f"{_PON_PORT_INFO_ENTRY}.21"

_PON_OPTICAL_ENTRY = "1.3.6.1.4.1.17409.2.3.3.5.1"
_OID_PON_OP_VCC = f"{_PON_OPTICAL_ENTRY}.4"
_OID_PON_OP_BIAS = f"{_PON_OPTICAL_ENTRY}.5"
_OID_PON_OP_TX_POWER = f"{_PON_OPTICAL_ENTRY}.6"
_OID_PON_OP_RX_POWER = f"{_PON_OPTICAL_ENTRY}.7"

_PON_ONU_RX_ENTRY = "1.3.6.1.4.1.17409.2.3.3.6.1"
_OID_PON_OP_RX_OF_ONU = f"{_PON_ONU_RX_ENTRY}.2"

_ONU_INFO_ENTRY = "1.3.6.1.4.1.17409.2.3.4.1.1"
_OID_ONU_NAME = f"{_ONU_INFO_ENTRY}.2"
_OID_ONU_MAC = f"{_ONU_INFO_ENTRY}.7"
_OID_ONU_OPER_STATUS = f"{_ONU_INFO_ENTRY}.8"
_OID_ONU_DISTANCE = f"{_ONU_INFO_ENTRY}.15"
_OID_ONU_LLID = f"{_ONU_INFO_ENTRY}.16"
_OID_ONU_SN = f"{_ONU_INFO_ENTRY}.28"

_ONU_OPTICAL_ENTRY = "1.3.6.1.4.1.17409.2.3.4.2.1"
_OID_ONU_RX_POWER = f"{_ONU_OPTICAL_ENTRY}.4"
_OID_ONU_TX_POWER = f"{_ONU_OPTICAL_ENTRY}.5"  # MIB typo: onuTramsmittedOpticalPower
_OID_ONU_BIAS_CURRENT = f"{_ONU_OPTICAL_ENTRY}.6"
_OID_ONU_VOLTAGE = f"{_ONU_OPTICAL_ENTRY}.7"
_OID_ONU_TEMPERATURE = f"{_ONU_OPTICAL_ENTRY}.8"

# NSCRTV-PON-TREE-EXT-MIB (1.3.6.1.4.1.34592.1.3.100)
_OID_ONU_MAC_ADDR_DEVICE_INDEX = "1.3.6.1.4.1.34592.1.3.100.12.2.1.1.3"
_OID_UNI_LEARNED_MAC_ADDR = "1.3.6.1.4.1.34592.1.3.100.13.1.1.5"

_PON_TYPE_MAP = {
    1: "ge-epon",
    2: "tenge-epon",
    3: "gpon",
    4: "other",
}
_OPER_STATUS_MAP = {
    1: "up",
    2: "down",
    3: "testing",
}
_ADMIN_STATUS_MAP = {
    1: "enable",
    2: "disable",
}


class CDataSNMPError(RuntimeError):
    """Raised when an SNMP request to a C-Data OLT fails."""


def pack_device_index(olt_device: int, olt_card: int, pon_port: int, onu_num: int) -> int:
    """Pack (olt_device, olt_card, pon_port, onu_num) into a 32-bit EponDeviceIndex."""
    for name, val in (
        ("olt_device", olt_device),
        ("olt_card", olt_card),
        ("pon_port", pon_port),
        ("onu_num", onu_num),
    ):
        if not 0 <= val <= 0xFF:
            raise ValueError(f"{name} must be in 0..255, got {val}")
    return (olt_device << 24) | (olt_card << 16) | (pon_port << 8) | onu_num


def unpack_device_index(device_index: int) -> tuple[int, int, int, int]:
    """Unpack a 32-bit EponDeviceIndex into (olt_device, olt_card, pon_port, onu_num)."""
    if device_index < 0 or device_index > 0xFFFFFFFF:
        raise ValueError(f"device_index must be a 32-bit unsigned int, got {device_index}")
    olt_device = (device_index >> 24) & 0xFF
    olt_card = (device_index >> 16) & 0xFF
    pon_port = (device_index >> 8) & 0xFF
    onu_num = device_index & 0xFF
    return olt_device, olt_card, pon_port, onu_num


def _is_missing_varbind(value: Any) -> bool:
    """Return True if an SNMP varbind value represents a missing/sentinel object."""
    return value is None or isinstance(value, (NoSuchInstance, NoSuchObject, EndOfMibView))


def parse_snmp_int(value: Any) -> int | None:
    """Parse an SNMP integer, returning None for N/A or 32-bit sentinel values."""
    if _is_missing_varbind(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return None if value in _SENTINEL_INT_VALUES else value
    text = str(value).strip()
    if text.upper() in _SENTINEL_STR_VALUES:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return None if parsed in _SENTINEL_INT_VALUES else parsed


def scale_centi(value: Any) -> float | None:
    """Scale a centi-unit SNMP integer (raw / 100.0), handling sentinels as None."""
    raw = parse_snmp_int(value)
    if raw is None:
        return None
    return raw / 100.0


def parse_snmp_str(value: Any) -> str | None:
    """Decode an SNMP DisplayString/OctetString into a stripped string or None."""
    if _is_missing_varbind(value):
        return None
    if hasattr(value, "asOctets"):
        try:
            text = value.asOctets().decode("utf-8", errors="replace").strip("\x00 \t\r\n")
        except (AttributeError, UnicodeDecodeError, TypeError):
            text = str(value).strip()
    else:
        text = str(value).strip("\x00 \t\r\n")
    if not text or text.upper() in _SENTINEL_STR_VALUES:
        return None
    return text


def parse_onu_sn(value: Any) -> str | None:
    """Parse ONU serial number, formatting non-printable binary octets as lowercase hex."""
    if _is_missing_varbind(value):
        return None
    if hasattr(value, "asOctets"):
        raw_bytes = bytes(value.asOctets())
    elif isinstance(value, (bytes, bytearray)):
        raw_bytes = bytes(value)
    else:
        return parse_snmp_str(value)

    if not raw_bytes or all(b == 0 for b in raw_bytes):
        return None
    trimmed = raw_bytes.rstrip(b"\x00")
    if trimmed and all(0x20 <= b <= 0x7E for b in trimmed):
        text = trimmed.decode("ascii").strip()
        if not text or text.upper() in _SENTINEL_STR_VALUES:
            return None
        return text
    return raw_bytes.hex()


def format_mac(value: Any) -> str:
    """Format an SNMP MacAddress (6-byte OctetString, hex string, or colon string) as aa:bb:cc:dd:ee:ff."""
    if _is_missing_varbind(value):
        return ""
    if hasattr(value, "asOctets"):
        octets = value.asOctets()
        if len(octets) == 6:
            return ":".join(f"{b:02x}" for b in octets)
    if isinstance(value, (bytes, bytearray)) and len(value) == 6:
        return ":".join(f"{b:02x}" for b in value)

    raw = str(value).strip()
    if raw.startswith(("0x", "0X")) and len(raw) == 14:
        hex_only = raw[2:]
        return ":".join(hex_only[i : i + 2].lower() for i in range(0, 12, 2))
    cleaned = raw.replace("-", ":").replace(".", ":").lower()
    parts = [p for p in cleaned.split(":") if p]
    if len(parts) == 6 and all(len(p) <= 2 for p in parts):
        return ":".join(p.zfill(2) for p in parts)
    hex_only = "".join(ch for ch in raw if ch in "0123456789abcdefABCDEF")
    if len(hex_only) == 12:
        return ":".join(hex_only[i : i + 2].lower() for i in range(0, 12, 2))
    return raw.lower()


def _oid_suffix(oid: Any, base_oid: str) -> tuple[int, ...]:
    """Extract trailing integer sub-identifiers of `oid` relative to `base_oid`."""
    oid_parts = tuple(int(x) for x in str(oid).strip(".").split(".") if x)
    base_parts = tuple(int(x) for x in base_oid.strip(".").split(".") if x)
    if oid_parts[: len(base_parts)] != base_parts:
        raise ValueError(f"OID {oid} does not start with base {base_oid}")
    return oid_parts[len(base_parts) :]


class CDataEPONDriver(BaseOLTDriver):
    """SNMP driver for C-Data EPON OLTs implementing NSCRTV-FTTX-EPON-MIB."""

    def __init__(
        self,
        host: str,
        port: int = 161,
        community: str = "public",
        timeout: float = 2.0,
        retries: int = 1,
        max_repetitions: int = 25,
        snmp_engine: SnmpEngine | None = None,
        onu_optical_card_index: int = 0,
        onu_optical_port_index: int = 1,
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
        self._onu_optical_card_index = onu_optical_card_index
        self._onu_optical_port_index = onu_optical_port_index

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
        """Walk a single SNMP column via GETBULK and return (index_tuple, value) pairs."""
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
                raise CDataSNMPError(f"SNMP walk error on {base_oid}: {error_indication}")
            if error_status:
                raise CDataSNMPError(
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

    async def _get_oids(self, oids: list[str]) -> dict[str, Any]:
        """Issue a single SNMP GET for a list of exact OIDs."""
        target = await self._target()
        var_binds = [ObjectType(ObjectIdentity(oid)) for oid in oids]
        error_indication, error_status, error_index, result_binds = await get_cmd(
            self._get_snmp_engine(),
            self._auth_data(),
            target,
            ContextData(),
            *var_binds,
        )
        if error_indication:
            raise CDataSNMPError(f"SNMP GET error: {error_indication}")
        if error_status:
            raise CDataSNMPError(
                f"SNMP GET error status: {error_status.prettyPrint()} at index {error_index}"
            )
        return {str(oid).lstrip("."): val for oid, val in result_binds}

    async def _next_oids(self, oids: list[str]) -> dict[str, Any]:
        """Issue a single SNMP GETNEXT for a list of OIDs, returning {returned_oid: val}."""
        target = await self._target()
        var_binds = [ObjectType(ObjectIdentity(oid)) for oid in oids]
        error_indication, error_status, error_index, result_binds = await next_cmd(
            self._get_snmp_engine(),
            self._auth_data(),
            target,
            ContextData(),
            *var_binds,
        )
        if error_indication:
            raise CDataSNMPError(f"SNMP GETNEXT error: {error_indication}")
        if error_status:
            raise CDataSNMPError(
                f"SNMP GETNEXT error status: {error_status.prettyPrint()} at index {error_index}"
            )
        return {str(oid).lstrip("."): val for oid, val in result_binds}

    async def fetch_pon_ports(self) -> list[PonPortRecord]:
        """Scrape all PON optical ports and their SFP optical metrics."""
        ports: dict[tuple[int, int, int], dict[str, Any]] = {}

        def _ensure_port(suffix: tuple[int, ...]) -> dict[str, Any] | None:
            if len(suffix) != 3:
                return None
            key = (suffix[0], suffix[1], suffix[2])
            return ports.setdefault(
                key,
                {
                    "card_index": suffix[1],
                    "port_index": suffix[2],
                    "port_name": "",
                    "port_type": "other",
                    "admin_status": "unknown",
                    "oper_status": "unknown",
                },
            )

        for suffix, val in await self._walk_column(_OID_PON_PORT_TYPE):
            entry = _ensure_port(suffix)
            if entry is not None:
                code = parse_snmp_int(val)
                entry["port_type"] = _PON_TYPE_MAP.get(code, "other") if code is not None else "other"

        for suffix, val in await self._walk_column(_OID_PON_OPER_STATUS):
            entry = _ensure_port(suffix)
            if entry is not None:
                code = parse_snmp_int(val)
                entry["oper_status"] = (
                    _OPER_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        for suffix, val in await self._walk_column(_OID_PON_ADMIN_STATUS):
            entry = _ensure_port(suffix)
            if entry is not None:
                code = parse_snmp_int(val)
                entry["admin_status"] = (
                    _ADMIN_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        for suffix, val in await self._walk_column(_OID_PON_MAX_ONU):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["max_onu_support"] = parse_snmp_int(val)

        for suffix, val in await self._walk_column(_OID_PON_UP_ONU):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["up_onu_count"] = parse_snmp_int(val)

        for suffix, val in await self._walk_column(_OID_PON_PORT_NAME):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["port_name"] = parse_snmp_str(val) or ""

        for suffix, val in await self._walk_column(_OID_PON_OP_VCC):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["vcc_mv"] = scale_centi(val)

        for suffix, val in await self._walk_column(_OID_PON_OP_BIAS):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["bias_ma"] = scale_centi(val)

        for suffix, val in await self._walk_column(_OID_PON_OP_TX_POWER):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["tx_power_dbm"] = scale_centi(val)

        for suffix, val in await self._walk_column(_OID_PON_OP_RX_POWER):
            entry = _ensure_port(suffix)
            if entry is not None:
                entry["rx_power_dbm"] = scale_centi(val)

        records: list[PonPortRecord] = []
        for (_, card_idx, port_idx), data in sorted(ports.items()):
            if not data["port_name"]:
                data["port_name"] = f"PON {card_idx}/{port_idx}"
            records.append(PonPortRecord(**data))
        return records

    async def fetch_all_onus(self) -> list[OnuRecord]:
        """Scrape all ONUs, status, distance, serial, and DDM/DOM optical metrics."""
        onus: dict[int, dict[str, Any]] = {}

        def _ensure_onu(device_index: int) -> dict[str, Any] | None:
            _, card_idx, pon_idx, onu_num = unpack_device_index(device_index)
            if onu_num == 0:
                return None
            return onus.setdefault(
                device_index,
                {
                    "device_index": device_index,
                    "card_index": card_idx,
                    "pon_index": pon_idx,
                    "onu_num": onu_num,
                    "onu_mac": "",
                },
            )

        for suffix, val in await self._walk_column(_OID_ONU_MAC):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["onu_mac"] = format_mac(val)

        for suffix, val in await self._walk_column(_OID_ONU_NAME):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["name"] = parse_snmp_str(val)

        for suffix, val in await self._walk_column(_OID_ONU_OPER_STATUS):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                code = parse_snmp_int(val)
                entry["oper_status"] = (
                    _OPER_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        for suffix, val in await self._walk_column(_OID_ONU_DISTANCE):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["distance_m"] = parse_snmp_int(val)

        for suffix, val in await self._walk_column(_OID_ONU_LLID):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["llid_id"] = parse_snmp_int(val)

        for suffix, val in await self._walk_column(_OID_ONU_SN):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["onu_sn"] = parse_onu_sn(val)

        # ONU DDM/DOM optical metrics indexed by (device_index, card_index, port_index)
        optical_columns = (
            (_OID_ONU_RX_POWER, "rx_power_dbm"),
            (_OID_ONU_TX_POWER, "tx_power_dbm"),
            (_OID_ONU_BIAS_CURRENT, "bias_ma"),
            (_OID_ONU_VOLTAGE, "voltage_mv"),
            (_OID_ONU_TEMPERATURE, "temperature_c"),
        )
        for base_oid, field_name in optical_columns:
            for suffix, val in await self._walk_column(base_oid):
                if len(suffix) != 3:
                    continue
                entry = _ensure_onu(suffix[0])
                if entry is not None:
                    entry[field_name] = scale_centi(val)

        # OLT-side upstream Rx power per ONU
        for suffix, val in await self._walk_column(_OID_PON_OP_RX_OF_ONU):
            if len(suffix) == 1 and (entry := _ensure_onu(suffix[0])) is not None:
                entry["olt_rx_power_dbm"] = scale_centi(val)

        return [OnuRecord(**onus[idx]) for idx in sorted(onus)]

    async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
        """Scrape learned MAC addresses mapped to ONUs."""
        records: list[MacBindingRecord] = []

        # 1. onuMacAddressTable: index = (mac[0..5], vlan_id), value = NscrtvPonExtDeviceIndex
        for suffix, val in await self._walk_column(_OID_ONU_MAC_ADDR_DEVICE_INDEX):
            device_index = parse_snmp_int(val)
            if device_index is None:
                continue
            if len(suffix) == 7:
                mac_octets = suffix[:6]
                vlan_id = suffix[6]
            elif len(suffix) == 8 and suffix[0] == 6:
                mac_octets = suffix[1:7]
                vlan_id = suffix[7]
            else:
                continue
            learned_mac = ":".join(f"{b & 0xFF:02x}" for b in mac_octets)
            records.append(
                MacBindingRecord(
                    device_index=device_index,
                    learned_mac=learned_mac,
                    vlan_id=vlan_id,
                    source="onu_mac_table",
                )
            )

        # 2. uniLearnedMacAddrTable: index = (device_index, card_idx, uni_port, seq_idx)
        for suffix, val in await self._walk_column(_OID_UNI_LEARNED_MAC_ADDR):
            if len(suffix) != 4:
                continue
            learned_mac = format_mac(val)
            if not learned_mac:
                continue
            records.append(
                MacBindingRecord(
                    device_index=suffix[0],
                    learned_mac=learned_mac,
                    uni_port=suffix[2],
                    source="uni_learned_mac_table",
                )
            )

        return records

    async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
        """Fetch live optical power for a single target ONU without full-table walks."""
        _, card_idx, pon_idx, onu_num = unpack_device_index(device_index)
        ddm_bases = (
            _OID_ONU_RX_POWER,
            _OID_ONU_TX_POWER,
            _OID_ONU_BIAS_CURRENT,
            _OID_ONU_VOLTAGE,
            _OID_ONU_TEMPERATURE,
        )
        ddm_prefixes = [f"{col}.{device_index}" for col in ddm_bases]
        oid_olt_rx = f"{_OID_PON_OP_RX_OF_ONU}.{device_index}"

        ddm_results, olt_rx_results = await asyncio.gather(
            self._next_oids(ddm_prefixes),
            self._get_oids([oid_olt_rx]),
        )

        def _match_ddm(col_oid: str) -> float | None:
            prefix = f"{col_oid}.{device_index}."
            for returned_oid, val in ddm_results.items():
                if returned_oid.startswith(prefix):
                    return scale_centi(val)
            return None

        return OnuRecord(
            device_index=device_index,
            card_index=card_idx,
            pon_index=pon_idx,
            onu_num=onu_num,
            onu_mac="",
            rx_power_dbm=_match_ddm(_OID_ONU_RX_POWER),
            tx_power_dbm=_match_ddm(_OID_ONU_TX_POWER),
            olt_rx_power_dbm=scale_centi(olt_rx_results.get(oid_olt_rx)),
            bias_ma=_match_ddm(_OID_ONU_BIAS_CURRENT),
            voltage_mv=_match_ddm(_OID_ONU_VOLTAGE),
            temperature_c=_match_ddm(_OID_ONU_TEMPERATURE),
        )
