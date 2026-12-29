"""SQLAlchemy 2.0 ORM models for OLT Auto."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base for all database models."""


class MikrotikRouter(Base):
    """MikroTik RouterOS endpoint used for PPPoE -> MAC resolution."""

    __tablename__ = "mikrotik_routers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    api_port: Mapped[int] = mapped_column(Integer, default=8728, nullable=False)
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    password_enc: Mapped[str] = mapped_column(String(512), nullable=False)
    use_ssl: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OLT(Base):
    """Managed OLT device."""

    __tablename__ = "olts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    brand: Mapped[str] = mapped_column(String(32), default="cdata", nullable=False)
    technology: Mapped[str] = mapped_column(String(16), default="epon", nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    snmp_port: Mapped[int] = mapped_column(Integer, default=161, nullable=False)
    snmp_community_ro: Mapped[str] = mapped_column(String(128), default="public", nullable=False)
    snmp_version: Mapped[str] = mapped_column(String(8), default="v2c", nullable=False)
    telnet_port: Mapped[int] = mapped_column(Integer, default=23, nullable=False)
    telnet_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    telnet_password_enc: Mapped[str | None] = mapped_column(String(512), nullable=True)
    web_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    web_use_https: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    web_username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    web_password_enc: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    humanizer_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    circuit_state: Mapped[str] = mapped_column(String(16), default="closed", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    pon_ports: Mapped[list[PonPort]] = relationship(
        back_populates="olt", cascade="all, delete-orphan"
    )
    onus: Mapped[list[Onu]] = relationship(back_populates="olt", cascade="all, delete-orphan")
    mac_bindings: Mapped[list[MacBinding]] = relationship(
        back_populates="olt", cascade="all, delete-orphan"
    )
    sync_logs: Mapped[list[SyncLog]] = relationship(
        back_populates="olt", cascade="all, delete-orphan"
    )


class PonPort(Base):
    """OLT PON optical port and SFP transceiver metrics."""

    __tablename__ = "pon_ports"
    __table_args__ = (
        UniqueConstraint("olt_id", "card_index", "port_index", name="uq_pon_ports_olt_card_port"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    olt_id: Mapped[int] = mapped_column(
        ForeignKey("olts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    card_index: Mapped[int] = mapped_column(Integer, nullable=False)
    port_index: Mapped[int] = mapped_column(Integer, nullable=False)
    port_name: Mapped[str] = mapped_column(String(64), nullable=False)
    port_type: Mapped[str] = mapped_column(String(32), default="ge-epon", nullable=False)
    admin_status: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    oper_status: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    max_onu_support: Mapped[int | None] = mapped_column(Integer, nullable=True)
    up_onu_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tx_power_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    rx_power_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    bias_ma: Mapped[float | None] = mapped_column(Float, nullable=True)
    vcc_mv: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    olt: Mapped[OLT] = relationship(back_populates="pon_ports")
    onus: Mapped[list[Onu]] = relationship(back_populates="pon_port")


class Onu(Base):
    """Registered ONU/ONT inventory and current status."""

    __tablename__ = "onus"
    __table_args__ = (
        UniqueConstraint("olt_id", "device_index", name="uq_onus_olt_device_index"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    olt_id: Mapped[int] = mapped_column(
        ForeignKey("olts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pon_port_id: Mapped[int | None] = mapped_column(
        ForeignKey("pon_ports.id", ondelete="SET NULL"), nullable=True, index=True
    )
    device_index: Mapped[int] = mapped_column(BigInteger, nullable=False)
    card_index: Mapped[int] = mapped_column(Integer, nullable=False)
    pon_index: Mapped[int] = mapped_column(Integer, nullable=False)
    onu_num: Mapped[int] = mapped_column(Integer, nullable=False)
    onu_mac: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    onu_sn: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    llid_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    vendor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    oper_status: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    distance_m: Mapped[int | None] = mapped_column(Integer, nullable=True)
    offline_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    olt: Mapped[OLT] = relationship(back_populates="onus")
    pon_port: Mapped[PonPort | None] = relationship(back_populates="onus")
    mac_bindings: Mapped[list[MacBinding]] = relationship(
        back_populates="onu", cascade="all, delete-orphan"
    )
    optical_readings: Mapped[list[OpticalReading]] = relationship(
        back_populates="onu", cascade="all, delete-orphan"
    )


class MacBinding(Base):
    """Client/UNI MAC address learned behind an ONU."""

    __tablename__ = "mac_bindings"
    __table_args__ = (
        UniqueConstraint("olt_id", "learned_mac", name="uq_mac_bindings_olt_mac"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    olt_id: Mapped[int] = mapped_column(
        ForeignKey("olts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    onu_id: Mapped[int] = mapped_column(
        ForeignKey("onus.id", ondelete="CASCADE"), nullable=False, index=True
    )
    learned_mac: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    vlan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uni_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="onu_mac_table", nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    olt: Mapped[OLT] = relationship(back_populates="mac_bindings")
    onu: Mapped[Onu] = relationship(back_populates="mac_bindings")


class OpticalReading(Base):
    """Time-series ONU optical power and DDM/DOM telemetry."""

    __tablename__ = "optical_readings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    onu_id: Mapped[int] = mapped_column(
        ForeignKey("onus.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rx_power_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    tx_power_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    olt_rx_power_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    bias_ma: Mapped[float | None] = mapped_column(Float, nullable=True)
    voltage_mv: Mapped[float | None] = mapped_column(Float, nullable=True)
    temperature_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="full_sync", nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )

    onu: Mapped[Onu] = relationship(back_populates="optical_readings")


class SyncLog(Base):
    """Audit log for scheduled and manual OLT full-sync runs."""

    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    olt_id: Mapped[int] = mapped_column(
        ForeignKey("olts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trigger_source: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    ports_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    onus_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    macs_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    olt: Mapped[OLT] = relationship(back_populates="sync_logs")


class PppUser(Base):
    """Synced MikroTik PPPoE subscriber record for DB-first lookups."""

    __tablename__ = "ppp_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    mac_address: Mapped[str | None] = mapped_column(String(17), nullable=True, index=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    service: Mapped[str] = mapped_column(String(32), default="pppoe", nullable=False)
    interface_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mikrotik_vlan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    uptime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="ppp_active", nullable=False)
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class TelegramGroup(Base):
    """Authorized Telegram group chat for VLAN-scoped optical lookups."""

    __tablename__ = "telegram_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    humanizer_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    delay_base_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delay_max_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    allowed_vlans: Mapped[list[GroupAllowedVlan]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class GroupAllowedVlan(Base):
    """VLAN IDs accessible to a specific TelegramGroup."""

    __tablename__ = "group_allowed_vlans"
    __table_args__ = (
        UniqueConstraint("group_id", "vlan_id", name="uq_group_allowed_vlans_group_vlan"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("telegram_groups.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vlan_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)

    group: Mapped[TelegramGroup] = relationship(back_populates="allowed_vlans")
