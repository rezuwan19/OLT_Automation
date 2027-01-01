"""Telegram command and natural-text handlers with Admin & Group VLAN RBAC."""

from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from typing import Any

from sqlalchemy import func, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import ContextTypes

from olt_auto.config import settings
from olt_auto.db.models import OLT, Onu, PppUser, TelegramGroup
from olt_auto.db.repository import (
    get_group_allowed_vlans,
    get_olt_pon_report_data,
    get_telegram_group,
    is_zero_latency_label,
    list_mikrotik_routers,
    list_olts,
    list_telegram_groups,
    remove_mikrotik_router,
    remove_olt,
    remove_telegram_group,
    update_mikrotik_router,
    update_olt,
    update_telegram_group,
    upsert_mikrotik_router,
    upsert_olt,
    upsert_telegram_group_vlans,
)
from olt_auto.db.session import async_session_scope
from olt_auto.drivers.registry import list_supported_brands, normalize_brand_key
from olt_auto.services.lookup_service import DbUserLookupResult, LookupService
from olt_auto.services.pdf_report import build_olt_pon_pdf
from olt_auto.services.sync_service import SyncService
from olt_auto.telegram.formatter import (
    format_groups_list,
    format_latency_settings,
    format_lookup_results,
    format_mikrotiks_list,
    format_olt_probe_preview,
    format_olts_list,
    format_status_report,
    format_sync_report,
    split_telegram_message,
)
from olt_auto.telegram.parser import (
    _BRAND_ALIASES,
    parse_add_mikrotik_args,
    parse_add_olt_args,
    parse_allow_group_args,
    parse_command_query,
    parse_name_or_id_args,
    parse_natural_query,
    parse_remove_group_args,
)
from olt_auto.telegram.probe import probe_olt_snmp

logger = logging.getLogger(__name__)

_GROUP_ACK_TEMPLATES: tuple[str, ...] = (
    "Checking, please allow some time...",
    "Let us check, please allow {eta}...",
    "Checking on this, give us {eta}...",
)


def compute_group_delay_seconds(
    user_count: int,
    *,
    base_seconds: int | None = None,
    per_extra_seconds: int | None = None,
    max_seconds: int | None = None,
    jitter_seconds: int | None = None,
) -> tuple[float, str]:
    """Compute a human-like response delay and ETA string scaled by user count."""
    base = settings.group_delay_base_seconds if base_seconds is None else base_seconds
    per_extra = (
        settings.group_delay_per_extra_user_seconds
        if per_extra_seconds is None
        else per_extra_seconds
    )
    max_sec = settings.group_delay_max_seconds if max_seconds is None else max_seconds
    jitter_sec = settings.group_delay_jitter_seconds if jitter_seconds is None else jitter_seconds

    raw = base + max(0, user_count - 1) * per_extra
    clamped = min(raw, max_sec)
    jitter = random.uniform(-jitter_sec, jitter_sec) if jitter_sec > 0 else 0.0
    delay = max(5.0, float(clamped) + jitter)

    if delay < 75.0:
        eta = "~1 minute"
    elif delay < 115.0:
        eta = "~1-2 minutes"
    elif delay < 180.0:
        eta = "~2-3 minutes"
    elif delay < 240.0:
        eta = "~3-4 minutes"
    elif delay < 315.0:
        eta = "~4-5 minutes"
    else:
        eta = "~5-6 minutes"

    return (delay, eta)


class TelegramBotHandlers:
    """Handlers for Admin control commands and Group VLAN-scoped optical lookups."""

    def __init__(
        self,
        *,
        admin_chat_id: int | None,
        sync_service: SyncService,
        lookup_service: LookupService,
        session_factory: Callable[[], Any] = async_session_scope,
        bulk_max_users: int | None = None,
        group_delay_enabled: bool | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._admin_chat_id = admin_chat_id
        self._sync_service = sync_service
        self._lookup_service = lookup_service
        self._session_factory = session_factory
        self._bulk_max_users = bulk_max_users
        self._group_delay_enabled = group_delay_enabled
        self._sleep = sleep_fn
        self._sync_lock = asyncio.Lock()

    @property
    def effective_bulk_max_users(self) -> int:
        if self._bulk_max_users is not None:
            return max(1, self._bulk_max_users)
        return max(1, int(getattr(settings, "telegram_bulk_max_users", 20)))

    def _is_admin_chat(self, update: Update) -> bool:
        chat = update.effective_chat
        if chat is None or self._admin_chat_id is None:
            return False
        return chat.id == self._admin_chat_id

    @staticmethod
    async def _reply_html(
        update: Update,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        chunks = split_telegram_message(text)
        for idx, chunk in enumerate(chunks):
            kwargs: dict[str, Any] = {"parse_mode": ParseMode.HTML}
            if reply_markup is not None and idx == len(chunks) - 1:
                kwargs["reply_markup"] = reply_markup

            for attempt in range(2):
                try:
                    await message.reply_text(chunk, **kwargs)
                    break
                except (TimedOut, NetworkError):
                    if attempt == 0:
                        logger.warning("Telegram reply_text timed out/network error; retrying once")
                        await asyncio.sleep(0.5)
                    else:
                        raise

    async def _require_admin(self, update: Update) -> bool:
        if self._is_admin_chat(update):
            return True
        await self._reply_html(update, "⛔ <b>Unauthorized.</b> Admin access required.")
        return False

    async def handle_start_or_help(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Show usage help tailored to Admin vs authorized group vs unauthorized chat."""
        del context
        chat = update.effective_chat
        if chat is None:
            return

        if self._is_admin_chat(update):
            text = (
                "🤖 <b>OLT Auto Bot — Admin Panel</b>\n\n"
                "<b>Group &amp; VLAN Commands:</b>\n"
                "• <code>/allow_group &lt;chat_id&gt; &lt;vlan1,vlan2,...&gt; [title]</code>\n"
                "• <code>/edit_group &lt;chat_id&gt; &lt;title|vlans|delay|active&gt; &lt;value&gt;</code>\n"
                "• <code>/set_group_delay &lt;chat_id&gt; &lt;on|off|0|base_sec&gt; [max_sec]</code>\n"
                "• <code>/remove_group &lt;chat_id&gt;</code>\n"
                "• <code>/groups</code> — List authorized groups, VLANs &amp; latency mode\n\n"
                "<b>OLT &amp; MikroTik Management:</b>\n"
                "• <code>/add_olt &lt;name&gt; &lt;brand&gt; &lt;host&gt; [snmp_port] [community]</code>\n"
                "• <code>/set_olt_web &lt;name_or_id&gt; &lt;web_port&gt; &lt;user&gt; &lt;pass&gt; [https|http]</code>\n"
                "• <code>/sync_onu_names &lt;olt_name&gt;</code> — Write PPPoE names to HSGQ Office OLT\n"
                "• <code>/edit_olt &lt;name_or_id&gt; &lt;name|host|port|community|brand|delay|active&gt; &lt;value&gt;</code>\n"
                "• <code>/set_olt_delay &lt;name_or_id&gt; &lt;on|off&gt;</code>\n"
                "• <code>/remove_olt &lt;name_or_id&gt;</code>\n"
                "• <code>/olts</code> — List configured OLTs\n"
                "• <code>/add_mikrotik &lt;name&gt; &lt;host&gt; &lt;port&gt; &lt;user&gt; &lt;pass&gt; [ssl]</code>\n"
                "• <code>/edit_mikrotik &lt;name_or_id&gt; &lt;name|host|port|username|password|ssl|active&gt; &lt;value&gt;</code>\n"
                "• <code>/remove_mikrotik &lt;name_or_id&gt;</code>\n"
                "• <code>/mikrotiks</code> — List registered MikroTik routers\n\n"
                "<b>Sync &amp; System:</b>\n"
                "• <code>/menu</code> — Admin quick-action panel\n"
                "• <code>/report [olt_name] [pon_no]</code> — Export OLT / PON PDF report\n"
                "• <code>/delays</code> — View all OLT/Group latency settings\n"
                "• <code>/sync</code> — Trigger full MikroTik + OLT sync\n"
                "• <code>/status</code> — System &amp; DB summary\n\n"
                "<b>Optical Power Lookup (all VLANs):</b>\n"
                "• <code>/power USER1 [USER2, ...]</code>\n"
                "• <code>/laser USER1</code> or <code>/onu USER1</code>\n"
                "• Natural text: <code>USER1 laser</code> or <code>laser USER1, USER2</code>"
            )
            await self._reply_html(update, text)
            return

        async with self._session_factory() as session:
            allowed_vlans = await get_group_allowed_vlans(session, chat.id)

        if allowed_vlans is not None:
            vlan_list = ", ".join(str(v) for v in sorted(allowed_vlans)) or "None"
            text = (
                "📡 <b>OLT Auto Optical Power Bot</b>\n"
                f"Authorized VLANs: <code>{escape(vlan_list)}</code>\n\n"
                "<b>How to check ONU optical power:</b>\n"
                "• <code>/power USERNAME</code> (or multiple separated by space/comma/newline)\n"
                "• <code>/laser USERNAME</code> or <code>/onu USERNAME</code>\n"
                "• Natural text: <code>SHAFIQUL-KD laser</code> or <code>laser USER1, USER2</code>"
            )
            await self._reply_html(update, text)
            return

        await self._reply_html(
            update,
            f"⛔ This chat (<code>{chat.id}</code>) is not authorized yet. "
            "Ask the administrator to authorize this group.",
        )

    async def handle_allow_group(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/allow_group <chat_id> <vlan1,vlan2,...> [title]`."""
        if not await self._require_admin(update):
            return

        try:
            parsed = parse_allow_group_args(context.args or [])
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        async with self._session_factory() as session:
            group = await upsert_telegram_group_vlans(
                session,
                parsed.chat_id,
                parsed.vlan_ids,
                title=parsed.title,
            )
            title = group.title or "Untitled"

        vlan_str = ", ".join(str(v) for v in sorted(parsed.vlan_ids))
        await self._reply_html(
            update,
            f"✅ <b>Group Authorized</b>\n"
            f"• <b>Title:</b> {escape(title)}\n"
            f"• <b>Chat ID:</b> <code>{parsed.chat_id}</code>\n"
            f"• <b>Allowed VLANs:</b> <code>{escape(vlan_str)}</code>",
        )

    async def handle_remove_group(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/remove_group <chat_id>`."""
        if not await self._require_admin(update):
            return

        try:
            target_chat_id = parse_remove_group_args(context.args or [])
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        async with self._session_factory() as session:
            removed = await remove_telegram_group(session, target_chat_id)

        if removed:
            await self._reply_html(
                update,
                f"🗑️ Removed authorization for group <code>{target_chat_id}</code>.",
            )
        else:
            await self._reply_html(
                update,
                f"❓ Group <code>{target_chat_id}</code> was not found.",
            )

    async def handle_groups(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/groups`."""
        del context
        if not await self._require_admin(update):
            return

        async with self._session_factory() as session:
            groups = await list_telegram_groups(session)

        await self._reply_html(update, format_groups_list(groups))

    async def handle_sync(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/sync` triggers full A-to-Z MikroTik + OLT sync."""
        del context
        if not await self._require_admin(update):
            return

        if self._sync_lock.locked():
            await self._reply_html(
                update,
                "⏳ A full sync is already in progress. Please wait for it to finish.",
            )
            return

        async with self._sync_lock:
            try:
                await self._reply_html(
                    update,
                    "⏳ <b>Starting full A-to-Z sync</b> (MikroTik PPPoE + all active OLTs)...",
                )
            except (TelegramError, OSError) as exc:
                logger.warning("Failed to send interim /sync status message: %s", exc)
            try:
                report = await self._sync_service.sync_all_full(trigger_source="telegram_admin")
            except Exception as exc:
                logger.exception("Telegram /sync command failed")
                await self._reply_html(
                    update,
                    f"🔴 <b>Sync Failed:</b> <code>{escape(str(exc))}</code>",
                )
                return

            await self._reply_html(update, format_sync_report(report))

    async def handle_status(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/status` reports DB & sync health counts."""
        del context
        if not await self._require_admin(update):
            return

        async with self._session_factory() as session:
            total_ppp = (await session.execute(select(func.count(PppUser.id)))).scalar_one()
            online_ppp = (
                await session.execute(
                    select(func.count(PppUser.id)).where(PppUser.online.is_(True))
                )
            ).scalar_one()
            total_olts = (await session.execute(select(func.count(OLT.id)))).scalar_one()
            active_olts = (
                await session.execute(select(func.count(OLT.id)).where(OLT.is_active.is_(True)))
            ).scalar_one()
            total_onus = (await session.execute(select(func.count(Onu.id)))).scalar_one()
            authorized_groups = (
                await session.execute(
                    select(func.count(TelegramGroup.id)).where(TelegramGroup.is_active.is_(True))
                )
            ).scalar_one()
            last_sync_at = (await session.execute(select(func.max(OLT.last_sync_at)))).scalar_one()

        text = format_status_report(
            total_ppp_users=int(total_ppp),
            online_ppp_users=int(online_ppp),
            total_olts=int(total_olts),
            active_olts=int(active_olts),
            total_onus=int(total_onus),
            authorized_groups=int(authorized_groups),
            last_sync_at=last_sync_at,
        )
        await self._reply_html(update, text)

    async def handle_olts(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/olts` lists configured OLTs."""
        del context
        if not await self._require_admin(update):
            return

        async with self._session_factory() as session:
            olts = await list_olts(session)

        await self._reply_html(update, format_olts_list(olts))

    async def handle_add_olt(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/add_olt <name> <brand> <host> [snmp_port] [community]` with live SNMP probe."""
        if not await self._require_admin(update):
            return

        try:
            parsed = parse_add_olt_args(context.args or [])
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        try:
            await self._reply_html(
                update,
                f"🔍 Verifying SNMP on <code>{escape(parsed.host)}:{parsed.snmp_port}</code>...",
            )
        except (TelegramError, OSError) as exc:
            logger.warning("Failed to send interim /add_olt status message: %s", exc)

        bot_data = getattr(context, "bot_data", None)
        if bot_data is None:
            bot_data = {}
            context.bot_data = bot_data

        probe_fn = bot_data.get("olt_probe_fn", probe_olt_snmp)
        probe = await probe_fn(
            host=parsed.host,
            port=parsed.snmp_port,
            community=parsed.snmp_community,
        )

        if not probe.reachable:
            err_text = escape(str(probe.error or "No SNMP response"))
            await self._reply_html(
                update,
                f"🔴 <b>SNMP Verification Failed</b>\n"
                f"• <b>Host:</b> <code>{escape(parsed.host)}:{parsed.snmp_port}</code>\n"
                f"• <b>Error:</b> <code>{err_text}</code>\n"
                f"OLT <code>{escape(parsed.name)}</code> was <b>not</b> saved.",
            )
            return

        token = secrets.token_hex(4)
        pending_olts = bot_data.setdefault("pending_olts", {})
        pending_olts[token] = parsed

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Confirm Add OLT",
                        callback_data=f"olt_confirm:{token}",
                    ),
                    InlineKeyboardButton(
                        "❌ Cancel",
                        callback_data=f"olt_cancel:{token}",
                    ),
                ]
            ]
        )

        await self._reply_html(
            update,
            format_olt_probe_preview(parsed, probe),
            reply_markup=keyboard,
        )

    async def handle_olt_confirm_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only callback handler for `olt_confirm:<token>` and `olt_cancel:<token>`."""
        query = update.callback_query
        if query is None or not query.data:
            return

        if not self._is_admin_chat(update):
            await query.answer("Unauthorized. Admin access required.", show_alert=True)
            return

        await query.answer()

        if ":" not in query.data:
            return
        action, token = query.data.split(":", 1)

        bot_data = getattr(context, "bot_data", None) or {}
        pending_olts = bot_data.get("pending_olts", {})
        pending = pending_olts.pop(token, None)

        if pending is None:
            await query.edit_message_text(
                "⚠️ This OLT confirmation request has expired or was already processed.",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "olt_cancel":
            await query.edit_message_text(
                f"❌ Cancelled adding OLT <code>{escape(pending.name)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        if action != "olt_confirm":
            return

        async with self._session_factory() as session:
            olt = await upsert_olt(
                session,
                name=pending.name,
                brand=pending.brand,
                host=pending.host,
                snmp_port=pending.snmp_port,
                snmp_community=pending.snmp_community,
            )
            olt_id = olt.id
            olt_name = olt.name
            olt_brand = olt.brand
            olt_tech = olt.technology
            olt_host = olt.host
            olt_port = olt.snmp_port

        await query.edit_message_text(
            f"✅ <b>OLT Saved</b>\n"
            f"• <b>ID:</b> <code>#{olt_id}</code>\n"
            f"• <b>Name:</b> <code>{escape(olt_name)}</code>\n"
            f"• <b>Brand:</b> <code>{escape(olt_brand)}/{escape(olt_tech)}</code>\n"
            f"• <b>Host:</b> <code>{escape(olt_host)}:{olt_port}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def handle_remove_olt(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/remove_olt <name_or_id>`."""
        if not await self._require_admin(update):
            return

        try:
            target = parse_name_or_id_args(context.args or [], command="remove_olt")
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        async with self._session_factory() as session:
            removed = await remove_olt(session, target)

        if removed:
            await self._reply_html(
                update,
                f"🗑️ Removed OLT <code>{escape(str(target))}</code>.",
            )
        else:
            await self._reply_html(
                update,
                f"❓ OLT <code>{escape(str(target))}</code> was not found.",
            )

    async def handle_add_mikrotik(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/add_mikrotik <name> <host> <port> <username> <password> [ssl]`."""
        if not await self._require_admin(update):
            return

        try:
            parsed = parse_add_mikrotik_args(context.args or [])
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        async with self._session_factory() as session:
            router = await upsert_mikrotik_router(
                session,
                name=parsed.name,
                host=parsed.host,
                port=parsed.port,
                username=parsed.username,
                password=parsed.password,
                use_ssl=parsed.use_ssl,
            )
            router_id = router.id
            router_name = router.name
            router_host = router.host
            router_port = router.api_port
            router_user = router.username
            router_ssl = router.use_ssl

        ssl_label = "Yes" if router_ssl else "No"
        await self._reply_html(
            update,
            f"✅ <b>MikroTik Router Saved</b>\n"
            f"• <b>ID:</b> <code>#{router_id}</code>\n"
            f"• <b>Name:</b> <code>{escape(router_name)}</code>\n"
            f"• <b>Host:</b> <code>{escape(router_host)}:{router_port}</code>\n"
            f"• <b>Username:</b> <code>{escape(router_user)}</code>\n"
            f"• <b>Password:</b> <code>********</code>\n"
            f"• <b>SSL:</b> <code>{ssl_label}</code>",
        )

    async def handle_remove_mikrotik(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/remove_mikrotik <name_or_id>`."""
        if not await self._require_admin(update):
            return

        try:
            target = parse_name_or_id_args(context.args or [], command="remove_mikrotik")
        except ValueError as exc:
            await self._reply_html(update, f"⚠️ {escape(str(exc))}")
            return

        async with self._session_factory() as session:
            removed = await remove_mikrotik_router(session, target)

        if removed:
            await self._reply_html(
                update,
                f"🗑️ Removed MikroTik router <code>{escape(str(target))}</code>.",
            )
        else:
            await self._reply_html(
                update,
                f"❓ MikroTik router <code>{escape(str(target))}</code> was not found.",
            )

    async def handle_mikrotiks(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/mikrotiks` lists registered MikroTik routers (no passwords)."""
        del context
        if not await self._require_admin(update):
            return

        async with self._session_factory() as session:
            routers = await list_mikrotik_routers(session)

        await self._reply_html(update, format_mikrotiks_list(routers))

    async def handle_delays(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/delays` shows latency/humanizer settings for all OLTs and groups."""
        del context
        if not await self._require_admin(update):
            return

        async with self._session_factory() as session:
            olts = await list_olts(session)
            groups = await list_telegram_groups(session)

        await self._reply_html(update, format_latency_settings(olts, groups))

    async def handle_set_olt_delay(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/set_olt_delay <name_or_id> <on|off>`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) != 2:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/set_olt_delay &lt;name_or_id&gt; &lt;on|off&gt;</code>",
            )
            return

        target, raw_mode = args[0].strip(), args[1].strip().lower()
        if raw_mode in {"on", "true", "1", "yes", "humanizer"}:
            enabled = True
        elif raw_mode in {"off", "false", "0", "no", "instant"}:
            enabled = False
        else:
            await self._reply_html(update, "⚠️ Mode must be <code>on</code> or <code>off</code>.")
            return

        async with self._session_factory() as session:
            olt = await update_olt(session, target, humanizer_enabled=enabled)

        if olt is None:
            await self._reply_html(update, f"❓ OLT <code>{escape(target)}</code> not found.")
            return

        badge = "⏱ Humanizer ON" if enabled else "⚡ Instant (0s latency)"
        await self._reply_html(
            update,
            f"✅ Updated OLT <b>{escape(olt.name)}</b> → <code>{badge}</code>",
        )

    async def handle_set_group_delay(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/set_group_delay <chat_id> <on|off|0|base_sec> [max_sec]`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) < 2 or len(args) > 3:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/set_group_delay &lt;chat_id&gt; &lt;on|off|0|base_sec&gt; [max_sec]</code>",
            )
            return

        try:
            chat_id = int(args[0].strip())
        except ValueError:
            await self._reply_html(update, f"⚠️ Invalid chat_id: <code>{escape(args[0])}</code>")
            return

        raw_val = args[1].strip().lower()
        humanizer_enabled: bool
        delay_base: int | None = None
        delay_max: int | None = None
        clear_custom = False

        if raw_val in {"off", "0", "false", "no", "instant"}:
            humanizer_enabled = False
            clear_custom = True
        elif raw_val in {"on", "true", "yes", "default", "humanizer"}:
            humanizer_enabled = True
            clear_custom = True
        else:
            try:
                delay_base = int(raw_val)
                if delay_base < 1 or delay_base > 1800:
                    raise ValueError
            except ValueError:
                await self._reply_html(
                    update,
                    "⚠️ Value must be <code>on</code>, <code>off</code>, <code>0</code>, or seconds (1-1800).",
                )
                return
            humanizer_enabled = True
            if len(args) == 3:
                try:
                    delay_max = int(args[2].strip())
                    if delay_max < delay_base or delay_max > 3600:
                        raise ValueError
                except ValueError:
                    await self._reply_html(
                        update,
                        "⚠️ max_sec must be an integer >= base_sec (up to 3600).",
                    )
                    return

        async with self._session_factory() as session:
            group = await update_telegram_group(
                session,
                chat_id,
                humanizer_enabled=humanizer_enabled,
                delay_base_seconds=delay_base,
                delay_max_seconds=delay_max,
                clear_custom_delays=clear_custom,
            )

        if group is None:
            await self._reply_html(
                update,
                f"❓ Group <code>{chat_id}</code> not found. Authorize it first with <code>/allow_group</code>.",
            )
            return

        if not humanizer_enabled:
            mode_str = "⚡ Instant (0s latency)"
        elif delay_base is not None:
            mode_str = f"⏱ Custom ({delay_base}s" + (
                f" / max {delay_max}s)" if delay_max is not None else ")"
            )
        else:
            mode_str = "⏱ Humanizer (default)"
        await self._reply_html(
            update,
            f"✅ Updated Group <b>{escape(group.title or str(chat_id))}</b> "
            f"(<code>{chat_id}</code>) → <code>{mode_str}</code>",
        )

    async def handle_set_olt_web(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/set_olt_web <name_or_id> <web_port> <username> <password> [https|http]`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) < 4 or len(args) > 5:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/set_olt_web &lt;name_or_id&gt; &lt;web_port&gt; &lt;username&gt; &lt;password&gt; [https|http]</code>",
            )
            return

        target = args[0].strip()
        try:
            web_port = int(args[1].strip())
            if not (1 <= web_port <= 65535):
                raise ValueError
        except ValueError:
            await self._reply_html(update, "⚠️ web_port must be an integer 1-65535.")
            return

        web_username = args[2].strip()
        web_password = args[3]
        web_use_https = True
        if len(args) == 5:
            scheme = args[4].strip().lower()
            if scheme in {"http", "no", "false", "0"}:
                web_use_https = False
            elif scheme in {"https", "yes", "true", "1", "ssl"}:
                web_use_https = True
            else:
                await self._reply_html(update, "⚠️ Scheme must be <code>https</code> or <code>http</code>.")
                return

        async with self._session_factory() as session:
            olt = await update_olt(
                session,
                target,
                web_port=web_port,
                web_use_https=web_use_https,
                web_username=web_username,
                web_password=web_password,
            )

        if olt is None:
            await self._reply_html(update, f"❓ OLT <code>{escape(target)}</code> not found.")
            return

        scheme_label = "https" if web_use_https else "http"
        await self._reply_html(
            update,
            f"✅ <b>OLT Web API Credentials Saved</b>\n"
            f"• <b>OLT:</b> <code>{escape(olt.name)}</code>\n"
            f"• <b>URL:</b> <code>{scheme_label}://{escape(olt.host)}:{web_port}</code>\n"
            f"• <b>Username:</b> <code>{escape(web_username)}</code>\n"
            f"• <b>Password:</b> <code>********</code>\n"
            "Run <code>/sync</code> to pull PON MAC bindings.",
        )

    async def handle_sync_onu_names(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/sync_onu_names <olt_name_or_id>` writes PPPoE usernames to HSGQ Office OLTs."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) != 1:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/sync_onu_names &lt;olt_name_or_id&gt;</code>",
            )
            return

        target = args[0].strip()
        await self._reply_html(
            update,
            f"⏳ Syncing MikroTik PPPoE usernames into ONU Name fields on <code>{escape(target)}</code>...",
        )
        res = await self._sync_service.sync_hsgq_onu_names(target)
        if not res.get("ok") and "error" in res:
            await self._reply_html(update, f"❌ {escape(str(res['error']))}")
            return

        lines = [
            f"{'✅' if res['ok'] else '⚠️'} <b>HSGQ ONU Name Sync — {escape(str(res['olt_name']))}</b>",
            f"• <b>Matched Users:</b> <code>{res['matched_total']}</code>",
            f"• <b>Already Named:</b> <code>{res['already_synced']}</code>",
            f"• <b>Updated on OLT:</b> <code>{res['updated']}/{res['attempted']}</code>",
        ]
        if res.get("errors"):
            lines.append("• <b>Errors:</b>")
            for err in res["errors"][:5]:
                lines.append(f"  - <code>{escape(str(err))}</code>")
        await self._reply_html(update, "\n".join(lines))

    async def handle_edit_olt(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/edit_olt <name_or_id> <name|host|port|community|brand|delay|active> <value>`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) < 3:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/edit_olt &lt;name_or_id&gt; &lt;name|host|port|community|brand|delay|active&gt; &lt;value&gt;</code>",
            )
            return

        target = args[0].strip()
        field = args[1].strip().lower()
        value = " ".join(args[2:]).strip()
        kwargs: dict[str, Any] = {}

        if field == "name":
            kwargs["name"] = value
        elif field == "host":
            kwargs["host"] = value
        elif field in {"port", "snmp_port"}:
            try:
                port = int(value)
                if not (1 <= port <= 65535):
                    raise ValueError
            except ValueError:
                await self._reply_html(update, "⚠️ Port must be 1-65535.")
                return
            kwargs["snmp_port"] = port
        elif field in {"community", "snmp_community"}:
            kwargs["snmp_community"] = value
        elif field == "brand":
            norm = normalize_brand_key(value)
            brand_key = _BRAND_ALIASES.get(norm, norm)
            valid = list_supported_brands()
            if brand_key not in valid:
                await self._reply_html(
                    update,
                    f"⚠️ Unsupported brand <code>{escape(value)}</code>. Supported: <code>{escape(', '.join(valid))}</code>",
                )
                return
            kwargs["brand"] = brand_key
        elif field in {"delay", "humanizer"}:
            low = value.lower()
            if low in {"on", "true", "1", "yes"}:
                kwargs["humanizer_enabled"] = True
            elif low in {"off", "false", "0", "no", "instant"}:
                kwargs["humanizer_enabled"] = False
            else:
                await self._reply_html(update, "⚠️ Delay value must be <code>on</code> or <code>off</code>.")
                return
        elif field in {"active", "is_active"}:
            low = value.lower()
            if low in {"on", "true", "1", "yes"}:
                kwargs["is_active"] = True
            elif low in {"off", "false", "0", "no"}:
                kwargs["is_active"] = False
            else:
                await self._reply_html(update, "⚠️ Active value must be <code>on</code> or <code>off</code>.")
                return
        else:
            await self._reply_html(
                update,
                "⚠️ Editable fields: <code>name</code>, <code>host</code>, <code>port</code>, "
                "<code>community</code>, <code>brand</code>, <code>delay</code>, <code>active</code>.",
            )
            return

        async with self._session_factory() as session:
            olt = await update_olt(session, target, **kwargs)

        if olt is None:
            await self._reply_html(update, f"❓ OLT <code>{escape(target)}</code> not found.")
            return

        await self._reply_html(
            update,
            f"✅ <b>OLT Updated:</b> #{olt.id} <b>{escape(olt.name)}</b> "
            f"(<code>{escape(field)}</code> → <code>{escape(value)}</code>)",
        )

    async def handle_edit_group(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/edit_group <chat_id> <title|vlans|delay|active> <value>`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) < 3:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/edit_group &lt;chat_id&gt; &lt;title|vlans|delay|active&gt; &lt;value&gt;</code>",
            )
            return

        try:
            chat_id = int(args[0].strip())
        except ValueError:
            await self._reply_html(update, f"⚠️ Invalid chat_id: <code>{escape(args[0])}</code>")
            return

        field = args[1].strip().lower()
        value = " ".join(args[2:]).strip()
        kwargs: dict[str, Any] = {}

        if field == "title":
            kwargs["title"] = value
        elif field == "vlans":
            try:
                vids = [int(v.strip()) for v in value.split(",") if v.strip()]
                if not vids or any(not (1 <= v <= 4094) for v in vids):
                    raise ValueError
            except ValueError:
                await self._reply_html(update, "⚠️ VLANs must be comma-separated integers 1-4094.")
                return
            kwargs["vlan_ids"] = vids
        elif field in {"delay", "humanizer"}:
            low = value.lower()
            if low in {"off", "0", "false", "no", "instant"}:
                kwargs["humanizer_enabled"] = False
                kwargs["clear_custom_delays"] = True
            elif low in {"on", "true", "yes", "default"}:
                kwargs["humanizer_enabled"] = True
                kwargs["clear_custom_delays"] = True
            else:
                try:
                    sec = int(low)
                    if not (1 <= sec <= 1800):
                        raise ValueError
                except ValueError:
                    await self._reply_html(
                        update,
                        "⚠️ Delay must be <code>on</code>, <code>off</code>, <code>0</code>, or seconds (1-1800).",
                    )
                    return
                kwargs["humanizer_enabled"] = True
                kwargs["delay_base_seconds"] = sec
        elif field in {"active", "is_active"}:
            low = value.lower()
            if low in {"on", "true", "1", "yes"}:
                kwargs["is_active"] = True
            elif low in {"off", "false", "0", "no"}:
                kwargs["is_active"] = False
            else:
                await self._reply_html(update, "⚠️ Active must be <code>on</code> or <code>off</code>.")
                return
        else:
            await self._reply_html(
                update,
                "⚠️ Editable fields: <code>title</code>, <code>vlans</code>, <code>delay</code>, <code>active</code>.",
            )
            return

        async with self._session_factory() as session:
            group = await update_telegram_group(session, chat_id, **kwargs)

        if group is None:
            await self._reply_html(update, f"❓ Group <code>{chat_id}</code> not found.")
            return

        await self._reply_html(
            update,
            f"✅ <b>Group Updated:</b> <b>{escape(group.title or str(chat_id))}</b> "
            f"(<code>{escape(field)}</code> → <code>{escape(value)}</code>)",
        )

    async def handle_edit_mikrotik(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/edit_mikrotik <name_or_id> <name|host|port|username|password|ssl|active> <value>`."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) < 3:
            await self._reply_html(
                update,
                "⚠️ Usage: <code>/edit_mikrotik &lt;name_or_id&gt; &lt;name|host|port|username|password|ssl|active&gt; &lt;value&gt;</code>",
            )
            return

        target = args[0].strip()
        field = args[1].strip().lower()
        value = " ".join(args[2:]).strip()
        kwargs: dict[str, Any] = {}
        display_val = value

        if field == "name":
            kwargs["name"] = value
        elif field == "host":
            kwargs["host"] = value
        elif field == "port":
            try:
                port = int(value)
                if not (1 <= port <= 65535):
                    raise ValueError
            except ValueError:
                await self._reply_html(update, "⚠️ Port must be 1-65535.")
                return
            kwargs["port"] = port
        elif field == "username":
            kwargs["username"] = value
        elif field == "password":
            kwargs["password"] = value
            display_val = "********"
        elif field == "ssl":
            low = value.lower()
            if low in {"on", "true", "1", "yes", "ssl"}:
                kwargs["use_ssl"] = True
            elif low in {"off", "false", "0", "no"}:
                kwargs["use_ssl"] = False
            else:
                await self._reply_html(update, "⚠️ SSL must be <code>on</code> or <code>off</code>.")
                return
        elif field in {"active", "is_active"}:
            low = value.lower()
            if low in {"on", "true", "1", "yes"}:
                kwargs["is_active"] = True
            elif low in {"off", "false", "0", "no"}:
                kwargs["is_active"] = False
            else:
                await self._reply_html(update, "⚠️ Active must be <code>on</code> or <code>off</code>.")
                return
        else:
            await self._reply_html(
                update,
                "⚠️ Editable fields: <code>name</code>, <code>host</code>, <code>port</code>, "
                "<code>username</code>, <code>password</code>, <code>ssl</code>, <code>active</code>.",
            )
            return

        async with self._session_factory() as session:
            router = await update_mikrotik_router(session, target, **kwargs)

        if router is None:
            await self._reply_html(update, f"❓ MikroTik router <code>{escape(target)}</code> not found.")
            return

        await self._reply_html(
            update,
            f"✅ <b>MikroTik Updated:</b> #{router.id} <b>{escape(router.name)}</b> "
            f"(<code>{escape(field)}</code> → <code>{escape(display_val)}</code>)",
        )

    async def _send_olt_pon_pdf(
        self,
        update: Update,
        olt_name_or_id: str | int,
        *,
        pon_index: int | None = None,
    ) -> None:
        """Build an OLT/PON PDF from local DB and send it to the Admin chat."""
        async with self._session_factory() as session:
            report = await get_olt_pon_report_data(
                session,
                olt_name_or_id,
                pon_index=pon_index,
            )

        if report is None:
            await self._reply_html(
                update,
                f"❓ OLT <code>{escape(str(olt_name_or_id))}</code> not found.",
            )
            return

        if pon_index is not None and pon_index not in report.rows_by_pon:
            pons_str = ", ".join(str(p) for p in report.available_pons) or "none"
            await self._reply_html(
                update,
                f"❓ No ONUs found on <b>{escape(report.olt_name)}</b> PON <code>{pon_index}</code>.\n"
                f"Available PONs: <code>{escape(pons_str)}</code>",
            )
            return

        pdf_bytes = await asyncio.to_thread(build_olt_pon_pdf, report)
        safe_olt = re.sub(r"[^A-Za-z0-9_-]+", "_", report.olt_name).strip("_") or "OLT"
        scope_slug = f"PON{pon_index}" if pon_index is not None else "ALL_PONS"
        date_slug = datetime.now(UTC).strftime("%Y%m%d")
        filename = f"{safe_olt}_{scope_slug}_{date_slug}.pdf"

        all_rows = [r for rows in report.rows_by_pon.values() for r in rows]
        online_cnt = sum(1 for r in all_rows if r.oper_status.lower() == "up")
        matched_cnt = sum(1 for r in all_rows if r.pppoe_username)
        scope_label = f"PON {pon_index}" if pon_index is not None else "Full OLT (All PONs)"
        caption = (
            f"📄 <b>{escape(report.olt_name)} — {scope_label}</b>\n"
            f"• ONUs: <code>{len(all_rows)}</code> (<code>{online_cnt}</code> online, "
            f"<code>{len(all_rows) - online_cnt}</code> offline)\n"
            f"• Matched PPPoE Users: <code>{matched_cnt}</code>"
        )

        message = update.effective_message
        if message is not None:
            await message.reply_document(
                document=InputFile(io.BytesIO(pdf_bytes), filename=filename),
                caption=caption,
                parse_mode=ParseMode.HTML,
            )

    async def handle_report(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/report [olt_name_or_id] [pon_number]` for PDF OLT/PON exports."""
        if not await self._require_admin(update):
            return

        args = context.args or []
        if len(args) >= 1:
            target_olt = args[0].strip()
            pon_num: int | None = None
            if len(args) >= 2:
                raw_pon = args[1].strip().lower().removeprefix("pon")
                if raw_pon != "all":
                    try:
                        pon_num = int(raw_pon)
                    except ValueError:
                        await self._reply_html(
                            update,
                            "⚠️ Usage: <code>/report [olt_name_or_id] [pon_number|all]</code>",
                        )
                        return
            await self._send_olt_pon_pdf(update, target_olt, pon_index=pon_num)
            return

        # No arguments -> interactive OLT selector keyboard
        async with self._session_factory() as session:
            olts = await list_olts(session)

        if not olts:
            await self._reply_html(update, "📄 No OLTs configured yet. Add an OLT first.")
            return

        rows: list[list[InlineKeyboardButton]] = []
        for olt in olts:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📡 {olt.name} ({olt.brand})",
                        callback_data=f"report:olt:{olt.id}",
                    )
                ]
            )
        await self._reply_html(
            update,
            "📄 <b>OLT / PON PDF Report</b>\nSelect an OLT below (or run <code>/report &lt;olt&gt; [pon]</code>):",
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def handle_report_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only callback handler for `report:olt:<id>` and `report:pdf:<id>:<all|pon>`."""
        del context
        query = update.callback_query
        if query is None or not query.data:
            return

        if not self._is_admin_chat(update):
            await query.answer("Unauthorized. Admin access required.", show_alert=True)
            return

        await query.answer()
        parts = query.data.split(":")
        if len(parts) < 3:
            return

        action = parts[1]
        if action == "olt":
            try:
                olt_id = int(parts[2])
            except ValueError:
                return
            async with self._session_factory() as session:
                report = await get_olt_pon_report_data(session, olt_id)
            if report is None:
                await self._reply_html(update, "❓ OLT not found.")
                return

            kb_rows: list[list[InlineKeyboardButton]] = [
                [
                    InlineKeyboardButton(
                        f"📄 Full OLT — All PONs ({sum(len(v) for v in report.rows_by_pon.values())} ONUs)",
                        callback_data=f"report:pdf:{olt_id}:all",
                    )
                ]
            ]
            pon_buttons: list[InlineKeyboardButton] = []
            for p in report.available_pons:
                cnt = len(report.rows_by_pon.get(p, []))
                pon_buttons.append(
                    InlineKeyboardButton(
                        f"PON {p} ({cnt})",
                        callback_data=f"report:pdf:{olt_id}:{p}",
                    )
                )
            for idx in range(0, len(pon_buttons), 2):
                kb_rows.append(pon_buttons[idx : idx + 2])

            await self._reply_html(
                update,
                f"📡 <b>{escape(report.olt_name)}</b> — Choose <b>Full OLT</b> or a specific <b>PON Port</b>:",
                reply_markup=InlineKeyboardMarkup(kb_rows),
            )
            return

        if action == "pdf" and len(parts) >= 4:
            try:
                olt_id = int(parts[2])
            except ValueError:
                return
            pon_arg = parts[3]
            pon_num = None if pon_arg == "all" else int(pon_arg)
            await self._send_olt_pon_pdf(update, olt_id, pon_index=pon_num)

    async def handle_menu(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only: `/menu` displays quick-action inline buttons."""
        del context
        if not await self._require_admin(update):
            return

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Sync Now", callback_data="menu:sync"),
                    InlineKeyboardButton("📊 Status", callback_data="menu:status"),
                ],
                [
                    InlineKeyboardButton("📡 OLTs", callback_data="menu:olts"),
                    InlineKeyboardButton("🌐 MikroTiks", callback_data="menu:mikrotiks"),
                ],
                [
                    InlineKeyboardButton("👥 Groups", callback_data="menu:groups"),
                    InlineKeyboardButton("⚙️ Latency Settings", callback_data="menu:delays"),
                ],
                [
                    InlineKeyboardButton("📄 PDF Reports", callback_data="menu:report"),
                    InlineKeyboardButton("❓ Admin Help", callback_data="menu:help"),
                ],
            ]
        )
        await self._reply_html(
            update,
            "🎛️ <b>OLT Auto Admin Quick Panel</b>\nChoose an action below:",
            reply_markup=keyboard,
        )

    async def handle_menu_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Admin-only callback dispatcher for `menu:<action>` quick buttons."""
        query = update.callback_query
        if query is None or not query.data:
            return

        if not self._is_admin_chat(update):
            await query.answer("Unauthorized. Admin access required.", show_alert=True)
            return

        await query.answer()
        if ":" not in query.data:
            return
        action = query.data.split(":", 1)[1]

        dispatch = {
            "sync": self.handle_sync,
            "olts": self.handle_olts,
            "mikrotiks": self.handle_mikrotiks,
            "groups": self.handle_groups,
            "delays": self.handle_delays,
            "report": self.handle_report,
            "status": self.handle_status,
            "help": self.handle_start_or_help,
        }
        handler = dispatch.get(action)
        if handler is not None:
            await handler(update, context)

    async def _resolve_chat_access(
        self, update: Update
    ) -> tuple[bool, set[int] | None, bool, TelegramGroup | None]:
        """Return `(is_authorized, allowed_vlans, is_admin, group)` for the incoming chat."""
        chat = update.effective_chat
        if chat is None:
            return (False, None, False, None)

        if self._is_admin_chat(update):
            return (True, None, True, None)

        async with self._session_factory() as session:
            group = await get_telegram_group(session, chat.id)

        if group is None or not group.is_active:
            return (False, None, False, None)
        allowed_vlans = {entry.vlan_id for entry in group.allowed_vlans}
        return (True, allowed_vlans, False, group)

    @staticmethod
    def _results_belong_to_instant_olt(results: list[DbUserLookupResult]) -> bool:
        """Return True if any matched result belongs to a zero-latency OLT (e.g. ANT Bogura / Office)."""
        for item in results:
            if item.data is None or item.data.olt is None:
                continue
            olt = item.data.olt
            if not getattr(olt, "humanizer_enabled", True):
                return True
            if is_zero_latency_label(getattr(olt, "name", None)):
                return True
        return False

    async def _execute_lookup(
        self,
        update: Update,
        usernames: list[str],
        *,
        allowed_vlans: set[int] | None,
        is_admin: bool,
        truncated: bool,
        total_requested: int,
        max_users: int,
        group: TelegramGroup | None = None,
    ) -> None:
        """Run live active check, auto-sync once if any online user misses cache, and reply."""
        global_delay_enabled = (
            self._group_delay_enabled
            if self._group_delay_enabled is not None
            else settings.group_response_delay_enabled
        )
        group_instant = (
            group is not None
            and (
                not getattr(group, "humanizer_enabled", True)
                or is_zero_latency_label(getattr(group, "title", None))
            )
        )
        started = time.monotonic()

        results = await self._lookup_service.lookup_bulk_with_active_check(
            usernames,
            allowed_vlans=allowed_vlans,
            is_admin=is_admin,
        )

        olt_instant = self._results_belong_to_instant_olt(results)
        apply_delay = (not is_admin) and global_delay_enabled and (not group_instant) and (not olt_instant)
        target_delay = 0.0

        if apply_delay:
            custom_base = getattr(group, "delay_base_seconds", None) if group is not None else None
            custom_max = getattr(group, "delay_max_seconds", None) if group is not None else None
            target_delay, eta = compute_group_delay_seconds(
                len(usernames),
                base_seconds=custom_base,
                max_seconds=custom_max,
            )
            ack_text = random.choice(_GROUP_ACK_TEMPLATES).format(eta=eta)
            try:
                await self._reply_html(update, ack_text)
            except (TelegramError, OSError) as exc:
                logger.warning("Failed to send group lookup acknowledgment: %s", exc)

        if any(item.status == "needs_sync" for item in results):
            if not apply_delay:
                try:
                    await self._reply_html(
                        update,
                        "⏳ Syncing fresh OLT data for online user(s)... It may take a moment.",
                    )
                except (TelegramError, OSError) as exc:
                    logger.warning("Failed to send auto-sync interim notice: %s", exc)

            if self._sync_lock.locked():
                async with self._sync_lock:
                    pass
            else:
                async with self._sync_lock:
                    try:
                        await self._sync_service.sync_all_full(trigger_source="auto_miss")
                    except Exception:
                        logger.exception("Auto-sync on cache miss failed")

            results = await self._lookup_service.lookup_bulk_with_active_check(
                usernames,
                allowed_vlans=allowed_vlans,
                is_admin=is_admin,
            )
            results = [
                DbUserLookupResult(username=item.username, status="not_found")
                if item.status == "needs_sync"
                else item
                for item in results
            ]
            if apply_delay and self._results_belong_to_instant_olt(results):
                apply_delay = False

        if apply_delay:
            elapsed = time.monotonic() - started
            remaining = max(0.0, target_delay - elapsed)
            if remaining > 0.0:
                await self._sleep(remaining)

        reply = format_lookup_results(
            results,
            truncated=truncated,
            total_requested=total_requested,
            max_users=max_users,
        )
        await self._reply_html(update, reply)

    async def handle_lookup_command(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle `/power`, `/laser`, and `/onu` commands with single or bulk usernames."""
        del context
        message = update.effective_message
        if message is None or not message.text:
            return

        is_authorized, allowed_vlans, is_admin, group = await self._resolve_chat_access(update)
        if not is_authorized:
            await self._reply_html(
                update,
                "⛔ This chat is not authorized. Ask the administrator to authorize this group.",
            )
            return

        max_users = self.effective_bulk_max_users
        parsed = parse_command_query(message.text, max_users=max_users)
        if not parsed.usernames:
            await self._reply_html(
                update,
                "ℹ️ Usage: <code>/power &lt;username1&gt; [username2, ...]</code>\n"
                "You can also use <code>/laser</code> or <code>/onu</code>.",
            )
            return

        await self._execute_lookup(
            update,
            parsed.usernames,
            allowed_vlans=allowed_vlans,
            is_admin=is_admin,
            truncated=parsed.truncated,
            total_requested=parsed.total_requested,
            max_users=max_users,
            group=group,
        )

    async def handle_natural_text(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle natural-text optical queries in authorized groups or Admin DM."""
        del context
        message = update.effective_message
        if message is None or not message.text:
            return

        max_users = self.effective_bulk_max_users
        parsed = parse_natural_query(message.text, max_users=max_users)
        if not parsed.is_query or not parsed.usernames:
            return

        is_authorized, allowed_vlans, is_admin, group = await self._resolve_chat_access(update)
        if not is_authorized:
            # Silently ignore natural chat messages in unauthorized groups
            return

        await self._execute_lookup(
            update,
            parsed.usernames,
            allowed_vlans=allowed_vlans,
            is_admin=is_admin,
            truncated=parsed.truncated,
            total_requested=parsed.total_requested,
            max_users=max_users,
            group=group,
        )
