"""Pydantic v2 request and response schemas for the OLT Auto API."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class OltCreate(BaseModel):
    """Payload to register a managed OLT."""

    name: str = Field(..., min_length=1, max_length=100)
    brand: str = Field(default="cdata", min_length=1, max_length=32)
    technology: str = Field(default="epon", min_length=1, max_length=16)
    host: str = Field(..., min_length=1, max_length=255)
    snmp_port: int = Field(default=161, ge=1, le=65535)
    snmp_community_ro: str = Field(default="public", min_length=1, max_length=128)
    snmp_version: str = Field(default="v2c", max_length=8)
    is_active: bool = True


class OltResponse(BaseModel):
    """Managed OLT representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    brand: str
    technology: str
    host: str
    snmp_port: int
    snmp_version: str
    is_active: bool
    last_sync_at: datetime | None = None
    circuit_state: str


class PonPortResponse(BaseModel):
    """Stored OLT PON optical port representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    olt_id: int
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
    updated_at: datetime


class OnuResponse(BaseModel):
    """Stored ONU inventory representation."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    olt_id: int
    pon_port_id: int | None = None
    device_index: int
    card_index: int
    pon_index: int
    onu_num: int
    onu_mac: str
    onu_sn: str | None = None
    llid_id: int | None = None
    name: str | None = None
    oper_status: str
    distance_m: int | None = None
    updated_at: datetime


class SyncTriggerRequest(BaseModel):
    """Request body for manual Sync Now trigger."""

    olt_id: int | None = Field(
        default=None,
        description="Target OLT ID. Omit to sync all active OLTs.",
    )


class SyncResultResponse(BaseModel):
    """Result of an OLT sync execution."""

    olt_id: int
    olt_name: str
    sync_log_id: int | None = None
    status: str
    ports_synced: int = 0
    onus_synced: int = 0
    macs_synced: int = 0
    readings_recorded: int = 0
    error_message: str | None = None
    coalesced: bool = False


class SyncLogResponse(BaseModel):
    """Stored sync job audit log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    olt_id: int
    trigger_source: str
    status: str
    ports_synced: int
    onus_synced: int
    macs_synced: int
    error_message: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class TargetOnuOpticalResponse(BaseModel):
    """Targeted single-ONU optical power lookup response."""

    query_mac: str
    pppoe_username: str | None = None
    ppp_ip: str | None = None
    match_source: str
    olt_id: int
    olt_name: str
    card_index: int
    pon_index: int
    pon_port_name: str | None = None
    onu_num: int
    device_index: int
    onu_mac: str
    onu_sn: str | None = None
    oper_status: str
    rx_power_dbm: float | None = None
    tx_power_dbm: float | None = None
    olt_rx_power_dbm: float | None = None
    bias_ma: float | None = None
    voltage_mv: float | None = None
    temperature_c: float | None = None
    cached: bool
    recorded_at: datetime
