"""HTML-safe Telegram message formatters for ONU optical cards, bulk results, and admin reports."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from html import escape
from typing import Any

TELEGRAM_MAX_MESSAGE_LENGTH = 4096

_OFFLINE_STATUSES: frozenset[str] = frozenset({"down", "offline", "deregistered", "los"})


def _get(obj: Any, *attrs: str, default: Any = None) -> Any:
    """Read the first available attribute or dict key from an object."""
    if obj is None:
        return default
    for attr in attrs:
        if isinstance(obj, dict):
            if attr in obj and obj[attr] is not None:
                return obj[attr]
        elif hasattr(obj, attr):
            val = getattr(obj, attr)
            if val is not None:
                return val
    return default


def signal_badge(
    rx_power_dbm: float | None,
    oper_status: str | None = None,
) -> tuple[str, str]:
    """Return `(emoji, label)` for ONU optical Rx power and operational status.

    Rules:
        - Offline/down status or missing Rx power -> ⚫ Offline
        - Rx >= -25.0 dBm -> 🟢 Good
        - -28.0 <= Rx < -25.0 dBm -> 🟡 Warning
        - Rx < -28.0 dBm -> 🔴 Critical
    """
    if oper_status and oper_status.strip().lower() in _OFFLINE_STATUSES:
        return ("⚫", "Offline")
    if rx_power_dbm is None:
        return ("⚫", "Offline")
    if rx_power_dbm >= -25.0:
        return ("🟢", "Good")
    if rx_power_dbm >= -28.0:
        return ("🟡", "Warning")
    return ("🔴", "Critical")


def _fmt_float(value: float | None, unit: str, decimals: int = 2) -> str:
    if value is None:
        return "N/A"
    return f"{value:.{decimals}f} {unit}"


def _fmt_voltage(voltage_mv: float | None) -> str:
    if voltage_mv is None:
        return "N/A"
    # Display in Volts if expressed in millivolts (e.g. 3330 mV -> 3.33 V)
    if voltage_mv >= 100.0:
        return f"{voltage_mv / 1000.0:.2f} V"
    return f"{voltage_mv:.2f} V"


def _fmt_distance(distance_m: int | None) -> str:
    if distance_m is None:
        return "N/A"
    if distance_m >= 1000:
        return f"{distance_m} m ({distance_m / 1000.0:.2f} km)"
    return f"{distance_m} m"


def _fmt_timestamp(ts: datetime | str | None) -> str:
    if ts is None:
        return "N/A"
    if isinstance(ts, str):
        return escape(ts)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_pon_onu_label(item: Any) -> str:
    pon_port_name = _get(item, "pon_port_name")
    pon_port = _get(item, "pon_port")
    if pon_port_name is None and pon_port is not None:
        pon_port_name = _get(pon_port, "port_name")

    onu = _get(item, "onu")
    card_index = _get(item, "card_index")
    if card_index is None and onu is not None:
        card_index = _get(onu, "card_index")
    pon_index = _get(item, "pon_index")
    if pon_index is None and onu is not None:
        pon_index = _get(onu, "pon_index")
    onu_num = _get(item, "onu_num")
    if onu_num is None and onu is not None:
        onu_num = _get(onu, "onu_num")

    if pon_port_name and onu_num is not None:
        return f"{pon_port_name}:{onu_num}"
    if card_index is not None and pon_index is not None and onu_num is not None:
        return f"EPON{card_index}/{pon_index}:{onu_num}"
    if pon_index is not None and onu_num is not None:
        return f"PON {pon_index} / ONU {onu_num}"
    return "N/A"


def format_optical_card(item: Any) -> str:
    """Format a single authorized ONU optical lookup result as an HTML Telegram card."""
    # Support both flat DTOs (e.g. DbUserLookupResult) and nested objects (e.g. DbUserOpticalResult)
    data = _get(item, "data") or item
    onu = _get(data, "onu")
    olt = _get(data, "olt")
    reading = _get(data, "latest_reading")
    ppp_user = _get(data, "ppp_user")

    username = str(_get(item, "username") or _get(data, "username") or _get(ppp_user, "username") or "Unknown")
    oper_status = _get(data, "oper_status") or _get(onu, "oper_status") or "unknown"
    rx_power = _get(data, "rx_power_dbm")
    if rx_power is None and reading is not None:
        rx_power = _get(reading, "rx_power_dbm")
    tx_power = _get(data, "tx_power_dbm")
    if tx_power is None and reading is not None:
        tx_power = _get(reading, "tx_power_dbm")
    olt_rx_power = _get(data, "olt_rx_power_dbm")
    if olt_rx_power is None and reading is not None:
        olt_rx_power = _get(reading, "olt_rx_power_dbm")
    temp_c = _get(data, "temperature_c")
    if temp_c is None and reading is not None:
        temp_c = _get(reading, "temperature_c")
    voltage_mv = _get(data, "voltage_mv")
    if voltage_mv is None and reading is not None:
        voltage_mv = _get(reading, "voltage_mv")
    bias_ma = _get(data, "bias_ma")
    if bias_ma is None and reading is not None:
        bias_ma = _get(reading, "bias_ma")
    distance_m = _get(data, "distance_m")
    if distance_m is None and onu is not None:
        distance_m = _get(onu, "distance_m")

    olt_name = _get(data, "olt_name") or _get(olt, "name") or "Unknown OLT"
    onu_mac = _get(data, "onu_mac") or _get(onu, "onu_mac") or _get(data, "mac_address") or _get(ppp_user, "mac_address")
    vlan_id = _get(item, "vlan_id")
    if vlan_id is None:
        vlan_id = _get(data, "vlan_id")
    last_synced = (
        _get(data, "recorded_at")
        or _get(reading, "recorded_at")
        or _get(data, "last_synced_at")
        or _get(ppp_user, "last_synced_at")
    )

    emoji, badge_label = signal_badge(rx_power, oper_status)
    pon_onu = _format_pon_onu_label(data)

    lines = [
        f"{emoji} <b>{escape(username)}</b> ({escape(badge_label)})",
        f"• <b>OLT / PON:</b> <code>{escape(str(olt_name))}</code> | <code>{escape(pon_onu)}</code>",
    ]
    if vlan_id is not None or onu_mac:
        meta_parts: list[str] = []
        if vlan_id is not None:
            meta_parts.append(f"VLAN <code>{escape(str(vlan_id))}</code>")
        if onu_mac:
            meta_parts.append(f"MAC <code>{escape(str(onu_mac))}</code>")
        lines.append(f"• <b>Info:</b> {' | '.join(meta_parts)}")

    rx_line = f"<b>Rx:</b> <code>{escape(_fmt_float(rx_power, 'dBm'))}</code> | <b>Tx:</b> <code>{escape(_fmt_float(tx_power, 'dBm'))}</code>"
    if olt_rx_power is not None:
        rx_line += f" | <b>OLT Rx:</b> <code>{escape(_fmt_float(olt_rx_power, 'dBm'))}</code>"
    lines.append(f"• {rx_line}")

    lines.append(
        f"• <b>DDM:</b> Temp <code>{escape(_fmt_float(temp_c, '°C', 1))}</code> | "
        f"Volt <code>{escape(_fmt_voltage(voltage_mv))}</code> | "
        f"Bias <code>{escape(_fmt_float(bias_ma, 'mA', 1))}</code>"
    )
    lines.append(
        f"• <b>Distance:</b> <code>{escape(_fmt_distance(distance_m))}</code> | "
        f"<b>Status:</b> <code>{escape(str(oper_status))}</code>"
    )
    lines.append(f"• <b>Last Synced:</b> <code>{_fmt_timestamp(last_synced)}</code>")
    return "\n".join(lines)


def _format_compact_ok_line(item: Any) -> str:
    """Format one authorized online ONU result as a single compact HTML line."""
    data = _get(item, "data") or item
    onu = _get(data, "onu")
    reading = _get(data, "latest_reading")
    ppp_user = _get(data, "ppp_user")

    username = str(
        _get(item, "username")
        or _get(data, "username")
        or _get(ppp_user, "username")
        or "Unknown"
    )
    oper_status = _get(data, "oper_status") or _get(onu, "oper_status")
    rx_power = _get(data, "rx_power_dbm")
    if rx_power is None and reading is not None:
        rx_power = _get(reading, "rx_power_dbm")
    tx_power = _get(data, "tx_power_dbm")
    if tx_power is None and reading is not None:
        tx_power = _get(reading, "tx_power_dbm")
    temp_c = _get(data, "temperature_c")
    if temp_c is None and reading is not None:
        temp_c = _get(reading, "temperature_c")

    emoji, _ = signal_badge(rx_power, oper_status)
    rx_str = f"{rx_power:.2f} (dBm)" if rx_power is not None else "N/A"
    tx_str = f"{tx_power:.2f} (dBm)" if tx_power is not None else "N/A"
    temp_str = f"{temp_c:.1f} °C" if temp_c is not None else "N/A"
    return f"{emoji} <b>{escape(username)}</b>: Rx: {rx_str}, Tx: {tx_str}, Temp {temp_str}"


def format_lookup_result(item: Any) -> str:
    """Format one lookup result line, never leaking unauthorized VLAN details."""
    status = str(_get(item, "status", default="ok")).lower()
    username = escape(str(_get(item, "username", default="Unknown")))

    if status == "ok":
        return _format_compact_ok_line(item)
    if status == "offline":
        return f"⚫ <b>{username}</b>: User offline"
    return f"❓ <b>{username}</b>: User not found"


def format_lookup_results(
    items: Sequence[Any],
    *,
    truncated: bool = False,
    total_requested: int | None = None,
    max_users: int | None = None,
) -> str:
    """Format single or multiple ONU lookup results in the compact signal update format."""
    if not items:
        return "❓ No usernames provided."

    lines = ["📋 <b>ONU Signal Level (dBm) Update</b>"]
    for item in items:
        lines.append(format_lookup_result(item))

    if truncated:
        cap_label = max_users if max_users is not None else len(items)
        if total_requested is not None:
            lines.append(
                f"⚠️ <i>Showing first {cap_label} of {total_requested} requested users (bulk limit).</i>"
            )
        else:
            lines.append(f"⚠️ <i>Showing first {cap_label} users (bulk limit reached).</i>")

    return "\n".join(lines)


format_bulk_results = format_lookup_results


def format_sync_report(report: Any) -> str:
    """Format a FullSyncReport (MikroTik PPPoE + all OLTs) for Admin notification."""
    total_ppp = _get(report, "total_ppp_users", default=0)
    online_ppp = _get(report, "online_ppp_users", default=0)
    duration_s = _get(report, "duration_s", default=0.0)
    olt_results = _get(report, "olt_results", default=[]) or []
    errors = _get(report, "errors", default=[]) or []
    trigger = _get(report, "trigger_source")

    status_icon = "✅" if not errors else "⚠️"
    header = f"{status_icon} <b>Full A-to-Z Sync Complete</b>"
    if trigger:
        header += f" (<code>{escape(str(trigger))}</code>)"

    lines = [
        header,
        f"• <b>MikroTik PPPoE:</b> <code>{total_ppp}</code> total (<code>{online_ppp}</code> online)",
        f"• <b>Duration:</b> <code>{float(duration_s):.2f}s</code>",
    ]
    onu_names_updated = _get(report, "onu_names_updated", default=0)
    if onu_names_updated:
        lines.append(
            f"• <b>Office ONU Names Auto-Corrected:</b> <code>{onu_names_updated}</code>"
        )

    if olt_results:
        lines.append("• <b>OLT Results:</b>")
        for res in olt_results:
            olt_name = escape(str(_get(res, "olt_name", default="unknown")))
            res_status = str(_get(res, "status", default="unknown"))
            icon = "🟢" if res_status == "success" else "🔴"
            ports = _get(res, "ports_synced", default=0)
            onus = _get(res, "onus_synced", default=0)
            macs = _get(res, "macs_synced", default=0)
            err = _get(res, "error_message")
            detail = f"ports={ports}, ONUs={onus}, MACs={macs}"
            if err:
                detail += f" — {escape(str(err))}"
            lines.append(f"  {icon} <b>{olt_name}</b> ({escape(res_status)}): {detail}")
    else:
        lines.append("• <b>OLT Results:</b> No active OLTs configured.")

    if errors:
        lines.append("• <b>Errors:</b>")
        for err in errors[:5]:
            lines.append(f"  - <code>{escape(str(err))}</code>")

    return "\n".join(lines)


def format_groups_list(groups: Sequence[Any]) -> str:
    """Format authorized Telegram groups and their allowed VLAN IDs."""
    if not groups:
        return "📋 <b>Authorized Groups</b>\nNo authorized groups configured."

    lines = [f"📋 <b>Authorized Groups ({len(groups)})</b>"]
    for grp in groups:
        chat_id = _get(grp, "chat_id", default="?")
        title = _get(grp, "title") or "Untitled"
        is_active = _get(grp, "is_active", default=True)
        vlans_raw = _get(grp, "vlan_ids")
        if vlans_raw is None:
            allowed_rel = _get(grp, "allowed_vlans", default=[]) or []
            vlans_raw = sorted(
                _get(v, "vlan_id") for v in allowed_rel if _get(v, "vlan_id") is not None
            )
        else:
            vlans_raw = sorted(vlans_raw)

        vlan_text = ", ".join(str(v) for v in vlans_raw) if vlans_raw else "None"
        humanizer_on = bool(_get(grp, "humanizer_enabled", default=True))
        delay_base = _get(grp, "delay_base_seconds")
        delay_max = _get(grp, "delay_max_seconds")
        if not humanizer_on:
            latency_text = "⚡ Instant (0s)"
        elif delay_base is not None:
            max_part = f"/{delay_max}s" if delay_max is not None else ""
            latency_text = f"⏱ Humanizer ({delay_base}s{max_part})"
        else:
            latency_text = "⏱ Humanizer (default)"
        icon = "🟢" if is_active else "⚫"
        lines.append(
            f"{icon} <b>{escape(str(title))}</b>\n"
            f"   Chat ID: <code>{escape(str(chat_id))}</code> | VLANs: <code>{escape(vlan_text)}</code>\n"
            f"   Mode: <code>{latency_text}</code>"
        )
    return "\n".join(lines)


def format_olts_list(olts: Sequence[Any]) -> str:
    """Format configured OLTs for `/olts`."""
    if not olts:
        return "🖥️ <b>Configured OLTs</b>\nNo OLTs found in database."

    lines = [f"🖥️ <b>Configured OLTs ({len(olts)})</b>"]
    for olt in olts:
        olt_id = _get(olt, "id")
        name = escape(str(_get(olt, "name", default="unknown")))
        brand = escape(str(_get(olt, "brand", default="?")))
        tech = escape(str(_get(olt, "technology", default="?")))
        host = escape(str(_get(olt, "host", default="?")))
        port = _get(olt, "snmp_port", default=161)
        is_active = _get(olt, "is_active", default=True)
        humanizer_on = bool(_get(olt, "humanizer_enabled", default=True))
        circuit = escape(str(_get(olt, "circuit_state", default="closed")))
        last_sync = _fmt_timestamp(_get(olt, "last_sync_at"))
        icon = "🟢" if is_active else "⚫"
        id_prefix = f"#{olt_id} " if olt_id is not None else ""
        mode_text = "⏱ Humanizer" if humanizer_on else "⚡ Instant (0s)"
        lines.append(
            f"{icon} {id_prefix}<b>{name}</b> ({brand}/{tech})\n"
            f"   Host: <code>{host}:{port}</code> | Mode: <code>{mode_text}</code>\n"
            f"   Circuit: <code>{circuit}</code> | Last Sync: <code>{last_sync}</code>"
        )
    return "\n".join(lines)


def format_latency_settings(olts: Sequence[Any], groups: Sequence[Any]) -> str:
    """Format per-OLT and per-Group humanizer / zero-latency settings for Admin."""
    lines = [
        "⚙️ <b>Latency &amp; Humanizer Settings</b>",
        "<i>(OLTs/Groups containing 'ANT Bogura' or 'Office' default to Instant 0s)</i>",
        "",
        "<b>OLT Modes:</b>",
    ]
    if olts:
        for olt in olts:
            name = escape(str(_get(olt, "name", default="unknown")))
            on = bool(_get(olt, "humanizer_enabled", default=True))
            badge = "⏱ Humanizer" if on else "⚡ Instant (0s)"
            lines.append(f"• <b>{name}</b>: <code>{badge}</code>")
    else:
        lines.append("• No OLTs registered.")

    lines.append("")
    lines.append("<b>Group Modes:</b>")
    if groups:
        for grp in groups:
            chat_id = _get(grp, "chat_id", default="?")
            title = escape(str(_get(grp, "title") or "Untitled"))
            on = bool(_get(grp, "humanizer_enabled", default=True))
            base = _get(grp, "delay_base_seconds")
            max_s = _get(grp, "delay_max_seconds")
            if not on:
                badge = "⚡ Instant (0s)"
            elif base is not None:
                badge = f"⏱ Custom ({base}s" + (f"/{max_s}s)" if max_s is not None else ")")
            else:
                badge = "⏱ Humanizer (default)"
            lines.append(f"• <b>{title}</b> (<code>{chat_id}</code>): <code>{badge}</code>")
    else:
        lines.append("• No groups registered.")

    lines.extend(
        [
            "",
            "<b>Quick Commands:</b>",
            "• <code>/set_olt_delay &lt;name_or_id&gt; &lt;on|off&gt;</code>",
            "• <code>/set_group_delay &lt;chat_id&gt; &lt;on|off|0|base_sec&gt; [max_sec]</code>",
        ]
    )
    return "\n".join(lines)


def format_mikrotiks_list(routers: Sequence[Any]) -> str:
    """Format registered MikroTik routers for `/mikrotiks` (never prints passwords)."""
    if not routers:
        return "🌐 <b>Registered MikroTik Routers</b>\nNo MikroTik routers found in database."

    lines = [f"🌐 <b>Registered MikroTik Routers ({len(routers)})</b>"]
    for router in routers:
        router_id = _get(router, "id", default="?")
        name = escape(str(_get(router, "name", default="unknown")))
        host = escape(str(_get(router, "host", default="?")))
        port = _get(router, "api_port", "port", default=8728)
        username = escape(str(_get(router, "username", default="?")))
        use_ssl = bool(_get(router, "use_ssl", default=False))
        is_active = bool(_get(router, "is_active", default=True))
        icon = "🟢" if is_active else "⚫"
        ssl_label = "Yes" if use_ssl else "No"
        active_label = "Active" if is_active else "Inactive"
        lines.append(
            f"{icon} #{escape(str(router_id))} <b>{name}</b> ({active_label})\n"
            f"   Host: <code>{host}:{port}</code> | User: <code>{username}</code> | "
            f"SSL: <code>{ssl_label}</code>"
        )
    return "\n".join(lines)


def format_olt_probe_preview(parsed: Any, probe: Any) -> str:
    """Format an HTML confirmation preview card for a verified OLT before saving."""
    name = escape(str(_get(parsed, "name", default="unknown")))
    brand = escape(str(_get(parsed, "brand", default="?")))
    host = escape(str(_get(parsed, "host", default="?")))
    port = _get(parsed, "snmp_port", default=161)

    sys_name = escape(str(_get(probe, "sys_name") or "N/A"))
    sys_descr = escape(str(_get(probe, "sys_descr") or "N/A"))
    uptime = escape(str(_get(probe, "uptime_str") or "N/A"))
    sys_oid = escape(str(_get(probe, "sys_object_id") or "N/A"))

    return "\n".join(
        [
            "🟢 <b>SNMP Verified — Confirm New OLT</b>",
            "",
            "<b>Proposed Configuration:</b>",
            f"• <b>Name:</b> <code>{name}</code>",
            f"• <b>Brand:</b> <code>{brand}</code>",
            f"• <b>Host:</b> <code>{host}:{port}</code>",
            "",
            "<b>Live SNMP Device Info:</b>",
            f"• <b>sysName:</b> <code>{sys_name}</code>",
            f"• <b>sysDescr:</b> <code>{sys_descr}</code>",
            f"• <b>Uptime:</b> <code>{uptime}</code>",
            f"• <b>sysObjectID:</b> <code>{sys_oid}</code>",
            "",
            "Click <b>Confirm Add OLT</b> to save this device to the database.",
        ]
    )


def format_status_report(
    *,
    total_ppp_users: int,
    online_ppp_users: int,
    total_olts: int,
    active_olts: int,
    total_onus: int,
    authorized_groups: int,
    last_sync_at: datetime | None = None,
) -> str:
    """Format overall system status for `/status`."""
    return "\n".join(
        [
            "📊 <b>OLT Auto System Status</b>",
            f"• <b>PPPoE Users:</b> <code>{total_ppp_users}</code> total (<code>{online_ppp_users}</code> online)",
            f"• <b>OLTs:</b> <code>{active_olts}/{total_olts}</code> active",
            f"• <b>ONUs Cached:</b> <code>{total_onus}</code>",
            f"• <b>Authorized Groups:</b> <code>{authorized_groups}</code>",
            f"• <b>Last OLT Sync:</b> <code>{_fmt_timestamp(last_sync_at)}</code>",
        ]
    )


def split_telegram_message(text: str, limit: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Split a long Telegram message on blank-line or newline boundaries within `limit`."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(block) <= limit:
            current = block
        else:
            # Fallback: split oversized single block by lines
            for line in block.split("\n"):
                line_cand = f"{current}\n{line}" if current else line
                if len(line_cand) <= limit:
                    current = line_cand
                else:
                    if current:
                        chunks.append(current)
                    current = line[:limit]

    if current:
        chunks.append(current)
    return chunks
