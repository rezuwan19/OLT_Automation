"""Telegram command and natural-text handlers with Admin & Group VLAN RBAC."""

from __future__ import annotations

import asyncio
import logging
import random
import secrets
import time
from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

from sqlalchemy import func, select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import ContextTypes

from olt_auto.config import settings
from olt_auto.db.models import OLT, Onu, PppUser, TelegramGroup
from olt_auto.db.repository import (
    get_group_allowed_vlans,
    list_mikrotik_routers,
    list_olts,
    list_telegram_groups,
    remove_mikrotik_router,
    remove_olt,
    remove_telegram_group,
    upsert_mikrotik_router,
    upsert_olt,
    upsert_telegram_group_vlans,
)
from olt_auto.db.session import async_session_scope
from olt_auto.services.lookup_service import DbUserLookupResult, LookupService
from olt_auto.services.sync_service import SyncService
from olt_auto.telegram.formatter import (
    format_groups_list,
    format_lookup_results,
    format_mikrotiks_list,
    format_olt_probe_preview,
    format_olts_list,
    format_status_report,
    format_sync_report,
    split_telegram_message,
)
from olt_auto.telegram.parser import (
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
                "• <code>/remove_group &lt;chat_id&gt;</code>\n"
                "• <code>/groups</code> — List authorized groups &amp; VLANs\n\n"
                "<b>OLT &amp; MikroTik Management:</b>\n"
                "• <code>/add_olt &lt;name&gt; &lt;brand&gt; &lt;host&gt; [snmp_port] [community]</code>\n"
                "• <code>/remove_olt &lt;name_or_id&gt;</code>\n"
                "• <code>/olts</code> — List configured OLTs\n"
                "• <code>/add_mikrotik &lt;name&gt; &lt;host&gt; &lt;port&gt; &lt;user&gt; &lt;pass&gt; [ssl]</code>\n"
                "• <code>/remove_mikrotik &lt;name_or_id&gt;</code>\n"
                "• <code>/mikrotiks</code> — List registered MikroTik routers\n\n"
                "<b>Sync &amp; System:</b>\n"
                "• <code>/menu</code> — Admin quick-action buttons\n"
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
            "status": self.handle_status,
        }
        handler = dispatch.get(action)
        if handler is not None:
            await handler(update, context)

    async def _resolve_chat_access(self, update: Update) -> tuple[bool, set[int] | None, bool]:
        """Return `(is_authorized, allowed_vlans, is_admin)` for the incoming chat."""
        chat = update.effective_chat
        if chat is None:
            return (False, None, False)

        if self._is_admin_chat(update):
            return (True, None, True)

        async with self._session_factory() as session:
            allowed_vlans = await get_group_allowed_vlans(session, chat.id)

        if allowed_vlans is None:
            return (False, None, False)
        return (True, allowed_vlans, False)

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
    ) -> None:
        """Run live active check, auto-sync once if any online user misses cache, and reply."""
        delay_enabled = (
            self._group_delay_enabled
            if self._group_delay_enabled is not None
            else settings.group_response_delay_enabled
        )
        apply_delay = (not is_admin) and delay_enabled
        started = time.monotonic()
        target_delay = 0.0

        if apply_delay:
            target_delay, eta = compute_group_delay_seconds(len(usernames))
            ack_text = random.choice(_GROUP_ACK_TEMPLATES).format(eta=eta)
            try:
                await self._reply_html(update, ack_text)
            except (TelegramError, OSError) as exc:
                logger.warning("Failed to send group lookup acknowledgment: %s", exc)

        results = await self._lookup_service.lookup_bulk_with_active_check(
            usernames,
            allowed_vlans=allowed_vlans,
            is_admin=is_admin,
        )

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

        is_authorized, allowed_vlans, is_admin = await self._resolve_chat_access(update)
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

        is_authorized, allowed_vlans, is_admin = await self._resolve_chat_access(update)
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
        )
