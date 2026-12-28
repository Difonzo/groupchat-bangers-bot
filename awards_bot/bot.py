"""Avvio del bot con python-telegram-bot: long polling e handler degli update.

L'adattatore traduce gli oggetti PTB in eventi minimi; nessun payload
completo viene passato al processore o scritto nei log.
"""

from __future__ import annotations

import logging
from typing import Any

from .app_core import BotRuntime
from .config import Settings
from .db import Database
from .gateway import TelegramBotGateway
from .models import (
    MessageEvent,
    PollEvent,
    ReactionCountEvent,
    ReactionEvent,
)
from .timeutil import ensure_utc, now_utc

logger = logging.getLogger(__name__)

ALLOWED_UPDATES = [
    "message",
    "message_reaction",
    "message_reaction_count",
    "poll",
]

# Menu comandi: solo 2 comandi pubblici in inglese; gli altri solo agli admin.
PUBLIC_BOT_COMMANDS = (
    ("nomina", "Archive the message you reply to"),
    ("help", "Show available commands"),
)
ADMIN_BOT_COMMANDS = PUBLIC_BOT_COMMANDS + (
    ("stato", "Bot status (admin)"),
    ("votazioni", "Open and recent polls (admin)"),
    ("risolvi", "Resolve pending ties (admin)"),
    ("sondaggio", "Start a manual poll: /sondaggio [N] [duration] (admin)"),
)


async def configure_bot_commands(bot: Any, settings: Settings) -> None:
    """Imposta il menu comandi per scope: pubblico di default, admin solo a loro."""
    from telegram import (
        BotCommand,
        BotCommandScopeChat,
        BotCommandScopeChatMember,
        BotCommandScopeDefault,
    )

    public_commands = [BotCommand(cmd, desc) for cmd, desc in PUBLIC_BOT_COMMANDS]
    admin_commands = [BotCommand(cmd, desc) for cmd, desc in ADMIN_BOT_COMMANDS]

    async def _set(commands: list[Any], scope: Any, label: str) -> None:
        try:
            await bot.set_my_commands(commands, scope=scope)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Menu comandi non aggiornato (%s): %s", label, type(exc).__name__
            )

    await _set(public_commands, BotCommandScopeDefault(), "default")
    for admin_id in settings.admin_user_ids:
        await _set(
            admin_commands,
            BotCommandScopeChat(chat_id=int(admin_id)),
            "chat admin",
        )
        await _set(
            admin_commands,
            BotCommandScopeChatMember(
                chat_id=int(settings.source_group_id), user_id=int(admin_id)
            ),
            "gruppo admin",
        )


def _topic_id(message: Any) -> int | None:
    if getattr(message, "is_topic_message", False):
        return getattr(message, "message_thread_id", None)
    return None


def _reaction_key(reaction_type: Any) -> str:
    from telegram import ReactionTypeCustomEmoji, ReactionTypeEmoji, ReactionTypePaid

    if isinstance(reaction_type, ReactionTypeEmoji):
        return f"emoji:{reaction_type.emoji}"
    if isinstance(reaction_type, ReactionTypeCustomEmoji):
        return "custom"
    if isinstance(reaction_type, ReactionTypePaid):
        return "paid"
    return "other"


def build_message_event(update: Any) -> MessageEvent | None:
    msg = getattr(update, "message", None)
    if msg is None:
        return None
    text = getattr(msg, "text", None)
    command_text = text if isinstance(text, str) and text.startswith("/") else None
    from_user = getattr(msg, "from_user", None)
    reply_to = getattr(msg, "reply_to_message", None)
    reply_target_date = None
    reply_target_topic = None
    reply_target_reply_to = None
    if reply_to is not None:
        if getattr(reply_to, "date", None) is not None:
            reply_target_date = ensure_utc(reply_to.date)
        reply_target_topic = _topic_id(reply_to)
        nested = getattr(reply_to, "reply_to_message", None)
        if nested is not None:
            reply_target_reply_to = nested.message_id
    date = getattr(msg, "date", None)
    return MessageEvent(
        update_id=int(update.update_id),
        chat_id=int(msg.chat_id),
        message_id=int(msg.message_id),
        date_utc=ensure_utc(date) if date is not None else None,
        topic_id=_topic_id(msg),
        reply_to_message_id=reply_to.message_id if reply_to is not None else None,
        user_id=int(from_user.id) if from_user is not None else None,
        is_bot=bool(from_user is not None and from_user.is_bot),
        command_text=command_text,
        reply_target_date_utc=reply_target_date,
        reply_target_topic_id=reply_target_topic,
        reply_target_reply_to_id=reply_target_reply_to,
    )


def build_reaction_event(update: Any) -> ReactionEvent | None:
    reaction = getattr(update, "message_reaction", None)
    if reaction is None:
        return None
    old_keys = tuple(_reaction_key(r) for r in (reaction.old_reaction or ()))
    new_keys = tuple(_reaction_key(r) for r in (reaction.new_reaction or ()))
    return ReactionEvent(
        update_id=int(update.update_id),
        chat_id=int(reaction.chat.id),
        message_id=int(reaction.message_id),
        old_keys=old_keys,
        new_keys=new_keys,
    )


def build_reaction_count_event(update: Any) -> ReactionCountEvent | None:
    update_data = getattr(update, "message_reaction_count", None)
    if update_data is None:
        return None
    counts: dict[str, int] = {}
    for item in update_data.reactions or ():
        key = _reaction_key(item.type)
        try:
            total = int(item.total_count)
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            counts[key] = counts.get(key, 0) + total
    return ReactionCountEvent(
        update_id=int(update.update_id),
        chat_id=int(update_data.chat.id),
        message_id=int(update_data.message_id),
        counts=tuple(sorted(counts.items())),
    )


def build_poll_event(update: Any) -> PollEvent | None:
    poll = getattr(update, "poll", None)
    if poll is None:
        return None
    option_counts = tuple(int(opt.voter_count or 0) for opt in (poll.options or ()))
    return PollEvent(
        update_id=int(update.update_id),
        poll_id=str(poll.id),
        option_counts=option_counts,
        total_voters=int(poll.total_voter_count or sum(option_counts)),
        is_closed=bool(poll.is_closed),
    )


def create_application(settings: Settings):
    from telegram.ext import (
        Application,
        MessageHandler,
        MessageReactionHandler,
        PollHandler,
        filters,
    )

    box: dict[str, Any] = {}

    async def post_init(application: Any) -> None:
        runtime: BotRuntime = box["runtime"]
        username = getattr(application.bot, "username", None)
        if not username:
            try:
                username = (await application.bot.get_me()).username
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Username del bot non disponibile: %s", type(exc).__name__
                )
        runtime.processor.set_bot_username(username)
        await configure_bot_commands(application.bot, settings)
        await runtime.recover_startup()
        runtime.start_background()

    async def post_shutdown(application: Any) -> None:
        runtime: BotRuntime = box["runtime"]
        await runtime.shutdown()
        runtime.db.close()

    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(False)
        .connect_timeout(20)
        .read_timeout(20)
        .write_timeout(20)
        .pool_timeout(10)
        .build()
    )
    gateway = TelegramBotGateway(application.bot)
    db = Database(settings.database_path)
    runtime = BotRuntime(settings, db, gateway, now_utc)
    box["runtime"] = runtime

    async def on_message(update: Any, context: Any) -> None:
        try:
            event = build_message_event(update)
            if event is not None:
                await runtime.processor.handle_message(event)
        except Exception as exc:  # noqa: BLE001
            logger.error("Elaborazione messaggio fallita: %s", type(exc).__name__)

    async def on_reaction(update: Any, context: Any) -> None:
        try:
            if getattr(update, "message_reaction", None) is not None:
                event = build_reaction_event(update)
                if event is not None:
                    await runtime.processor.handle_reaction(event)
            else:
                count_event = build_reaction_count_event(update)
                if count_event is not None:
                    await runtime.processor.handle_reaction_count(count_event)
        except Exception as exc:  # noqa: BLE001
            logger.error("Elaborazione reaction fallita: %s", type(exc).__name__)

    async def on_poll(update: Any, context: Any) -> None:
        try:
            event = build_poll_event(update)
            if event is not None:
                await runtime.processor.handle_poll(event)
        except Exception as exc:  # noqa: BLE001
            logger.error("Elaborazione poll fallita: %s", type(exc).__name__)

    group_filter = filters.Chat(chat_id=settings.source_group_id)
    private_command_filter = filters.ChatType.PRIVATE & filters.COMMAND
    application.add_handler(
        MessageHandler(group_filter | private_command_filter, on_message)
    )
    application.add_handler(MessageReactionHandler(on_reaction))
    application.add_handler(PollHandler(on_poll))
    return application


def run_bot(settings: Settings) -> None:
    application = create_application(settings)
    # Long polling: nessuna porta HTTP pubblica; gli update in sospeso non
    # vengono scartati, così eventuali reaction perse durante un riavvio
    # possono essere recuperate.
    application.run_polling(
        allowed_updates=ALLOWED_UPDATES,
        drop_pending_updates=False,
        bootstrap_retries=10,
    )
