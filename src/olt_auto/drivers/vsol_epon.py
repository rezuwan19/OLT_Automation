"""VSOL EPON OLT SNMP driver using pysnmp v3arch asyncio API."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    bulk_walk_cmd,
    get_cmd,
    walk_cmd,
)

from olt_auto.drivers.base import (
    BaseOLTDriver,
    MacBindingRecord,
    OnuRecord,
    PonPortRecord,
)
from olt_auto.drivers.cdata_epon import (
    _SENTINEL_STR_VALUES,
    _is_missing_varbind,
    _oid_suffix,
    format_mac,
    pack_device_index,
    parse_onu_sn,
    parse_snmp_int,
    parse_snmp_str,
    unpack_device_index,
)

logger = logging.getLogger(__name__)

_FLOAT_PATTERN = re.compile(r"[-+]?\d+(?:\.\d+)?")
_DBM_PATTERN = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*dBm", re.IGNORECASE)
_EPON_PORT_ONU_PATTERN = re.compile(r"EPON\s*\d+/(\d+):(\d+)", re.IGNORECASE)

# VSOL V1600D EPON MIB (1.3.6.1.4.1.37950.1.1.5)
# 1. OLT PON Ports & SFP Optical Metrics
_PON_PORT_CONFIG_ENTRY = "1.3.6.1.4.1.37950.1.1.5.10.1.2.1.1"
_OID_PON_PORT_DESCR = f"{_PON_PORT_CONFIG_ENTRY}.2"
_OID_PON_PORT_ADMIN_STATUS = f"{_PON_PORT_CONFIG_ENTRY}.3"

_PON_PORT_LINK_ENTRY = "1.3.6.1.4.1.37950.1.1.5.10.1.2.3.1"
_OID_PON_PORT_LINK_STATUS = f"{_PON_PORT_LINK_ENTRY}.2"

_PON_TRANSCEIVER_ENTRY = "1.3.6.1.4.1.37950.1.1.5.10.13.1.1"
_OID_PON_SFP_VOLTAGE = f"{_PON_TRANSCEIVER_ENTRY}.3"
_OID_PON_SFP_BIAS = f"{_PON_TRANSCEIVER_ENTRY}.4"
_OID_PON_SFP_TX_POWER = f"{_PON_TRANSCEIVER_ENTRY}.5"

# 2. ONU Inventory (onuAuthInfo2Table + onuSnInfoTable)
_ONU_AUTH_INFO2_ENTRY = "1.3.6.1.4.1.37950.1.1.5.12.1.25.1"
_OID_ONU_LLID = f"{_ONU_AUTH_INFO2_ENTRY}.3"
_OID_ONU_LINE_STATUS = f"{_ONU_AUTH_INFO2_ENTRY}.4"
_OID_ONU_MAC = f"{_ONU_AUTH_INFO2_ENTRY}.5"
_OID_ONU_DESCR = f"{_ONU_AUTH_INFO2_ENTRY}.9"
_OID_ONU_DISTANCE = f"{_ONU_AUTH_INFO2_ENTRY}.17"

_ONU_SN_INFO_ENTRY = "1.3.6.1.4.1.37950.1.1.5.12.2.1.2.1"
_OID_ONU_SN_ID = f"{_ONU_SN_INFO_ENTRY}.5"

# 3. ONU DDM/DOM Optical Power (opmDiagInfoTable + onuRecievePowerTable)
_OPM_DIAG_ENTRY = "1.3.6.1.4.1.37950.1.1.5.12.2.1.8.1"
_OID_ONU_TEMP = f"{_OPM_DIAG_ENTRY}.3"
_OID_ONU_VOLTAGE = f"{_OPM_DIAG_ENTRY}.4"
_OID_ONU_BIAS = f"{_OPM_DIAG_ENTRY}.5"
_OID_ONU_TX_POWER = f"{_OPM_DIAG_ENTRY}.6"
_OID_ONU_RX_POWER = f"{_OPM_DIAG_ENTRY}.7"

# 4. Learned MAC Bindings (onuMacTable + macAddrTable)
_ONU_MAC_ENTRY = "1.3.6.1.4.1.37950.1.1.5.12.1.26.1"
_OID_ONU_MAC_VLAN = f"{_ONU_MAC_ENTRY}.4"
_OID_ONU_MAC_ADDR = f"{_ONU_MAC_ENTRY}.5"

_SWITCH_MAC_ENTRY = "1.3.6.1.4.1.37950.1.1.5.10.3.2.1"
_OID_SWITCH_MAC_VLAN = f"{_SWITCH_MAC_ENTRY}.2"
_OID_SWITCH_MAC_ADDR = f"{_SWITCH_MAC_ENTRY}.3"
_OID_SWITCH_MAC_PORT_ID = f"{_SWITCH_MAC_ENTRY}.5"

_VSOL_ADMIN_STATUS_MAP = {
    0: "disable",
    1: "enable",
}
_VSOL_OPER_STATUS_MAP = {
    0: "down",
    1: "up",
}


class VSOLSNMPError(RuntimeError):
    """Raised when an SNMP request to a VSOL OLT fails."""


def parse_vsol_float(value: Any) -> float | None:
    """Parse an ASCII float OCTET STRING (with optional units) into float or None."""
    if _is_missing_varbind(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = parse_snmp_str(value)
    if text is None:
        return None
    if text.upper() in _SENTINEL_STR_VALUES:
        return None
    match = _FLOAT_PATTERN.search(text)
    if match is None:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_vsol_power_dbm(value: Any) -> float | None:
    """Parse VSOL optical power, preferring the dBm value in 'mW (dBm)' strings."""
    if _is_missing_varbind(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = parse_snmp_str(value)
    if text is None:
        return None
    if text.upper() in _SENTINEL_STR_VALUES:
        return None
    match = _DBM_PATTERN.search(text)
    if match is not None:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return parse_vsol_float(text)


def parse_vsol_voltage_mv(value: Any) -> float | None:
    """Parse VSOL voltage string, converting Volts (e.g. 3.31 V) to millivolts."""
    parsed = parse_vsol_float(value)
    if parsed is None:
        return None
    if 0.0 < parsed < 100.0:
        return round(parsed * 1000.0, 4)
    return parsed


class VSOLEPONDriver(BaseOLTDriver):
    """SNMP driver for VSOL V1600D EPON OLTs."""

    def __init__(
        self,
        host: str,
        port: int = 161,
        community: str = "public",
        timeout: float = 2.0,
        retries: int = 2,
        max_repetitions: int = 10,
        inter_walk_delay: float = 0.05,
        snmp_engine: SnmpEngine | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.community = community
        self.timeout = timeout
        self.retries = retries
        self.max_repetitions = max_repetitions
        self.inter_walk_delay = inter_walk_delay
        self._explicit_snmp_engine = snmp_engine
        self._cached_loop: asyncio.AbstractEventLoop | None = None
        self._cached_engine: SnmpEngine | None = None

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

    async def _walk_column(
        self,
        base_oid: str,
        *,
        use_getnext: bool = False,
    ) -> list[tuple[tuple[int, ...], Any]]:
        """Walk a single SNMP column via GETBULK or GETNEXT and return (index_tuple, value) pairs."""
        target = await self._target()
        results: list[tuple[tuple[int, ...], Any]] = []
        if use_getnext:
            walker = walk_cmd(
                self._get_snmp_engine(),
                self._auth_data(),
                target,
                ContextData(),
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
            )
        else:
            walker = bulk_walk_cmd(
                self._get_snmp_engine(),
                self._auth_data(),
                target,
                ContextData(),
                0,
                self.max_repetitions,
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
            )
        async for error_indication, error_status, error_index, var_binds in walker:
            if error_indication:
                raise VSOLSNMPError(f"SNMP walk error on {base_oid}: {error_indication}")
            if error_status:
                raise VSOLSNMPError(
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
        if self.inter_walk_delay > 0:
            await asyncio.sleep(self.inter_walk_delay)
        return results

    async def _walk_optional_column(
        self,
        base_oid: str,
        *,
        use_getnext: bool = False,
    ) -> list[tuple[tuple[int, ...], Any]]:
        """Walk an optional SNMP column, returning [] on timeout/SNMP error."""
        try:
            return await self._walk_column(base_oid, use_getnext=use_getnext)
        except VSOLSNMPError as exc:
            logger.warning("Optional SNMP walk failed on %s (%s): %s", self.host, base_oid, exc)
            return []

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
            raise VSOLSNMPError(f"SNMP GET error: {error_indication}")
        if error_status:
            raise VSOLSNMPError(
                f"SNMP GET error status: {error_status.prettyPrint()} at index {error_index}"
            )
        return {str(oid).lstrip("."): val for oid, val in result_binds}

    async def fetch_pon_ports(self) -> list[PonPortRecord]:
        """Scrape all PON optical ports and their SFP optical metrics."""
        ports: dict[int, dict[str, Any]] = {}

        def _ensure_port(suffix: tuple[int, ...]) -> dict[str, Any] | None:
            if len(suffix) != 1:
                return None
            pon_idx = suffix[0]
            return ports.setdefault(
                pon_idx,
                {
                    "card_index": 0,
                    "port_index": pon_idx,
                    "port_name": "",
                    "port_type": "ge-epon",
                    "admin_status": "unknown",
                    "oper_status": "unknown",
                },
            )

        for suffix, val in await self._walk_optional_column(_OID_PON_PORT_DESCR):
            if (entry := _ensure_port(suffix)) is not None:
                entry["port_name"] = parse_snmp_str(val) or ""

        for suffix, val in await self._walk_optional_column(_OID_PON_PORT_ADMIN_STATUS):
            if (entry := _ensure_port(suffix)) is not None:
                code = parse_snmp_int(val)
                entry["admin_status"] = (
                    _VSOL_ADMIN_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        for suffix, val in await self._walk_column(_OID_PON_PORT_LINK_STATUS):
            if (entry := _ensure_port(suffix)) is not None:
                code = parse_snmp_int(val)
                entry["oper_status"] = (
                    _VSOL_OPER_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        # NOTE: Do not walk onuNumberTable (1.3.6.1.4.1.37950.1.1.5.12.1.27.1.3);
        # querying it hangs/crashes the VSOL V1600D snmpd daemon for ~2 minutes.
        for suffix, val in await self._walk_optional_column(_OID_PON_SFP_VOLTAGE):
            if (entry := _ensure_port(suffix)) is not None:
                entry["vcc_mv"] = parse_vsol_voltage_mv(val)

        for suffix, val in await self._walk_optional_column(_OID_PON_SFP_BIAS):
            if (entry := _ensure_port(suffix)) is not None:
                entry["bias_ma"] = parse_vsol_float(val)

        for suffix, val in await self._walk_optional_column(_OID_PON_SFP_TX_POWER):
            if (entry := _ensure_port(suffix)) is not None:
                entry["tx_power_dbm"] = parse_vsol_power_dbm(val)

        records: list[PonPortRecord] = []
        for pon_idx in sorted(ports):
            data = ports[pon_idx]
            if not data["port_name"]:
                data["port_name"] = f"PON 0/{pon_idx}"
            records.append(PonPortRecord(**data))
        return records

    async def fetch_all_onus(self) -> list[OnuRecord]:
        """Scrape all ONUs, status, distance, serial, and DDM/DOM optical metrics."""
        onus: dict[int, dict[str, Any]] = {}

        def _ensure_onu(suffix: tuple[int, ...]) -> dict[str, Any] | None:
            if len(suffix) != 2:
                return None
            pon_no, onu_no = suffix
            if pon_no <= 0 or onu_no <= 0:
                return None
            device_index = pack_device_index(1, 0, pon_no, onu_no)
            return onus.setdefault(
                device_index,
                {
                    "device_index": device_index,
                    "card_index": 0,
                    "pon_index": pon_no,
                    "onu_num": onu_no,
                    "onu_mac": "",
                },
            )

        for suffix, val in await self._walk_column(_OID_ONU_MAC):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["onu_mac"] = format_mac(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_DESCR):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["name"] = parse_snmp_str(val)

        for suffix, val in await self._walk_column(_OID_ONU_LINE_STATUS):
            if (entry := _ensure_onu(suffix)) is not None:
                code = parse_snmp_int(val)
                entry["oper_status"] = (
                    _VSOL_OPER_STATUS_MAP.get(code, "unknown") if code is not None else "unknown"
                )

        for suffix, val in await self._walk_optional_column(_OID_ONU_DISTANCE):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["distance_m"] = parse_snmp_int(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_LLID):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["llid_id"] = parse_snmp_int(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_SN_ID):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["onu_sn"] = parse_onu_sn(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_TEMP):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["temperature_c"] = parse_vsol_float(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_VOLTAGE):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["voltage_mv"] = parse_vsol_voltage_mv(val)

        for suffix, val in await self._walk_optional_column(_OID_ONU_BIAS):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["bias_ma"] = parse_vsol_float(val)

        for suffix, val in await self._walk_column(_OID_ONU_TX_POWER):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["tx_power_dbm"] = parse_vsol_power_dbm(val)

        for suffix, val in await self._walk_column(_OID_ONU_RX_POWER):
            if (entry := _ensure_onu(suffix)) is not None:
                entry["rx_power_dbm"] = parse_vsol_power_dbm(val)

        # NOTE: Do not walk onuRecievePowerTable (1.3.6.1.4.1.37950.1.1.5.12.1.28.1);
        # querying it hangs/crashes the VSOL V1600D snmpd daemon just like .12.1.26/.27.

        return [OnuRecord(**onus[idx]) for idx in sorted(onus)]

    async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
        """Scrape learned MAC addresses mapped to ONUs from macAddrTable and onuMacTable."""
        records: list[MacBindingRecord] = []
        switch_err: VSOLSNMPError | None = None
        onu_err: VSOLSNMPError | None = None

        # Primary: switch macAddrTable (walked via GETNEXT to avoid V1600D GETBULK truncation)
        try:
            sw_vlans: dict[tuple[int, ...], int | None] = {}
            for suffix, val in await self._walk_optional_column(
                _OID_SWITCH_MAC_VLAN, use_getnext=True
            ):
                sw_vlans[suffix] = parse_snmp_int(val)

            sw_ports: dict[tuple[int, ...], tuple[int, int]] = {}
            for suffix, val in await self._walk_column(_OID_SWITCH_MAC_PORT_ID, use_getnext=True):
                port_str = parse_snmp_str(val)
                if not port_str:
                    continue
                match = _EPON_PORT_ONU_PATTERN.search(port_str)
                if match is None:
                    continue
                pon_no = int(match.group(1))
                onu_no = int(match.group(2))
                if pon_no > 0 and onu_no > 0:
                    sw_ports[suffix] = (pon_no, onu_no)

            for suffix, val in await self._walk_column(_OID_SWITCH_MAC_ADDR, use_getnext=True):
                pon_onu = sw_ports.get(suffix)
                if pon_onu is None:
                    continue
                learned_mac = format_mac(val)
                if not learned_mac:
                    continue
                pon_no, onu_no = pon_onu
                records.append(
                    MacBindingRecord(
                        device_index=pack_device_index(1, 0, pon_no, onu_no),
                        learned_mac=learned_mac,
                        vlan_id=sw_vlans.get(suffix),
                        source="mac_addr_table",
                    )
                )
        except VSOLSNMPError as exc:
            switch_err = exc
            logger.debug("macAddrTable walk failed on %s: %s", self.host, exc)

        if records:
            return records

        # Fallback: onuMacTable (only queried if macAddrTable returned 0 bindings or failed)
        try:
            vlans: dict[tuple[int, int, int], int | None] = {}
            for suffix, val in await self._walk_column(_OID_ONU_MAC_VLAN):
                if len(suffix) == 3:
                    vlans[(suffix[0], suffix[1], suffix[2])] = parse_snmp_int(val)

            for suffix, val in await self._walk_column(_OID_ONU_MAC_ADDR):
                if len(suffix) != 3:
                    continue
                pon_no, onu_no, mac_num = suffix
                if pon_no <= 0 or onu_no <= 0:
                    continue
                learned_mac = format_mac(val)
                if not learned_mac:
                    continue
                records.append(
                    MacBindingRecord(
                        device_index=pack_device_index(1, 0, pon_no, onu_no),
                        learned_mac=learned_mac,
                        vlan_id=vlans.get((pon_no, onu_no, mac_num)),
                        source="onu_mac_table",
                    )
                )
        except VSOLSNMPError as exc:
            onu_err = exc
            logger.debug("onuMacTable walk failed on %s: %s", self.host, exc)

        if switch_err is not None and onu_err is not None:
            raise switch_err

        return records

    async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
        """Fetch live optical power for a single target ONU via targeted SNMP GET."""
        _, _, pon_no, onu_no = unpack_device_index(device_index)
        oid_temp = f"{_OID_ONU_TEMP}.{pon_no}.{onu_no}"
        oid_volt = f"{_OID_ONU_VOLTAGE}.{pon_no}.{onu_no}"
        oid_bias = f"{_OID_ONU_BIAS}.{pon_no}.{onu_no}"
        oid_tx = f"{_OID_ONU_TX_POWER}.{pon_no}.{onu_no}"
        oid_rx = f"{_OID_ONU_RX_POWER}.{pon_no}.{onu_no}"

        results = await self._get_oids([oid_temp, oid_volt, oid_bias, oid_tx, oid_rx])

        return OnuRecord(
            device_index=device_index,
            card_index=0,
            pon_index=pon_no,
            onu_num=onu_no,
            onu_mac="",
            rx_power_dbm=parse_vsol_power_dbm(results.get(oid_rx)),
            tx_power_dbm=parse_vsol_power_dbm(results.get(oid_tx)),
            bias_ma=parse_vsol_float(results.get(oid_bias)),
            voltage_mv=parse_vsol_voltage_mv(results.get(oid_volt)),
            temperature_c=parse_vsol_float(results.get(oid_temp)),
        )
