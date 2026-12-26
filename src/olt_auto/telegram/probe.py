"""Live SNMP verification probe for OLT onboarding via Telegram `/add_olt`."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pysnmp.error import PySnmpError
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    get_cmd,
)

logger = logging.getLogger(__name__)

OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
OID_SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"


@dataclass(slots=True)
class OltProbeResult:
    """Result of a live SNMP system-group probe against an OLT."""

    reachable: bool
    sys_name: str | None = None
    sys_descr: str | None = None
    uptime_str: str | None = None
    sys_object_id: str | None = None
    error: str | None = None


def format_timeticks(ticks: int) -> str:
    """Format SNMP TimeTicks (centiseconds) as `Xd Xh Xm Xs`."""
    total_seconds = max(0, int(ticks) // 100)
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{days}d {hours}h {minutes}m {seconds}s"


def _is_missing(value: object) -> bool:
    cls_name = type(value).__name__.lower()
    return any(tok in cls_name for tok in ("nosuch", "endofmib"))


async def probe_olt_snmp(
    host: str,
    port: int = 161,
    community: str = "public",
    timeout: float = 5.0,
) -> OltProbeResult:
    """Verify SNMP reachability by querying standard MIB-II system OIDs."""
    snmp_engine = SnmpEngine()
    try:
        target = await UdpTransportTarget.create(
            (host, port),
            timeout=timeout,
            retries=1,
        )
        error_indication, error_status, error_index, var_binds = await get_cmd(
            snmp_engine,
            CommunityData(community, mpModel=1),
            target,
            ContextData(),
            ObjectType(ObjectIdentity(OID_SYS_DESCR)),
            ObjectType(ObjectIdentity(OID_SYS_OBJECT_ID)),
            ObjectType(ObjectIdentity(OID_SYS_UPTIME)),
            ObjectType(ObjectIdentity(OID_SYS_NAME)),
        )

        if error_indication:
            return OltProbeResult(reachable=False, error=str(error_indication))
        if error_status:
            err_msg = f"{error_status.prettyPrint()} at index {error_index}"
            return OltProbeResult(reachable=False, error=err_msg)

        sys_descr: str | None = None
        sys_object_id: str | None = None
        uptime_str: str | None = None
        sys_name: str | None = None

        for oid_obj, val_obj in var_binds:
            if _is_missing(val_obj):
                continue
            oid_str = str(oid_obj)
            if oid_str == OID_SYS_DESCR:
                sys_descr = val_obj.prettyPrint().strip() or None
            elif oid_str == OID_SYS_OBJECT_ID:
                sys_object_id = val_obj.prettyPrint().strip() or None
            elif oid_str == OID_SYS_UPTIME:
                try:
                    uptime_str = format_timeticks(int(val_obj))
                except (TypeError, ValueError):
                    uptime_str = val_obj.prettyPrint().strip() or None
            elif oid_str == OID_SYS_NAME:
                sys_name = val_obj.prettyPrint().strip() or None

        return OltProbeResult(
            reachable=True,
            sys_name=sys_name,
            sys_descr=sys_descr,
            uptime_str=uptime_str,
            sys_object_id=sys_object_id,
        )
    except (PySnmpError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("SNMP probe failed for %s:%s: %s", host, port, exc)
        return OltProbeResult(reachable=False, error=str(exc))
    finally:
        snmp_engine.close_dispatcher()
