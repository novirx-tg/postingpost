"""Shared helpers for handlers: HTML escaping, preview cleanup and limits."""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Iterable

from aiogram.fsm.context import FSMContext

logger = logging.getLogger(__name__)

PREVIEW_MESSAGE_KEY = "preview_message_id"
PREVIEW_EXTRA_KEY = "preview_extra_message_id"
PREVIEW_ALBUM_KEY = "preview_album_message_ids"

MAX_MESSAGE_TEXT = 4096
MAX_CAPTION_TEXT = 1024
MAX_ALBUM_ITEMS = 10


def escape_html(value: Any) -> str:
    """Escape user-controlled text before inserting it into an HTML message."""
    if value is None:
        return ""
    return html.escape(str(value), quote=False)


def plain_preview(value: Any, limit: int = 300) -> str:
    """Convert stored HTML/Markdown-ish text into a safe plain-text preview."""
    if value is None:
        return ""
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(value)))
    plain = " ".join(plain.split())
    if len(plain) > limit:
        plain = plain[:limit].rstrip() + "..."
    return escape_html(plain)


def collect_preview_message_ids(data: dict) -> list[int]:
    """Return all message ids that belong to the current preview."""
    ids: list[int] = []
    for key in (PREVIEW_MESSAGE_KEY, PREVIEW_EXTRA_KEY):
        value = data.get(key)
        if value:
            ids.append(int(value))
    for value in data.get(PREVIEW_ALBUM_KEY) or []:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return list(dict.fromkeys(ids))


async def delete_messages(bot, chat_id: int, message_ids: Iterable[int]) -> None:
    """Best-effort deletion of messages; missing/old messages are ignored."""
    for message_id in dict.fromkeys(message_ids):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as exc:  # noqa: BLE001 - deletion is best effort
            logger.debug("Could not delete message %s in chat %s: %s", message_id, chat_id, exc)


async def delete_preview_messages(bot, chat_id: int, data: dict) -> None:
    await delete_messages(bot, chat_id, collect_preview_message_ids(data))


async def reset_creation_state(bot, chat_id: int, state: FSMContext, db=None) -> None:
    """Delete the current preview, clean an abandoned draft and reset FSM state."""
    data = await state.get_data()
    await delete_preview_messages(bot, chat_id, data)

    # A failed publish creates a draft row. Remove it when the user abandons
    # the creation flow instead of leaving orphaned rows in the database.
    created_draft_id = data.get('created_draft_id')
    if db is not None and created_draft_id and not data.get('edit_post_id'):
        try:
            post = await db.get_post(created_draft_id)
            if post and post.get('status') != 'posted':
                await db.delete_post(created_draft_id)
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            logger.warning("Could not delete abandoned draft %s: %s", created_draft_id, exc)

    await state.clear()


def text_limit_for_content(content_type: str | None, has_media: bool) -> int:
    """Telegram limits: 4096 chars for text messages, 1024 for captions."""
    if content_type == "text" or not has_media:
        return MAX_MESSAGE_TEXT
    return MAX_CAPTION_TEXT


def truncate_plain(text: str, limit: int, suffix: str = "…") -> str:
    if len(text) <= limit:
        return text
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)].rstrip() + suffix


def telegram_text_length(value: str | None) -> int:
    """Telegram counts message length in UTF-16 code units (emoji count as 2)."""
    if not value:
        return 0
    return len(str(value).encode("utf-16-le")) // 2
