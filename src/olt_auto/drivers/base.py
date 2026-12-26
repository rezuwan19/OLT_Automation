"""Abstract base driver and normalized DTOs for multi-brand OLT support."""

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(slots=True)
class PonPortRecord:
    """Normalized OLT PON port state and optical transceiver metrics."""

    card_index: int
    port_index: int
    port_name: str
    port_type: str
    admin_status: str
    oper_status: str
    max_onu_support: int | None = None
    up_onu_count: int | None = None
    tx_power_dbm: float | None = None
    rx_power_dbm: float | None = None
    bias_ma: float | None = None
    vcc_mv: float | None = None


@dataclass(slots=True)
class OnuRecord:
    """Normalized ONU inventory, status, and optical metrics."""

    device_index: int
    card_index: int
    pon_index: int
    onu_num: int
    onu_mac: str
    onu_sn: str | None = None
    llid_id: int | None = None
    name: str | None = None
    oper_status: str = "unknown"
    distance_m: int | None = None
    rx_power_dbm: float | None = None
    tx_power_dbm: float | None = None
    olt_rx_power_dbm: float | None = None
    bias_ma: float | None = None
    voltage_mv: float | None = None
    temperature_c: float | None = None


@dataclass(slots=True)
class MacBindingRecord:
    """Normalized MAC-to-ONU binding learned from OLT tables."""

    device_index: int
    learned_mac: str
    vlan_id: int | None = None
    uni_port: int | None = None
    source: str = "onu_mac_table"


class BaseOLTDriver(ABC):
    """Vendor-agnostic interface for scraping OLTs and fetching targeted ONU power."""

    @abstractmethod
    async def fetch_pon_ports(self) -> list[PonPortRecord]:
        """Scrape all PON optical ports and their SFP optical metrics."""

    @abstractmethod
    async def fetch_all_onus(self) -> list[OnuRecord]:
        """Scrape all ONUs, status, distance, serial, and DDM/DOM optical metrics."""

    @abstractmethod
    async def fetch_mac_bindings(self) -> list[MacBindingRecord]:
        """Scrape learned MAC addresses mapped to ONUs."""

    @abstractmethod
    async def fetch_onu_optical_power(self, device_index: int) -> OnuRecord:
        """Fetch live optical power for a single target ONU only."""
