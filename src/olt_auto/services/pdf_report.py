"""PDF report generator for Admin-only OLT and per-PON user/optical exports."""

from __future__ import annotations

import io
from datetime import UTC, datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from olt_auto.db.repository import OltReportData, PonOnuReportRow


def _signal_label_and_color(row: PonOnuReportRow) -> tuple[str, colors.Color]:
    if row.oper_status.lower() in {"down", "offline"} or row.rx_power_dbm is None:
        return ("Offline", colors.HexColor("#6B7280"))
    if row.rx_power_dbm >= -25.0:
        return ("Good", colors.HexColor("#15803D"))
    if row.rx_power_dbm >= -28.0:
        return ("Weak", colors.HexColor("#B45309"))
    return ("Critical", colors.HexColor("#B91C1C"))


def _fmt_num(val: float | None, decimals: int = 2) -> str:
    if val is None:
        return "-"
    return f"{val:.{decimals}f}"


def build_olt_pon_pdf(report: OltReportData) -> bytes:
    """Render an OltReportData (single PON or full OLT) into PDF bytes."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"{report.olt_name} Report",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "OltTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=15,
        textColor=colors.white,
        leading=19,
        spaceAfter=2,
    )
    subtitle_style = ParagraphStyle(
        "OltSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        textColor=colors.HexColor("#E2E8F0"),
        leading=12,
    )
    pon_heading_style = ParagraphStyle(
        "PonHeading",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=11,
        textColor=colors.HexColor("#0F172A"),
        spaceBefore=8,
        spaceAfter=4,
    )
    note_style = ParagraphStyle(
        "SmallNote",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        textColor=colors.HexColor("#475569"),
        spaceAfter=6,
    )

    all_rows = [r for rows in report.rows_by_pon.values() for r in rows]
    total_onus = len(all_rows)
    online_onus = sum(1 for r in all_rows if r.oper_status.lower() == "up")
    offline_onus = total_onus - online_onus
    matched_users = sum(1 for r in all_rows if r.pppoe_username)

    scope_label = (
        f"PON {report.pon_filter}" if report.pon_filter is not None else "Full OLT (All PON Ports)"
    )
    generated_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    last_sync_str = (
        report.last_sync_at.strftime("%Y-%m-%d %H:%M UTC") if report.last_sync_at else "N/A"
    )

    story: list = []

    # Header banner table
    header_table = Table(
        [
            [Paragraph(f"{report.olt_name} — {scope_label}", title_style)],
            [
                Paragraph(
                    f"Brand: {report.brand} | Host: {report.host} | "
                    f"Last Sync: {last_sync_str} | Generated: {generated_str}",
                    subtitle_style,
                )
            ],
        ],
        colWidths=[186 * mm],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#0F172A")),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (0, 0), 8),
                ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 5 * mm))

    # Summary strip
    summary_table = Table(
        [
            [
                f"Total ONUs: {total_onus}",
                f"Online: {online_onus}",
                f"Offline: {offline_onus}",
                f"Matched PPPoE Users: {matched_users}",
            ]
        ],
        colWidths=[46.5 * mm] * 4,
    )
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F1F5F9")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(summary_table)
    story.append(Spacer(1, 4 * mm))

    if not report.rows_by_pon:
        story.append(Paragraph("No ONUs found in database for this selection.", note_style))
    else:
        col_widths = [16 * mm, 38 * mm, 34 * mm, 16 * mm, 20 * mm, 19 * mm, 16 * mm, 13 * mm, 14 * mm]
        for pon_num in sorted(report.rows_by_pon):
            pon_rows = report.rows_by_pon[pon_num]
            pon_up = sum(1 for r in pon_rows if r.oper_status.lower() == "up")
            pon_down = len(pon_rows) - pon_up
            story.append(
                Paragraph(
                    f"{report.olt_name} — PON {pon_num} "
                    f"(Total: {len(pon_rows)} | Online: {pon_up} | Offline: {pon_down})",
                    pon_heading_style,
                )
            )

            table_data: list[list[str]] = [
                [
                    "ONU",
                    "PPPoE User / Name",
                    "ONU MAC",
                    "Status",
                    "Rx (dBm)",
                    "Tx (dBm)",
                    "Temp",
                    "Dist",
                    "Health",
                ]
            ]
            row_styles: list[tuple] = [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 8),
                ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 1), (-1, -1), 7.8),
                ("ALIGN", (0, 0), (0, -1), "CENTER"),
                ("ALIGN", (3, 0), (-1, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]

            for idx, r in enumerate(pon_rows, start=1):
                if idx % 2 == 0:
                    row_styles.append(
                        ("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#F8FAFC"))
                    )
                user_label = r.pppoe_username or r.onu_name or "-"
                health_label, health_color = _signal_label_and_color(r)
                status_label = "UP" if r.oper_status.lower() == "up" else "DOWN"
                table_data.append(
                    [
                        f"{r.pon_index}/{r.onu_num}",
                        user_label[:26],
                        r.onu_mac or "-",
                        status_label,
                        _fmt_num(r.rx_power_dbm, 2),
                        _fmt_num(r.tx_power_dbm, 2),
                        f"{r.temperature_c:.1f}C" if r.temperature_c is not None else "-",
                        f"{r.distance_m}m" if r.distance_m is not None else "-",
                        health_label,
                    ]
                )
                row_styles.append(("TEXTCOLOR", (8, idx), (8, idx), health_color))
                row_styles.append(("FONTNAME", (8, idx), (8, idx), "Helvetica-Bold"))
                if status_label == "DOWN":
                    row_styles.append(
                        ("TEXTCOLOR", (3, idx), (3, idx), colors.HexColor("#B91C1C"))
                    )
                else:
                    row_styles.append(
                        ("TEXTCOLOR", (3, idx), (3, idx), colors.HexColor("#15803D"))
                    )

            tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
            tbl.setStyle(TableStyle(row_styles))
            story.append(tbl)
            story.append(Spacer(1, 4 * mm))

    doc.build(story)
    return buf.getvalue()
