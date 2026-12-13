from __future__ import annotations

import html
import json
import logging
import re

from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    MessageOriginChannel
)

from database import Database
from handlers.common import escape_html, plain_preview, reset_creation_state
from handlers.start import get_main_menu_keyboard
from handlers.post_creator import parse_buttons
from services.errors import friendly_telegram_error
from services.post_service import build_inline_keyboard

logger = logging.getLogger(__name__)

router = Router(name="history")


class EditPostedPost(StatesGroup):
    input_text = State()
    input_buttons = State()


def get_friendly_error_message(error_str: str) -> str:
    return friendly_telegram_error(error_str, action="edit")


def _plain_snippet(text: str | None, limit: int = 20) -> str:
    if not text:
        return ""
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(text)))
    plain = " ".join(plain.split())
    return plain[:limit] + "..." if len(plain) > limit else plain


def _history_list_markup(posts: list) -> InlineKeyboardMarkup:
    keyboard_rows = []
    for post in posts:
        post_text = post.get('text') or ""
        snippet = _plain_snippet(post_text) or f"Медиа ({post['content_type']})"
        display_name = f"📢 {post['channel_title'] or 'Канал'}: {snippet}"
        keyboard_rows.append([
            InlineKeyboardButton(
                text=display_name[:64],
                callback_data=f"hist_view:{post['post_id']}"
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


def _history_list_text() -> str:
    return "📜 <b>История ваших опубликованных постов (последние 10):</b>\n\nВыберите пост для редактирования на канале:"


async def _safe_edit(message: Message, text: str, **kwargs) -> None:
    try:
        await message.edit_text(text, **kwargs)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.message(F.text == "📜 История постов")
async def show_posted_history(message: Message, state: FSMContext, db: Database):
    await reset_creation_state(message.bot, message.chat.id, state, db)
    user_id = message.from_user.id
    posts = await db.get_history_posts(user_id, limit=10)

    if not posts:
        await message.answer("📜 <b>У вас пока нет опубликованных постов в истории.</b>")
        return

    await message.answer(_history_list_text(), reply_markup=_history_list_markup(posts))


@router.callback_query(F.data.startswith("hist_view:"))
async def view_history_post(callback: CallbackQuery, db: Database):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id

    post = await db.get_post(post_id)
    if not post or post['user_id'] != user_id:
        await callback.answer("Пост не найден.", show_alert=True)
        return

    channels = await db.get_channels_by_user(user_id)
    channel = next((c for c in channels if c['channel_id'] == post['channel_id']), None)
    chan_title = (channel['title'] if channel else None) or f"ID: {post['channel_id']}"

    text = (
        f"📜 <b>Опубликованный пост #{post_id}</b>\n\n"
        f"<b>Канал:</b> {escape_html(chan_title)}\n"
        f"<b>Тип контента:</b> <code>{escape_html(post['content_type'])}</code>\n"
    )
    if post.get('text'):
        text += f"\n<b>Текст/Подпись:</b>\n{plain_preview(post['text'])}\n"

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📝 Изменить текст на канале", callback_data=f"hist_edit_txt:{post_id}"),
            InlineKeyboardButton(text="🔗 Изменить кнопки на канале", callback_data=f"hist_edit_btn:{post_id}")
        ],
        [
            InlineKeyboardButton(text="🧹 Очистить реакции на канале", callback_data=f"hist_clear_react:{post_id}")
        ],
        [InlineKeyboardButton(text="🔙 Назад к списку", callback_data="hist_list")]
    ])

    await _safe_edit(callback.message, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.startswith("hist_clear_react:"))
async def clear_channel_reactions(callback: CallbackQuery, db: Database, bot: Bot):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id

    post = await db.get_post(post_id)
    if not post or post['user_id'] != user_id:
        await callback.answer("Пост не найден.", show_alert=True)
        return

    sent_posts = await db.get_sent_messages_by_post_id(post_id)
    if not sent_posts:
        await callback.answer("Сообщение поста на канале не найдено.", show_alert=True)
        return

    cleared = 0
    for sp in sent_posts:
        try:
            await bot.delete_all_message_reactions(chat_id=sp['channel_id'], message_id=sp['message_id'])
            cleared += 1
        except Exception as e:  # noqa: BLE001 - some messages may not support reactions
            logger.warning(
                "Failed to clear reactions on msg %s in channel %s: %s",
                sp['message_id'], sp['channel_id'], e
            )

    if cleared > 0:
        await callback.answer("🧹 Реакции на сообщении в канале успешно очищены!", show_alert=True)
    else:
        await callback.answer(
            "Не удалось очистить реакции (убедитесь, что бот является администратором канала).",
            show_alert=True
        )


@router.callback_query(F.data == "hist_list")
async def back_to_history_list(callback: CallbackQuery, db: Database):
    user_id = callback.from_user.id
    posts = await db.get_history_posts(user_id, limit=10)

    if not posts:
        await _safe_edit(callback.message, "📜 <b>У вас пока нет опубликованных постов в истории.</b>")
        await callback.answer()
        return

    await _safe_edit(callback.message, _history_list_text(), reply_markup=_history_list_markup(posts))
    await callback.answer()


async def _get_owned_post(post_id: int, user_id: int, db: Database) -> dict | None:
    post = await db.get_post(post_id)
    if not post or post['user_id'] != user_id:
        return None
    return post


@router.callback_query(F.data.startswith("hist_edit_txt:"))
async def request_new_text(callback: CallbackQuery, state: FSMContext, db: Database):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    if not await _get_owned_post(post_id, callback.from_user.id, db):
        await callback.answer("Пост не найден.", show_alert=True)
        return

    await state.update_data(edit_post_id=post_id)
    await state.set_state(EditPostedPost.input_text)

    await callback.message.answer(
        "📝 <b>Отправьте новый текст/подпись для поста на канале:</b>\n"
        "Бот обновит текст и сохранит исходное форматирование. Для отмены нажмите «❌ Отменить».",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="❌ Отменить")]],
            resize_keyboard=True
        )
    )
    await callback.answer()


@router.callback_query(F.data.startswith("hist_edit_btn:"))
async def request_new_buttons(callback: CallbackQuery, state: FSMContext, db: Database):
    try:
        post_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    if not await _get_owned_post(post_id, callback.from_user.id, db):
        await callback.answer("Пост не найден.", show_alert=True)
        return

    await state.update_data(edit_post_id=post_id)
    await state.set_state(EditPostedPost.input_buttons)

    text = (
        "🔗 <b>Изменение URL-кнопок на канале</b>\n\n"
        "Отправьте новые кнопки в формате:\n"
        "• URL: <code>Текст кнопки - ссылка</code>\n"
        "• Копирование: <code>copy:Текст кнопки:Текст для копирования</code>\n"
        "Каждая строка — новый ряд, разделитель кнопок в одном ряду — <code>|</code>.\n\n"
        "Отправьте <code>none</code> для удаления кнопок."
    )
    await callback.message.answer(
        text,
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="❌ Отменить")]],
            resize_keyboard=True
        )
    )
    await callback.answer()


@router.message(EditPostedPost.input_text, ~F.text.startswith("/"))
async def process_new_text(message: Message, state: FSMContext, db: Database, bot: Bot):
    if message.text == "❌ Отменить":
        await state.clear()
        await message.answer("Редактирование отменено.", reply_markup=get_main_menu_keyboard())
        return

    data = await state.get_data()
    post_id = data.get('edit_post_id')
    if not post_id:
        await state.clear()
        await message.answer("Сессия редактирования устарела.", reply_markup=get_main_menu_keyboard())
        return

    new_text = (message.html_text or message.text or message.caption or "").strip()
    if not new_text:
        await message.answer(
            "⚠️ Текст не может быть пустым. Отправьте новый текст или нажмите «❌ Отменить»."
        )
        return

    post = await db.get_post(post_id)
    if not post:
        await state.clear()
        await message.answer("Пост не найден.", reply_markup=get_main_menu_keyboard())
        return

    sent_messages = await db.get_sent_messages_by_post_id(post_id)
    if not sent_messages:
        await state.clear()
        await message.answer(
            "❌ В базе данных не найдены привязанные сообщения для этого поста.",
            reply_markup=get_main_menu_keyboard()
        )
        return

    content_type = post.get('content_type') or 'text'
    markup = await build_inline_keyboard(post, db)

    success_count = 0
    fail_errors: list[str] = []

    for row in sent_messages:
        channel_id = row['channel_id']
        message_id = row['message_id']
        kind = row.get('message_kind') or 'content'

        if kind == 'keyboard':
            continue

        try:
            if content_type == 'text' or kind == 'text':
                await bot.edit_message_text(
                    chat_id=channel_id,
                    message_id=message_id,
                    text=new_text,
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            elif content_type == 'media_group':
                if kind != 'content':
                    continue
                await bot.edit_message_caption(
                    chat_id=channel_id,
                    message_id=message_id,
                    caption=new_text,
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            elif content_type in ('sticker', 'video_note'):
                if kind != 'text':
                    continue
                await bot.edit_message_text(
                    chat_id=channel_id,
                    message_id=message_id,
                    text=new_text,
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            elif content_type == 'poll':
                continue
            else:
                await bot.edit_message_caption(
                    chat_id=channel_id,
                    message_id=message_id,
                    caption=new_text,
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            success_count += 1
        except Exception as e:  # noqa: BLE001 - collect edit errors
            fail_errors.append(get_friendly_error_message(str(e)))

    # Sticker/video note posts may not have a text message yet: add one.
    if success_count == 0 and content_type in ('sticker', 'video_note'):
        try:
            text_msg = await bot.send_message(
                chat_id=post['channel_id'],
                text=new_text,
                parse_mode="HTML",
                reply_markup=markup
            )
            await db.add_sent_post(post['channel_id'], text_msg.message_id, post_id, message_kind='text')
            success_count += 1
        except Exception as e:  # noqa: BLE001
            fail_errors.append(get_friendly_error_message(str(e)))

    await state.clear()

    if content_type == 'poll':
        await message.answer(
            "❌ Текст нативного опроса нельзя изменить после публикации. "
            "Удалите пост и опубликуйте новый опрос.",
            reply_markup=get_main_menu_keyboard()
        )
        return

    if success_count > 0:
        await db.update_post(post_id, text=new_text, parse_mode='HTML')
        suffix = ""
        if fail_errors:
            unique_errors = list(dict.fromkeys(fail_errors))
            suffix = (
                f"\n\n⚠️ Часть сообщений обновить не удалось ({len(fail_errors)}):\n"
                f"<code>{escape_html(unique_errors[0])[:400]}</code>"
            )
        await message.answer(
            f"✅ <b>Пост успешно отредактирован на канале!</b>\n"
            f"Обновлено сообщений: {success_count}.{suffix}",
            reply_markup=get_main_menu_keyboard()
        )
    else:
        err_msg = escape_html("\n".join(dict.fromkeys(fail_errors)) or "неизвестная ошибка")[:600]
        await message.answer(
            f"❌ <b>Не удалось обновить пост на канале.</b>\n\n"
            f"<b>Причины ошибок:</b>\n<code>{err_msg}</code>\n\n"
            f"<i>Бот должен оставаться администратором в канале с включённым разрешением "
            f"«Редактирование сообщений» (Edit Messages).</i>",
            reply_markup=get_main_menu_keyboard()
        )


@router.message(EditPostedPost.input_buttons, ~F.text.startswith("/"))
async def process_new_buttons(message: Message, state: FSMContext, db: Database, bot: Bot):
    if not message.text:
        await message.answer(
            "⚠️ Пожалуйста, отправьте кнопки текстом, <code>none</code> или нажмите «❌ Отменить»."
        )
        return
    if message.text == "❌ Отменить":
        await state.clear()
        await message.answer("Редактирование отменено.", reply_markup=get_main_menu_keyboard())
        return

    data = await state.get_data()
    post_id = data.get('edit_post_id')
    if not post_id:
        await state.clear()
        await message.answer("Сессия редактирования устарела.", reply_markup=get_main_menu_keyboard())
        return

    text = message.text.strip()

    try:
        buttons_json = None
        if text.lower() != 'none':
            buttons = parse_buttons(text)
            buttons_json = json.dumps(buttons, ensure_ascii=False)
    except ValueError as e:
        await message.answer(
            f"❌ <b>Ошибка в формате кнопок:</b>\n{escape_html(e)}\n\n"
            f"Попробуйте еще раз или отправьте <code>none</code>."
        )
        return

    post = await db.get_post(post_id)
    if not post:
        await state.clear()
        await message.answer("Пост не найден.", reply_markup=get_main_menu_keyboard())
        return

    sent_messages = await db.get_sent_messages_by_post_id(post_id)
    if not sent_messages:
        await state.clear()
        await message.answer(
            "❌ В базе данных не найдены привязанные сообщения для этого поста.",
            reply_markup=get_main_menu_keyboard()
        )
        return

    old_buttons_json = post.get('buttons_json')
    await db.update_post(post_id, buttons_json=buttons_json)
    post = await db.get_post(post_id)
    markup = await build_inline_keyboard(post, db) if post else None

    success_count = 0
    fail_errors: list[str] = []

    for row in sent_messages:
        try:
            await bot.edit_message_reply_markup(
                chat_id=row['channel_id'],
                message_id=row['message_id'],
                reply_markup=markup
            )
            success_count += 1
        except Exception as e:  # noqa: BLE001 - collect edit errors
            fail_errors.append(get_friendly_error_message(str(e)))

    await state.clear()

    if success_count > 0:
        suffix = ""
        if fail_errors:
            suffix = (
                f"\n\n⚠️ Часть сообщений обновить не удалось ({len(fail_errors)}):\n"
                f"<code>{escape_html(fail_errors[0])[:400]}</code>"
            )
        await message.answer(
            f"✅ <b>Кнопки поста успешно обновлены на канале!</b>\n"
            f"Обновлено сообщений: {success_count}.{suffix}",
            reply_markup=get_main_menu_keyboard()
        )
    else:
        # Nothing was updated - restore the previous buttons in DB.
        await db.update_post(post_id, buttons_json=old_buttons_json)
        err_msg = escape_html("\n".join(dict.fromkeys(fail_errors)) or "неизвестная ошибка")[:600]
        await message.answer(
            f"❌ <b>Не удалось обновить кнопки на канале.</b>\n\n"
            f"<b>Причины ошибок:</b>\n<code>{err_msg}</code>",
            reply_markup=get_main_menu_keyboard()
        )


# Forwarded post handler (Auto-registration and direct editing)
@router.message(F.forward_origin)
async def handle_forwarded_post(message: Message, bot: Bot, db: Database):
    user_id = message.from_user.id
    origin = message.forward_origin

    if not isinstance(origin, MessageOriginChannel):
        await message.answer("⚠️ Пожалуйста, перешлите сообщение именно из <b>канала</b>.")
        return

    channel_id = origin.chat.id
    message_id = origin.message_id

    await db.ensure_user(
        user_id,
        message.from_user.username or "",
        message.from_user.first_name or "",
    )

    # 1. Verify user is admin in that channel
    try:
        member = await bot.get_chat_member(channel_id, user_id)
        if member.status not in ('administrator', 'creator'):
            await message.answer("❌ Вы должны быть администратором в этом канале для редактирования постов.")
            return
    except Exception:
        await message.answer(
            "❌ Бот не может получить доступ к этому каналу. "
            "Убедитесь, что бот добавлен в канал как администратор."
        )
        return

    # 2. Make sure channel is registered in DB (auto-register if not)
    user_channels = await db.get_channels_by_user(user_id)
    channel_linked = next((c for c in user_channels if c['channel_id'] == channel_id), None)

    if not channel_linked:
        try:
            chat = await bot.get_chat(channel_id)
            title = chat.title or "Канал"
            username = chat.username or ""
            await db.add_channel(channel_id, title, username, user_id)
            await message.answer(f"📢 Канал «{escape_html(title)}» был автоматически подключен к вашему аккаунту!")
        except Exception:
            await db.add_channel(channel_id, "Канал", "", user_id)
            await message.answer("📢 Канал был автоматически подключен к вашему аккаунту!")

    # 3. Check if we already have this post in DB
    post = await db.get_post_by_sent_msg(channel_id, message_id)

    if post and post['user_id'] != user_id:
        await message.answer(
            "ℹ️ Этот пост уже привязан к другому пользователю бота. "
            "Редактировать его может только автор публикации."
        )
        return

    if not post:
        content_type = None
        media_file_id = None
        text = None
        poll_data_json = None

        if message.text:
            content_type = 'text'
            text = message.html_text
        elif message.photo:
            content_type = 'photo'
            media_file_id = message.photo[-1].file_id
            text = message.html_text
        elif message.video:
            content_type = 'video'
            media_file_id = message.video.file_id
            text = message.html_text
        elif message.document:
            content_type = 'document'
            media_file_id = message.document.file_id
            text = message.html_text
        elif message.audio:
            content_type = 'audio'
            media_file_id = message.audio.file_id
            text = message.html_text
        elif message.voice:
            content_type = 'voice'
            media_file_id = message.voice.file_id
            text = message.html_text
        elif message.animation:
            content_type = 'animation'
            media_file_id = message.animation.file_id
            text = message.html_text
        elif message.sticker:
            content_type = 'sticker'
            media_file_id = message.sticker.file_id
            text = message.html_text or None
        elif message.poll:
            content_type = 'poll'
            poll = message.poll
            poll_data = {
                "question": poll.question,
                "options": [opt.text for opt in poll.options],
                "is_anonymous": poll.is_anonymous,
                "type": poll.type,
                "allows_multiple_answers": poll.allows_multiple_answers,
                "allows_revoting": getattr(poll, "allows_revoting", True),
                "shuffle_options": getattr(poll, "shuffle_options", False),
                "description": getattr(poll, "description", None)
            }
            poll_data_json = json.dumps(poll_data, ensure_ascii=False)
            options_text = "\n".join(f"🔹 {opt.text}" for opt in poll.options)
            text = f"📊 <b>{html.escape(poll.question, quote=False)}</b>\n\n{escape_html(options_text)}"
        else:
            await message.answer("❌ Этот формат сообщений не поддерживается для редактирования.")
            return

        post_id = await db.create_post(
            user_id=user_id,
            channel_id=channel_id,
            content_type=content_type,
            text=text,
            media_file_id=media_file_id,
            status='posted',
            poll_data_json=poll_data_json
        )
        # Link sent post
        await db.add_sent_post(channel_id, message_id, post_id)
        post = await db.get_post(post_id)
    else:
        post_id = post['post_id']

    # Show menu to edit
    try:
        chat_info = await bot.get_chat(channel_id)
        chan_title = chat_info.title or "Канал"
    except Exception:
        chan_title = "Канал"

    preview_text = (
        f"🎯 <b>Распознан пересланный пост #{post_id}</b>\n\n"
        f"<b>Канал:</b> {escape_html(chan_title)}\n"
        f"<b>Тип контента:</b> <code>{escape_html(post['content_type'])}</code>\n"
    )
    if post.get('text'):
        preview_text += f"\n<b>Текущий текст/подпись:</b>\n{plain_preview(post['text'])}\n"

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📝 Изменить текст на канале", callback_data=f"hist_edit_txt:{post_id}"),
            InlineKeyboardButton(text="🔗 Изменить кнопки на канале", callback_data=f"hist_edit_btn:{post_id}")
        ],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="hist_cancel_edit")]
    ])

    await message.answer(preview_text, reply_markup=markup)


@router.callback_query(F.data == "hist_cancel_edit")
async def cancel_history_edit(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer("Редактирование отменено.", reply_markup=get_main_menu_keyboard())
    await callback.answer()
