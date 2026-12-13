from __future__ import annotations

import logging

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery

from database import Database
from handlers.common import escape_html, plain_preview, reset_creation_state
from services.scheduler_service import SchedulerService, parse_scheduled_at

logger = logging.getLogger(__name__)
router = Router(name="scheduler")


def _format_scheduled_at(value: str | None) -> str:
    if not value:
        return "не указано"
    try:
        return parse_scheduled_at(value).strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError):
        return str(value)


def _scheduled_list_text() -> str:
    return "📅 <b>Список ваших запланированных постов:</b>\n\nВыберите пост для просмотра или удаления:"


def _scheduled_list_markup(posts: list) -> InlineKeyboardMarkup:
    keyboard_rows = []
    for post in posts:
        display_name = f"📢 {post['channel_title'] or 'Канал'} ({_format_scheduled_at(post['scheduled_at'])})"
        keyboard_rows.append([
            InlineKeyboardButton(
                text=display_name[:64],
                callback_data=f"sched_view:{post['post_id']}"
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


async def _safe_edit(message: Message, text: str, **kwargs) -> None:
    try:
        await message.edit_text(text, **kwargs)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.message(F.text == "📅 Отложенные посты")
async def list_scheduled_posts(message: Message, state: FSMContext, db: Database):
    await reset_creation_state(message.bot, message.chat.id, state, db)
    user_id = message.from_user.id
    posts = await db.get_scheduled_posts_by_user(user_id)

    if not posts:
        await message.answer("📅 <b>У вас нет запланированных постов.</b>")
        return

    await message.answer(_scheduled_list_text(), reply_markup=_scheduled_list_markup(posts))


@router.callback_query(F.data.startswith("sched_view:"))
async def view_scheduled_post(callback: CallbackQuery, db: Database):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id
    post = await db.get_post(post_id)
    if not post or post['user_id'] != user_id or post['status'] != 'scheduled':
        await callback.answer("Пост не найден или уже опубликован.", show_alert=True)
        return

    channels = await db.get_channels_by_user(user_id)
    channel = next((c for c in channels if c['channel_id'] == post['channel_id']), None)
    chan_title = (channel['title'] if channel else None) or f"ID: {post['channel_id']}"

    text = (
        f"📅 <b>Запланированный пост #{post_id}</b>\n\n"
        f"<b>Канал:</b> {escape_html(chan_title)}\n"
        f"<b>Время отправки:</b> <code>{_format_scheduled_at(post['scheduled_at'])}</code> (МСК)\n"
        f"<b>Тип контента:</b> <code>{escape_html(post['content_type'])}</code>\n"
    )
    if post.get('text'):
        text += f"\n<b>Текст/Подпись:</b>\n{plain_preview(post['text'])}\n"

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Редактировать пост", callback_data=f"sched_edit:{post_id}")],
        [InlineKeyboardButton(text="🗑️ Отменить публикацию", callback_data=f"sched_del:{post_id}")],
        [InlineKeyboardButton(text="🔙 Назад к списку", callback_data="sched_list")]
    ])

    await _safe_edit(callback.message, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data == "sched_list")
async def back_to_scheduled_list(callback: CallbackQuery, db: Database):
    user_id = callback.from_user.id
    posts = await db.get_scheduled_posts_by_user(user_id)

    if not posts:
        await _safe_edit(callback.message, "📅 <b>У вас нет запланированных постов.</b>")
        await callback.answer()
        return

    await _safe_edit(callback.message, _scheduled_list_text(), reply_markup=_scheduled_list_markup(posts))
    await callback.answer()


@router.callback_query(F.data.startswith("sched_del:"))
async def delete_scheduled_post(callback: CallbackQuery, db: Database, scheduler_service: SchedulerService):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id
    post = await db.get_post(post_id)
    if not post or post['user_id'] != user_id or post['status'] != 'scheduled':
        await callback.answer("Пост не найден или уже опубликован.", show_alert=True)
        return

    # Remove from APScheduler and from DB (cascades media/votes)
    try:
        scheduler_service.remove_job(post_id)
    except Exception as exc:  # noqa: BLE001 - DB deletion is the source of truth
        logger.warning("Could not remove scheduler job for post %s: %s", post_id, exc)
    await db.delete_post(post_id)

    await callback.answer("Публикация отменена, пост удален.", show_alert=True)

    # Refresh list
    posts = await db.get_scheduled_posts_by_user(user_id)
    if not posts:
        await _safe_edit(callback.message, "📅 <b>У вас нет запланированных постов.</b>")
    else:
        await _safe_edit(callback.message, _scheduled_list_text(), reply_markup=_scheduled_list_markup(posts))
