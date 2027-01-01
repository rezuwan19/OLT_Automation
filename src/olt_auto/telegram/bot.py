"""Telegram Application builder and scheduled sync notification helper."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from telegram import Bot, BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeChat
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from olt_auto.db.session import async_session_scope
from olt_auto.services.lookup_service import LookupService
from olt_auto.services.sync_service import FullSyncReport, SyncService
from olt_auto.telegram.formatter import format_sync_report, split_telegram_message
from olt_auto.telegram.handlers import TelegramBotHandlers
from olt_auto.telegram.probe import probe_olt_snmp

logger = logging.getLogger(__name__)

GROUP_BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("power", "Check ONU optical power (single or bulk)"),
    BotCommand("laser", "Check ONU laser/optical power"),
    BotCommand("onu", "Check ONU signal status"),
    BotCommand("help", "Show usage instructions"),
)

ADMIN_BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("menu", "Open Admin quick-action panel"),
    BotCommand("report", "Export OLT or PON user list as PDF"),
    BotCommand("power", "Check ONU optical power (all VLANs)"),
    BotCommand("laser", "Check ONU laser/optical power"),
    BotCommand("sync", "Run full A-to-Z MikroTik + OLT sync"),
    BotCommand("delays", "View OLT & Group latency settings"),
    BotCommand("set_olt_delay", "Toggle humanizer on/off for an OLT"),
    BotCommand("set_group_delay", "Set group delay on/off/seconds"),
    BotCommand("add_olt", "Verify & add an OLT device"),
    BotCommand("set_olt_web", "Set HSGQ OLT Web API login for MAC table"),
    BotCommand("sync_onu_names", "Write PPPoE usernames to HSGQ Office OLT"),
    BotCommand("edit_olt", "Edit an existing OLT"),
    BotCommand("olts", "List configured OLTs"),
    BotCommand("remove_olt", "Remove an OLT device"),
    BotCommand("add_mikrotik", "Add a MikroTik router"),
    BotCommand("edit_mikrotik", "Edit an existing MikroTik router"),
    BotCommand("mikrotiks", "List registered MikroTik routers"),
    BotCommand("remove_mikrotik", "Remove a MikroTik router"),
    BotCommand("allow_group", "Authorize a group for VLAN(s)"),
    BotCommand("edit_group", "Edit group title, VLANs, or delay"),
    BotCommand("groups", "List authorized groups & VLANs"),
    BotCommand("remove_group", "Remove a group authorization"),
    BotCommand("status", "Show system & DB status"),
    BotCommand("help", "Show Admin help"),
)


async def _handle_telegram_error(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Global PTB error handler to log unhandled exceptions without crashing polling."""
    logger.exception(
        "Unhandled Telegram bot error (update=%s)",
        update,
        exc_info=context.error,
    )


async def send_sync_report_to_admin(
    bot: Bot,
    admin_chat_id: int,
    report: FullSyncReport,
) -> None:
    """Send a formatted HTML FullSyncReport notification to the Admin Chat ID."""
    text = format_sync_report(report)
    for chunk in split_telegram_message(text):
        await bot.send_message(
            chat_id=admin_chat_id,
            text=chunk,
            parse_mode=ParseMode.HTML,
        )


def build_telegram_app(
    *,
    token: str,
    admin_chat_id: int | None = None,
    sync_service: SyncService | None = None,
    lookup_service: LookupService | None = None,
    session_factory: Callable[[], Any] = async_session_scope,
    bulk_max_users: int | None = None,
) -> Application:
    """Build and configure the `python-telegram-bot` v22.5 Application."""
    if not token:
        raise ValueError("Telegram bot token must not be empty.")

    resolved_sync = sync_service or SyncService(session_factory=session_factory)
    resolved_lookup = lookup_service or LookupService(session_factory=session_factory)

    handlers = TelegramBotHandlers(
        admin_chat_id=admin_chat_id,
        sync_service=resolved_sync,
        lookup_service=resolved_lookup,
        session_factory=session_factory,
        bulk_max_users=bulk_max_users,
    )

    async def _post_init(application: Application) -> None:
        try:
            await application.bot.set_my_commands(
                list(GROUP_BOT_COMMANDS),
                scope=BotCommandScopeAllGroupChats(),
            )
        except TelegramError as exc:
            logger.warning("Failed to set group BotCommand menu: %s", exc)

        if admin_chat_id is not None:
            try:
                await application.bot.set_my_commands(
                    list(ADMIN_BOT_COMMANDS),
                    scope=BotCommandScopeChat(chat_id=admin_chat_id),
                )
            except TelegramError as exc:
                logger.warning("Failed to set admin BotCommand menu: %s", exc)

    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .connect_timeout(15.0)
        .read_timeout(20.0)
        .write_timeout(20.0)
        .pool_timeout(10.0)
        .post_init(_post_init)
        .build()
    )
    app.bot_data["handlers"] = handlers
    app.bot_data["olt_probe_fn"] = probe_olt_snmp
    app.add_error_handler(_handle_telegram_error)

    # Help / Start
    app.add_handler(CommandHandler(["start", "help"], handlers.handle_start_or_help))

    # Admin-only control commands
    app.add_handler(CommandHandler("menu", handlers.handle_menu))
    app.add_handler(CommandHandler(["report", "pdf"], handlers.handle_report))
    app.add_handler(CommandHandler("delays", handlers.handle_delays))
    app.add_handler(CommandHandler("set_olt_delay", handlers.handle_set_olt_delay))
    app.add_handler(CommandHandler("set_group_delay", handlers.handle_set_group_delay))
    app.add_handler(CommandHandler("allow_group", handlers.handle_allow_group))
    app.add_handler(CommandHandler("edit_group", handlers.handle_edit_group))
    app.add_handler(CommandHandler("remove_group", handlers.handle_remove_group))
    app.add_handler(CommandHandler("groups", handlers.handle_groups))
    app.add_handler(CommandHandler("sync", handlers.handle_sync))
    app.add_handler(CommandHandler("status", handlers.handle_status))
    app.add_handler(CommandHandler("olts", handlers.handle_olts))
    app.add_handler(CommandHandler("add_olt", handlers.handle_add_olt))
    app.add_handler(CommandHandler("set_olt_web", handlers.handle_set_olt_web))
    app.add_handler(CommandHandler("sync_onu_names", handlers.handle_sync_onu_names))
    app.add_handler(CommandHandler("edit_olt", handlers.handle_edit_olt))
    app.add_handler(CommandHandler("remove_olt", handlers.handle_remove_olt))
    app.add_handler(CommandHandler("add_mikrotik", handlers.handle_add_mikrotik))
    app.add_handler(CommandHandler("edit_mikrotik", handlers.handle_edit_mikrotik))
    app.add_handler(CommandHandler("remove_mikrotik", handlers.handle_remove_mikrotik))
    app.add_handler(CommandHandler("mikrotiks", handlers.handle_mikrotiks))
    app.add_handler(
        CallbackQueryHandler(
            handlers.handle_olt_confirm_callback,
            pattern=r"^olt_(confirm|cancel):",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            handlers.handle_menu_callback,
            pattern=r"^menu:",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            handlers.handle_report_callback,
            pattern=r"^report:",
        )
    )

    # Optical power lookup commands (Admin or authorized groups)
    app.add_handler(CommandHandler(["power", "laser", "onu"], handlers.handle_lookup_command))

    # Natural-text optical power queries in authorized groups or Admin DM
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.handle_natural_text)
    )

    return app
