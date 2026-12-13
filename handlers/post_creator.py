from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime

from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    InputMediaPhoto, InputMediaVideo, LinkPreviewOptions
)
from aiogram.exceptions import TelegramBadRequest

from config import MOSCOW_TZ
from database import Database
from handlers.common import (
    MAX_ALBUM_ITEMS,
    PREVIEW_ALBUM_KEY,
    PREVIEW_EXTRA_KEY,
    PREVIEW_MESSAGE_KEY,
    collect_preview_message_ids,
    delete_messages,
    delete_preview_messages,
    escape_html,
    reset_creation_state,
    telegram_text_length,
    text_limit_for_content,
    truncate_plain,
)
from handlers.start import get_main_menu_keyboard
from services.errors import friendly_telegram_error
from services.post_service import send_post, build_inline_keyboard
from services.scheduler_service import SchedulerService
from services.table_service import (
    convert_markdown_tables_in_text,
    render_table,
    parse_markdown_table,
    extract_text_and_table_from_message,
)

logger = logging.getLogger(__name__)
router = Router(name="post_creator")

class PostCreator(StatesGroup):
    select_channel = State()
    input_content = State()
    edit_post = State()
    edit_text = State()
    edit_media = State()
    input_buttons = State()
    input_reactions = State()
    input_schedule_time = State()
    input_table = State()
    add_album_media = State()
    input_stars = State()
    create_poll = State()

def get_cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="👀 Предпросмотр поста")],
            [KeyboardButton(text="❌ Отменить создание")]
        ],
        resize_keyboard=True
    )


# 1. Start post creation
@router.message(F.text == "✍️ Создать пост")
async def start_post_creation(message: Message, state: FSMContext, db: Database):
    await reset_creation_state(message.bot, message.chat.id, state, db)
    user_id = message.from_user.id
    channels = await db.get_channels_by_user(user_id)

    if not channels:
        await message.answer(
            "❌ <b>У вас нет подключенных каналов.</b>\n"
            "Пожалуйста, сначала добавьте канал в разделе «📢 Мои каналы»."
        )
        return

    text = "✍️ <b>Выберите канал для публикации:</b>"
    keyboard_rows = []
    for chan in channels:
        title = chan['title'] or "Канал"
        username = chan['username']
        display_name = f"{title} (@{username})" if username else title
        keyboard_rows.append([
            InlineKeyboardButton(
                text=display_name[:64],
                callback_data=f"post_chan:{chan['channel_id']}"
            )
        ])

    markup = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    await message.answer(text, reply_markup=markup)
    await state.set_state(PostCreator.select_channel)


@router.message(F.text == "❌ Отменить создание")
async def cancel_creation_message(message: Message, state: FSMContext, db: Database):
    """Registered early so it wins over every FSM input state."""
    await reset_creation_state(message.bot, message.chat.id, state, db)
    await message.answer("❌ Создание поста отменено.", reply_markup=get_main_menu_keyboard())


# 2. Channel selected
@router.callback_query(PostCreator.select_channel, F.data.startswith("post_chan:"))
async def channel_selected(callback: CallbackQuery, state: FSMContext, db: Database):
    try:
        channel_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка выбора канала.", show_alert=True)
        return
    user_id = callback.from_user.id

    channels = await db.get_channels_by_user(user_id)
    channel = next((c for c in channels if c['channel_id'] == channel_id), None)

    if not channel:
        await callback.answer("Канал не найден или у вас нет прав.", show_alert=True)
        return

    channel_title = channel['title'] or "Канал"
    await state.update_data(
        channel_id=channel_id,
        channel_title=channel_title,
        album_media=[],
        album_group_id=None,
        album_media_manual=False,
        content_type=None,
        media_file_id=None,
        text=None,
        html_text=None,
        raw_text=None,
        buttons=[],
        reactions=[],
        poll_data=None,
        star_count=0,
        show_caption_above_media=False,
        has_spoiler=False,
        link_preview_mode='default',
        parse_mode='HTML',
        table_matrix=None,
        created_draft_id=None,
        edit_post_id=None,
    )

    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer(
        f"Выбран канал: <b>{escape_html(channel_title)}</b>\n\n"
        "📥 <b>Отправьте содержимое поста.</b>\n"
        "Это может быть текст, фото, видео, альбом (медиагруппа), кружок, файл, аудио, стикер или гифка.\n"
        "Бот сохранит исходное форматирование текста.",
        reply_markup=get_cancel_keyboard()
    )
    await state.set_state(PostCreator.input_content)


# 3. Content received
@router.message(F.text == "👀 Предпросмотр поста")
async def preview_button_pressed(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if not current_state:
        await message.answer("Создание поста не активно. Нажмите «✍️ Создать пост».")
        return
    data = await state.get_data()
    if not data.get('channel_id'):
        await message.answer("Сначала выберите канал через «✍️ Создать пост».")
        return
    await show_preview(message, state)


CONTROL_TEXTS = {"❌ Отменить создание", "👀 Предпросмотр поста"}


@router.message(PostCreator.input_content, ~F.text.in_(CONTROL_TEXTS), ~F.text.startswith("/"))
@router.message(PostCreator.edit_post, ~F.text.in_(CONTROL_TEXTS), ~F.text.startswith("/"))
async def content_received(message: Message, state: FSMContext):
    data = await state.get_data()
    existing_content_type = data.get('content_type')
    existing_media_file_id = data.get('media_file_id')
    existing_text = data.get('text')
    existing_html_text = data.get('html_text')
    existing_raw_text = data.get('raw_text')
    album_media = list(data.get('album_media') or [])
    album_group_id = data.get('album_group_id')
    album_manual = bool(data.get('album_media_manual'))

    content_type = None
    media_file_id = None
    text = None
    poll_data = None
    text_is_generated = False
    new_album_group_id = album_group_id
    new_album_manual = album_manual

    extracted_text, extracted_table = extract_text_and_table_from_message(message)
    incoming_has_caption = bool(message.caption)

    # Check media formats
    if message.photo:
        content_type = 'photo'
        media_file_id = message.photo[-1].file_id
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
        if message.media_group_id:
            # Telegram delivers an album as a series of messages sharing media_group_id.
            if album_group_id and album_group_id != message.media_group_id:
                album_media = []
            new_album_group_id = message.media_group_id
            new_album_manual = False
            if len(album_media) < MAX_ALBUM_ITEMS:
                album_media.append({'media_type': 'photo', 'file_id': media_file_id, 'has_spoiler': False})
            content_type = 'media_group' if len(album_media) > 1 else 'photo'
        elif album_media and album_manual:
            if len(album_media) < MAX_ALBUM_ITEMS:
                album_media.append({'media_type': 'photo', 'file_id': media_file_id, 'has_spoiler': False})
            content_type = 'media_group' if len(album_media) > 1 else 'photo'
        else:
            # A new standalone photo replaces the previous album/media.
            album_media = []
            new_album_group_id = None
            new_album_manual = False
    elif message.video:
        content_type = 'video'
        media_file_id = message.video.file_id
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
        if message.media_group_id:
            if album_group_id and album_group_id != message.media_group_id:
                album_media = []
            new_album_group_id = message.media_group_id
            new_album_manual = False
            if len(album_media) < MAX_ALBUM_ITEMS:
                album_media.append({'media_type': 'video', 'file_id': media_file_id, 'has_spoiler': False})
            content_type = 'media_group' if len(album_media) > 1 else 'video'
        elif album_media and album_manual:
            if len(album_media) < MAX_ALBUM_ITEMS:
                album_media.append({'media_type': 'video', 'file_id': media_file_id, 'has_spoiler': False})
            content_type = 'media_group' if len(album_media) > 1 else 'video'
        else:
            album_media = []
            new_album_group_id = None
            new_album_manual = False
    elif message.document:
        content_type = 'document'
        media_file_id = message.document.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
    elif message.animation:
        content_type = 'animation'
        media_file_id = message.animation.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
    elif message.audio:
        content_type = 'audio'
        media_file_id = message.audio.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
    elif message.voice:
        content_type = 'voice'
        media_file_id = message.voice.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
    elif message.video_note:
        content_type = 'video_note'
        media_file_id = message.video_note.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        text = existing_text or ""
    elif message.sticker:
        content_type = 'sticker'
        media_file_id = message.sticker.file_id
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        text = existing_text or ""
    elif getattr(message, 'paid_media', None):
        pm = message.paid_media
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        if getattr(pm, 'photos', None):
            content_type = 'photo'
            media_file_id = pm.photos[-1].file_id
        elif getattr(pm, 'videos', None):
            content_type = 'video'
            media_file_id = pm.videos[-1].file_id
        else:
            await message.answer("⚠️ Платное медиа не содержит фото или видео.")
            return
        if incoming_has_caption:
            text = message.html_text or message.caption or extracted_text
        else:
            text = existing_text or ""
    elif message.poll:
        content_type = 'poll'
        album_media = []
        new_album_group_id = None
        new_album_manual = False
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
        options_text = "\n".join(f"🔹 {opt.text}" for opt in poll.options)
        text = f"📊 <b>{escape_html(poll.question)}</b>\n\n{escape_html(options_text)}"
        text_is_generated = True
    elif message.location or message.venue:
        content_type = 'text'
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        venue = message.venue
        loc = venue.location if venue else message.location
        if venue:
            text = (
                f"📍 <b>{escape_html(venue.title)}</b>\n"
                f"{escape_html(venue.address)}\n"
                f"<i>(Координаты: {loc.latitude}, {loc.longitude})</i>"
            )
        else:
            text = f"📍 <b>Локация:</b> <code>{loc.latitude}, {loc.longitude}</code>"
        text_is_generated = True
    elif message.contact:
        content_type = 'text'
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        contact = message.contact
        name = f"{contact.first_name} {contact.last_name or ''}".strip()
        text = f"👤 <b>Контакт:</b> {escape_html(name)}\n📞 <code>{escape_html(contact.phone_number)}</code>"
        text_is_generated = True
    elif message.dice:
        content_type = 'text'
        album_media = []
        new_album_group_id = None
        new_album_manual = False
        text = f"🎲 <b>Значение:</b> {message.dice.value}"
        text_is_generated = True
    elif message.text:
        # Pure text message: preserve existing media!
        if (existing_media_file_id and existing_content_type and existing_content_type != 'text') or (
            album_media and existing_content_type == 'media_group'
        ):
            content_type = existing_content_type
            media_file_id = existing_media_file_id
        else:
            content_type = 'text'
            media_file_id = None
        text = message.html_text or extracted_text or message.text or ""
    else:
        await message.answer(
            "⚠️ Этот тип сообщения не поддерживается. Отправьте текст, фото, видео, "
            "документ, аудио, голосовое, кружок, стикер, GIF или опрос."
        )
        return

    buttons = data.get('buttons', [])
    reactions = data.get('reactions', [])

    if text_is_generated:
        html_text = text
        raw_text = text
    elif incoming_has_caption:
        html_text = message.html_text or text
        raw_text = message.caption if message.caption is not None else text
    elif content_type != 'text':
        # Media arrived without caption: preserve existing formatted text
        html_text = existing_html_text if existing_html_text is not None else text
        raw_text = existing_raw_text if existing_raw_text is not None else text
    else:
        # Pure text message: update text, html_text, raw_text
        html_text = message.html_text or text
        raw_text = message.text if message.text is not None else text

    update_kwargs = {
        "content_type": content_type,
        "media_file_id": media_file_id,
        "album_media": album_media,
        "album_group_id": new_album_group_id,
        "album_media_manual": new_album_manual,
        "text": text,
        "html_text": html_text,
        "raw_text": raw_text,
        "buttons": buttons,
        "reactions": reactions,
        "poll_data": poll_data,
        "from_chat_id": message.chat.id,
        "source_message_id": message.message_id
    }
    if extracted_table:
        update_kwargs["table_matrix"] = extracted_table

    await state.update_data(**update_kwargs)
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)



# Helper to construct and show preview
async def show_preview(message: Message, state: FSMContext):
    data = await state.get_data()
    bot = message.bot
    chat_id = message.chat.id
    old_preview_ids = collect_preview_message_ids(data)

    parse_mode = data.get('parse_mode') or 'HTML'
    if parse_mode not in ('HTML', 'HTML_MANUAL', 'Markdown', 'MarkdownV2'):
        parse_mode = 'HTML'

    show_caption_above = bool(data.get('show_caption_above_media', False))
    has_spoiler = bool(data.get('has_spoiler', False))
    link_preview_mode = data.get('link_preview_mode', 'default')

    if parse_mode == 'HTML':
        text_to_send = str(data.get('html_text') or data.get('text') or "")
        actual_parse_mode = 'HTML'
    elif parse_mode == 'HTML_MANUAL':
        text_to_send = str(data.get('raw_text') or data.get('text') or "")
        actual_parse_mode = 'HTML'
    elif parse_mode == 'Markdown':
        text_to_send = str(data.get('raw_text') or data.get('text') or "")
        actual_parse_mode = 'Markdown'
    else:
        text_to_send = str(data.get('raw_text') or data.get('text') or "")
        actual_parse_mode = 'MarkdownV2'

    mode_names = {
        'HTML': 'Авто Telegram',
        'HTML_MANUAL': 'Вручную HTML',
        'Markdown': 'Markdown',
        'MarkdownV2': 'MarkdownV2'
    }
    mode_display = mode_names.get(parse_mode, 'Авто Telegram')

    # Construct the inline buttons markup
    keyboard_rows = []
    # 1. URL & CopyText buttons
    if data.get('buttons'):
        from aiogram.types import CopyTextButton
        for row in data['buttons']:
            if not isinstance(row, list):
                continue
            button_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                text = str(btn.get('text') or '').strip()
                if not text:
                    continue
                kwargs = {"text": text[:64]}
                if btn.get('url'):
                    kwargs['url'] = btn['url']
                elif btn.get('copy_text'):
                    kwargs['copy_text'] = CopyTextButton(text=str(btn['copy_text'])[:256])
                else:
                    continue
                if btn.get('style') in ('primary', 'success', 'danger'):
                    kwargs['style'] = btn['style']
                button_row.append(InlineKeyboardButton(**kwargs))
            if button_row:
                keyboard_rows.append(button_row)

    # 2. Reactions
    if data.get('reactions'):
        react_row = []
        for emoji in data['reactions'][:8]:
            react_row.append(InlineKeyboardButton(
                text=f"{emoji} 0"[:64],
                callback_data="preview_react_click"
            ))
        if react_row:
            keyboard_rows.append(react_row)

    content_type = data.get('content_type') or 'text'
    album_media = [item for item in (data.get('album_media') or []) if isinstance(item, dict)]
    media_id = data.get('media_file_id')

    # An album with a single item is just a normal single media post.
    if content_type == 'media_group' and len(album_media) == 1:
        item = album_media[0]
        media_id = item.get('file_id')
        content_type = item.get('media_type') if item.get('media_type') in ('photo', 'video') else 'document'
        album_media = []
    elif content_type == 'media_group' and not album_media:
        if media_id:
            content_type = 'photo'
        elif text_to_send:
            content_type = 'text'

    overlimit_note = ""
    if len(album_media) > MAX_ALBUM_ITEMS:
        overlimit_note = f" | ⚠️ больше {MAX_ALBUM_ITEMS}, лишние не отправятся"
    album_preview = album_media[:MAX_ALBUM_ITEMS]

    if not text_to_send and not media_id and not album_preview and content_type != 'poll':
        await message.answer("⚠️ Сначала отправьте текст или медиа для поста.")
        return
    if content_type == 'poll' and not data.get('poll_data'):
        content_type = 'text'

    # 3. Actions menu with modern Bot API features
    text_pos_btn = "📝 Текст: ⬆️ Сверху" if show_caption_above else "📝 Текст: ⬇️ Снизу"
    spoiler_btn = "🙈 Спойлер: ✅ ВКЛ" if has_spoiler else "👁️ Спойлер: ❌ ВЫКЛ"

    preview_mode_labels = {
        'default': '🔗 Ссылки: 🌐 Авто',
        'above': '🔗 Ссылки: ⬆️ Сверху',
        'disabled': '🔗 Ссылки: ❌ Выкл'
    }
    link_preview_btn = preview_mode_labels.get(link_preview_mode, '🔗 Ссылки: 🌐 Авто')

    is_quoted = (data.get('html_text') or data.get('text') or "").strip().startswith("<blockquote expandable>")
    quote_btn = "📖 Цитата: ✅ ВКЛ" if is_quoted else "📖 Цитата: ❌ ВЫКЛ"

    actions = [
        [
            InlineKeyboardButton(text="🔗 Кнопки", callback_data="post_edit_btn"),
            InlineKeyboardButton(text="😀 Реакции", callback_data="post_edit_react")
        ],
        [
            InlineKeyboardButton(text=text_pos_btn, callback_data="post_toggle_caption_pos"),
            InlineKeyboardButton(text=spoiler_btn, callback_data="post_toggle_spoiler")
        ],
        [
            InlineKeyboardButton(text=link_preview_btn, callback_data="post_toggle_link_preview"),
            InlineKeyboardButton(text=f"ℹ️ Разметка: {mode_display}", callback_data="post_toggle_markup")
        ],
        [
            InlineKeyboardButton(text=quote_btn, callback_data="post_toggle_quote"),
            InlineKeyboardButton(text="📊 Опрос", callback_data="post_create_poll")
        ]
    ]

    star_count = int(data.get('star_count') or 0)
    if content_type in ('photo', 'video', 'media_group') or album_preview:
        star_btn_label = f"⭐ Stars (Платный): {star_count}" if star_count > 0 else "⭐ Платный контент (Stars)"
        actions.append([
            InlineKeyboardButton(text=star_btn_label, callback_data="post_edit_stars")
        ])

    actions.extend([
        [
            InlineKeyboardButton(text="👀 Предпросмотр поста", callback_data="post_refresh_preview")
        ],
        [
            InlineKeyboardButton(text="📝 Текст", callback_data="post_edit_text"),
            InlineKeyboardButton(text="🖼️ Медиа", callback_data="post_edit_media"),
            InlineKeyboardButton(text="➕ Альбом", callback_data="post_add_album_media")
        ],
        [
            InlineKeyboardButton(text="📊 Таблица", callback_data="post_edit_table"),
            InlineKeyboardButton(text="📅 Отложить", callback_data="post_schedule")
        ],
        [
            InlineKeyboardButton(text="🚀 Опубликовать сейчас", callback_data="post_publish")
        ],
        [
            InlineKeyboardButton(text="❌ Отменить", callback_data="post_cancel")
        ]
    ])
    keyboard_rows.extend(actions)
    preview_markup = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

    channel_title = str(data.get('channel_title') or 'Канал')
    stars_info = f" | ⭐ {star_count} Stars" if star_count > 0 else ""
    media_info = f" | {len(album_preview)} медиа" if content_type == 'media_group' or len(album_preview) > 1 else ""
    header_raw = (
        f"👀 ПРЕДПРОСМОТР ПОСТА (канал: {channel_title[:60]} | "
        f"{content_type}{media_info}{stars_info}{overlimit_note}):"
    )

    text_limit = text_limit_for_content(
        content_type,
        has_media=bool(media_id or album_preview or content_type in ('photo', 'video', 'media_group')),
    )
    if content_type == 'poll':
        text_limit = 4096

    if actual_parse_mode == 'HTML':
        formatted_text = f"👀 <b>{escape_html(header_raw)}</b>\n\n{text_to_send}"
    elif actual_parse_mode == 'Markdown':
        safe_header = re.sub(r'[*_`\[\]]', '', header_raw)
        formatted_text = f"*{safe_header}*\n\n{text_to_send}"
    else:
        escaped_header = re.sub(r'([_*\[\]()~`>#+\-=|{}.!])', r'\\\1', header_raw)
        formatted_text = f"*{escaped_header}*\n\n{text_to_send}"

    # Telegram limits: 4096 chars for messages, 1024 for captions. Truncate a
    # too-long preview with a plain-text note instead of failing.
    if telegram_text_length(formatted_text) > text_limit:
        plain = data.get('raw_text') or data.get('text') or ""
        plain = html.unescape(re.sub(r'<[^>]+>', '', str(plain)))
        footer = (
            f"\n\n<i>⚠️ Текст сокращён в предпросмотре: {len(text_to_send)} символов, "
            f"лимит Telegram — {text_limit}.</i>"
        )
        available = max(100, text_limit - len(header_raw) - 120)
        truncated = truncate_plain(plain, available)
        formatted_text = (
            f"👀 <b>{escape_html(header_raw)}</b>\n\n"
            f"{escape_html(truncated)}{footer}"
        )
        # HTML escaping can make the string longer; shave until it fits.
        for _ in range(4):
            overflow = telegram_text_length(formatted_text) - text_limit
            if overflow <= 0:
                break
            available = max(20, available - overflow - 10)
            truncated = truncate_plain(plain, available)
            formatted_text = (
                f"👀 <b>{escape_html(header_raw)}</b>\n\n"
                f"{escape_html(truncated)}{footer}"
            )
        actual_parse_mode = 'HTML'
        text_to_send = truncated

    link_preview_options = None
    if link_preview_mode == 'disabled':
        link_preview_options = LinkPreviewOptions(is_disabled=True)
    elif link_preview_mode == 'above':
        link_preview_options = LinkPreviewOptions(show_above_text=True)

    sent_msg = None
    extra_msg = None
    album_message_ids: list[int] = []
    try:
        # Album preview
        if content_type == 'media_group' or len(album_preview) > 1:
            input_media = []
            for idx, item in enumerate(album_preview):
                m_type = item.get('media_type', 'photo')
                f_id = item.get('file_id')
                if not f_id:
                    continue
                caption = formatted_text if idx == 0 else None
                m_parse_mode = actual_parse_mode if idx == 0 else None
                m_show_above = show_caption_above if idx == 0 else None
                item_spoiler = bool(item.get('has_spoiler', 0)) or has_spoiler

                if m_type == 'photo':
                    input_media.append(InputMediaPhoto(
                        media=f_id,
                        caption=caption,
                        parse_mode=m_parse_mode,
                        show_caption_above_media=m_show_above,
                        has_spoiler=item_spoiler
                    ))
                elif m_type == 'video':
                    input_media.append(InputMediaVideo(
                        media=f_id,
                        caption=caption,
                        parse_mode=m_parse_mode,
                        show_caption_above_media=m_show_above,
                        has_spoiler=item_spoiler
                    ))

            if not input_media:
                raise ValueError("В альбоме нет подходящих фото или видео.")

            sent_group = await bot.send_media_group(chat_id=chat_id, media=input_media)
            album_message_ids = [item.message_id for item in sent_group]
            sent_msg = sent_group[0]
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=sent_msg.message_id,
                    reply_markup=preview_markup
                )
            except Exception:
                control_msg = await bot.send_message(
                    chat_id=chat_id,
                    text="⚙️ <b>Панель управления постом-альбомом:</b>",
                    reply_markup=preview_markup
                )
                sent_msg = control_msg

        elif content_type == 'poll':
            pdata = data.get('poll_data')
            try:
                sent_msg = await bot.send_poll(
                    chat_id=chat_id,
                    question=pdata['question'],
                    options=pdata['options'],
                    is_anonymous=pdata.get('is_anonymous', True),
                    type=pdata.get('type', 'regular'),
                    allows_multiple_answers=pdata.get('allows_multiple_answers', False),
                    allows_revoting=pdata.get('allows_revoting', True),
                    shuffle_options=pdata.get('shuffle_options', False),
                    description=pdata.get('description'),
                    reply_markup=preview_markup
                )
            except Exception as poll_error:
                logger.warning("Poll preview failed, falling back to text: %s", poll_error)
                sent_msg = await bot.send_message(
                    chat_id, formatted_text, parse_mode=actual_parse_mode,
                    reply_markup=preview_markup
                )
        elif content_type == 'text':
            kwargs = {
                "chat_id": chat_id,
                "text": formatted_text,
                "parse_mode": actual_parse_mode,
                "reply_markup": preview_markup,
            }
            if link_preview_options is not None:
                kwargs["link_preview_options"] = link_preview_options
            sent_msg = await bot.send_message(**kwargs)
        elif content_type == 'photo':
            sent_msg = await bot.send_photo(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                show_caption_above_media=show_caption_above, has_spoiler=has_spoiler,
                reply_markup=preview_markup
            )
        elif content_type == 'video':
            sent_msg = await bot.send_video(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                show_caption_above_media=show_caption_above, has_spoiler=has_spoiler,
                reply_markup=preview_markup
            )
        elif content_type == 'document':
            sent_msg = await bot.send_document(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                reply_markup=preview_markup
            )
        elif content_type == 'audio':
            sent_msg = await bot.send_audio(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                reply_markup=preview_markup
            )
        elif content_type == 'voice':
            sent_msg = await bot.send_voice(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                reply_markup=preview_markup
            )
        elif content_type == 'video_note':
            sent_msg = await bot.send_video_note(chat_id, media_id, reply_markup=preview_markup)
            if text_to_send:
                extra_msg = await bot.send_message(chat_id, formatted_text, parse_mode=actual_parse_mode)
        elif content_type == 'animation':
            sent_msg = await bot.send_animation(
                chat_id, media_id, caption=formatted_text, parse_mode=actual_parse_mode,
                show_caption_above_media=show_caption_above, has_spoiler=has_spoiler,
                reply_markup=preview_markup
            )
        elif content_type == 'sticker':
            sent_msg = await bot.send_sticker(chat_id, media_id, reply_markup=preview_markup)
            if text_to_send:
                extra_msg = await bot.send_message(chat_id, formatted_text, parse_mode=actual_parse_mode)
        else:
            sent_msg = await bot.send_message(
                chat_id, formatted_text, parse_mode=actual_parse_mode,
                reply_markup=preview_markup
            )
    except Exception as e:  # noqa: BLE001 - show a readable fallback to the user
        logger.error("Failed to send formatted preview: %s", e, exc_info=True)
        plain = data.get('raw_text') or data.get('text') or ""
        plain = html.unescape(re.sub(r'<[^>]+>', '', str(plain)))
        safe_error = escape_html(str(e))[:400]
        fallback_text = (
            f"⚠️ <b>ОШИБКА РАЗМЕТКИ ({escape_html(mode_display)}):</b>\n"
            f"<code>{safe_error}</code>\n\n"
            f"👀 <b>ПРЕДПРОСМОТР:</b>\n\n"
            f"{escape_html(truncate_plain(plain, 3500))}"
        )
        try:
            sent_msg = await bot.send_message(
                chat_id, fallback_text, parse_mode="HTML", reply_markup=preview_markup
            )
        except Exception as fallback_error:  # noqa: BLE001
            logger.error("Could not send preview fallback: %s", fallback_error)
            try:
                sent_msg = await bot.send_message(
                    chat_id,
                    "⚠️ Не удалось показать предпросмотр. Проверьте текст и разметку.",
                    reply_markup=preview_markup,
                    parse_mode=None
                )
            except Exception as final_error:  # noqa: BLE001 - do not crash the handler
                logger.error("Could not send minimal preview at all: %s", final_error)
                sent_msg = None

    new_preview_ids = []
    if sent_msg:
        new_preview_ids.append(sent_msg.message_id)
    if extra_msg:
        new_preview_ids.append(extra_msg.message_id)
    new_preview_ids.extend(album_message_ids)

    if not new_preview_ids:
        logger.error("Preview was not sent at all; keeping the previous preview ids.")
        return

    await state.update_data({
        PREVIEW_MESSAGE_KEY: sent_msg.message_id if sent_msg else None,
        PREVIEW_EXTRA_KEY: extra_msg.message_id if extra_msg else None,
        PREVIEW_ALBUM_KEY: album_message_ids,
    })

    new_ids_set = set(new_preview_ids)
    await delete_messages(bot, chat_id, [mid for mid in old_preview_ids if mid not in new_ids_set])



# Toggles
@router.callback_query(PostCreator.edit_post, F.data == "post_toggle_caption_pos")
async def toggle_caption_position(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    current = data.get('show_caption_above_media', False)
    await state.update_data(show_caption_above_media=not current)
    status_str = "сверху над медиа ⬆️" if not current else "снизу под медиа ⬇️"
    await callback.answer(f"Текст будет отображаться {status_str}")
    await show_preview(callback.message, state)


@router.callback_query(PostCreator.edit_post, F.data == "post_toggle_spoiler")
async def toggle_media_spoiler(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    current = data.get('has_spoiler', False)
    await state.update_data(has_spoiler=not current)
    status_str = "ВКЛЮЧЕН (медиа скрыто под блюр)" if not current else "ВЫКЛЮЧЕН"
    await callback.answer(f"Спойлер {status_str}")
    await show_preview(callback.message, state)


@router.callback_query(PostCreator.edit_post, F.data == "post_toggle_link_preview")
async def toggle_link_preview(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    modes = ['default', 'above', 'disabled']
    current = data.get('link_preview_mode', 'default')
    if current not in modes:
        current = 'default'
    next_mode = modes[(modes.index(current) + 1) % len(modes)]
    await state.update_data(link_preview_mode=next_mode)
    
    names = {
        'default': 'Автоматическое превью Telegram',
        'above': 'Превью ссылки НАД текстом ⬆️',
        'disabled': 'Превью ссылок ОТКЛЮЧЕНО ❌'
    }
    await callback.answer(f"Режим ссылок: {names[next_mode]}")
    await show_preview(callback.message, state)


# Expandable Blockquote Toggle (Bot API 7.5 - 10.x)
@router.callback_query(PostCreator.edit_post, F.data == "post_toggle_quote")
async def toggle_expandable_quote(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    text = data.get('html_text') or data.get('text') or ""
    if not text:
        await callback.answer("Сначала добавьте текст к посту!", show_alert=True)
        return
        
    trimmed = text.strip()
    prefix = "<blockquote expandable>"
    suffix = "</blockquote>"
    
    if trimmed.startswith(prefix) and trimmed.endswith(suffix):
        new_text = trimmed[len(prefix):-len(suffix)].strip()
        await state.update_data(text=new_text, html_text=new_text, raw_text=new_text)
        await callback.answer("Цитата развёрнута (теги удалены).")
    else:
        new_text = f"<blockquote expandable>{trimmed}</blockquote>"
        await state.update_data(text=new_text, html_text=new_text, raw_text=new_text, parse_mode='HTML')
        await callback.answer("Текст свёрнут в цитату <blockquote expandable>!")
        
    await show_preview(callback.message, state)


# Stars / Paid Media handlers (Bot API 7.5 - 10.x)
@router.callback_query(PostCreator.edit_post, F.data == "post_edit_stars")
async def request_stars_price(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_stars = int(data.get('star_count') or 0)
    curr_str = f" (сейчас: {curr_stars})" if curr_stars > 0 else ""
    text = (
        f"⭐ <b>Платный контент (Telegram Stars){curr_str}</b>\n\n"
        "Вы можете сделать фото, видео или альбом платным.\n"
        "Подписчики смогут открыть его только после оплаты указанного количества Звёзд.\n\n"
        "Отправьте количество Telegram Звёзд (от 1 до 2500).\n"
        "Отправьте <code>0</code> или <code>none</code>, чтобы сделать контент бесплатным."
    )
    await callback.message.answer(text, parse_mode="HTML")
    await state.set_state(PostCreator.input_stars)
    await callback.answer()


@router.message(PostCreator.input_stars, ~F.text.startswith("/"))
async def process_stars_price(message: Message, state: FSMContext):
    text = (message.text or "").strip().lower()
    if text in ('0', 'none', 'off', 'нет', 'выкл'):
        await state.update_data(star_count=0)
        await message.answer("✅ Платный доступ отключен. Контент бесплатный.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return

    try:
        stars = int(text)
    except ValueError:
        await message.answer(
            "❌ <b>Ошибка:</b> введите целое число от 1 до 2500 "
            "или <code>0</code> для отмены."
        )
        return

    if not (1 <= stars <= 2500):
        await message.answer(
            "❌ <b>Ошибка:</b> количество звёзд должно быть от 1 до 2500. "
            "Отправьте <code>0</code> для отмены."
        )
        return

    await state.update_data(star_count=stars)
    await message.answer(f"✅ Установлена стоимость: ⭐ {stars} Stars.")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)


# Poll creation handlers (Bot API 9.6 - 10.x)
@router.callback_query(PostCreator.edit_post, F.data == "post_create_poll")
async def request_poll_creation(callback: CallbackQuery, state: FSMContext):
    text = (
        "📊 <b>Создание опроса для канала</b>\n\n"
        "Вы можете отправить готовый опрос из Telegram (создайте опрос в скрепке и отправьте боту),\n"
        "или напишите опрос текстом в формате:\n\n"
        "<code>Вопрос опроса?\n"
        "Вариант 1\n"
        "Вариант 2\n"
        "Вариант 3</code>\n\n"
        "(Первая строка — вопрос, последующие — варианты ответов, от 2 до 10 вариантов)."
    )
    await callback.message.answer(text, parse_mode="HTML")
    await state.set_state(PostCreator.create_poll)
    await callback.answer()


@router.message(PostCreator.create_poll, ~F.text.startswith("/"))
async def process_poll_creation(message: Message, state: FSMContext):
    if message.poll:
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
        options_text = "\n".join(f"🔹 {opt.text}" for opt in poll.options)
        text = f"📊 <b>{escape_html(poll.question)}</b>\n\n{escape_html(options_text)}"
        await state.update_data(
            content_type='poll',
            poll_data=poll_data,
            album_media=[],
            album_group_id=None,
            album_media_manual=False,
            media_file_id=None,
            star_count=0,
            text=text,
            html_text=text,
            raw_text=text
        )
        await message.answer("✅ Нативный опрос сохранён!")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return

    lines = [line.strip() for line in (message.text or "").split("\n") if line.strip()]
    if len(lines) < 3:
        await message.answer(
            "❌ <b>Недостаточно данных для опроса.</b>\n"
            "Необходимо указать вопрос и минимум 2 варианта ответа (каждый с новой строки).\n"
            "Или отправьте нативный опрос через вложение в чат."
        )
        return

    question = lines[0]
    options = lines[1:11]
    if telegram_text_length(question) > 300:
        await message.answer("❌ Вопрос опроса длиннее 300 символов — сократите его.")
        return
    if any(telegram_text_length(opt) > 100 for opt in options):
        await message.answer("❌ Каждый вариант ответа должен быть не длиннее 100 символов.")
        return

    poll_data = {
        "question": question,
        "options": options,
        "is_anonymous": True,
        "type": "regular",
        "allows_multiple_answers": False,
        "allows_revoting": True,
        "shuffle_options": False,
        "description": None
    }
    options_text = "\n".join(f"🔹 {opt}" for opt in options)
    text = f"📊 <b>{escape_html(question)}</b>\n\n{escape_html(options_text)}"
    await state.update_data(
        content_type='poll',
        poll_data=poll_data,
        album_media=[],
        album_group_id=None,
        album_media_manual=False,
        media_file_id=None,
        star_count=0,
        text=text,
        html_text=text,
        raw_text=text
    )
    await message.answer("✅ Опрос сформирован!")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)


# Add media to album
@router.callback_query(PostCreator.edit_post, F.data == "post_add_album_media")
async def request_album_media(callback: CallbackQuery, state: FSMContext):
    await callback.message.answer(
        "📸 <b>Добавление медиа в альбом:</b>\n"
        "Отправьте фото или видео, чтобы добавить его к текущему посту (альбом до 10 элементов).",
        parse_mode="HTML"
    )
    await state.set_state(PostCreator.add_album_media)
    await callback.answer()


@router.message(PostCreator.add_album_media, ~F.text.startswith("/"))
async def process_album_media(message: Message, state: FSMContext):
    data = await state.get_data()
    album = list(data.get('album_media') or [])

    if not album and data.get('media_file_id') and data.get('content_type') in ('photo', 'video'):
        album.append({
            'media_type': data.get('content_type', 'photo'),
            'file_id': data.get('media_file_id'),
            'has_spoiler': bool(data.get('has_spoiler', False))
        })

    if len(album) >= MAX_ALBUM_ITEMS:
        await message.answer(
            f"⚠️ В альбоме уже {len(album)} элементов — это максимум Telegram. "
            "Удалить отдельный элемент нельзя, но можно заменить медиа через «🖼️ Медиа»."
        )
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return

    if message.photo:
        album.append({'media_type': 'photo', 'file_id': message.photo[-1].file_id, 'has_spoiler': False})
    elif message.video:
        album.append({'media_type': 'video', 'file_id': message.video.file_id, 'has_spoiler': False})
    else:
        await message.answer("⚠️ Поддерживаются только фото и видео для альбомов.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return

    content_type = 'media_group' if len(album) > 1 else album[0]['media_type']
    await state.update_data(
        album_media=album,
        album_media_manual=True,
        album_group_id=None,
        content_type=content_type,
        media_file_id=album[-1]['file_id'],
    )
    await message.answer(f"✅ Медиа добавлено в альбом! Всего элементов: {len(album)}.")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)


@router.callback_query(PostCreator.edit_post, F.data == "preview_react_click")
async def preview_react_click(callback: CallbackQuery):
    await callback.answer("В предпросмотре реакция не нажимается.", show_alert=True)


# 4. Buttons input
@router.callback_query(PostCreator.edit_post, F.data == "post_edit_btn")
async def request_url_buttons(callback: CallbackQuery, state: FSMContext):
    text = (
        "🔗 <b>Добавление кнопок к посту</b>\n\n"
        "Поддерживаются:\n"
        "• <b>URL-ссылки:</b> <code>Текст кнопки - https://ссылка</code>\n"
        "• <b>Копирование в 1 клик (промокод/текст):</b>\n"
        "<code>copy:Скопировать промокод:SALE2026</code>\n"
        "или <code>Промокод - copy:SALE2026</code>\n\n"
        "Разделитель кнопок в одном ряду — <code>|</code>.\n"
        "Каждая строка — новый ряд кнопок.\n\n"
        "Отправьте <code>none</code> для удаления всех кнопок."
    )
    await callback.message.answer(text, parse_mode="HTML")
    await state.set_state(PostCreator.input_buttons)
    await callback.answer()


@router.message(PostCreator.input_buttons, ~F.text.startswith("/"))
async def process_url_buttons(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("⚠️ Пожалуйста, отправьте текстовое сообщение со списком кнопок или <code>none</code> для отмены.", parse_mode="HTML")
        return
    text = message.text.strip()
    
    if text.lower() == 'none':
        await state.update_data(buttons=[])
        await message.answer("✅ Кнопки удалены.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return
        
    try:
        buttons = parse_buttons(text)
        await state.update_data(buttons=buttons)
        await message.answer("✅ Кнопки успешно добавлены.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
    except ValueError as e:
        await message.answer(f"❌ <b>Ошибка в формате кнопок:</b>\n{e}\n\nПопробуйте еще раз или отправьте <code>none</code>.", parse_mode="HTML")


def parse_buttons(text: str) -> list:
    rows = []
    lines = text.strip().split("\n")

    color_map = {
        'primary': 'primary', 'blue': 'primary',
        'success': 'success', 'green': 'success',
        'danger': 'danger', 'red': 'danger'
    }

    total_buttons = 0
    for line in lines:
        if not line.strip():
            continue
        row_buttons = []
        buttons_raw = line.split("|")
        for btn_raw in buttons_raw:
            btn_raw = btn_raw.strip()
            if not btn_raw:
                continue

            # Check for CopyTextButton format: copy:Button Text:Copy text
            if btn_raw.lower().startswith("copy:"):
                parts = btn_raw.split(":", 2)
                if len(parts) != 3 or not parts[1].strip() or not parts[2].strip():
                    raise ValueError(
                        "Формат копирования: <code>copy:Текст кнопки:Текст для копирования</code>."
                    )
                btn_name = parts[1].strip()
                copy_val = parts[2].strip()
                if len(btn_name) > 64:
                    raise ValueError(f"Текст кнопки «{btn_name[:30]}…» длиннее 64 символов.")
                if len(copy_val) > 256:
                    raise ValueError("Текст для копирования не может быть длиннее 256 символов.")
                row_buttons.append({"text": btn_name, "copy_text": copy_val})
                total_buttons += 1
                continue

            # Check for Button Name - copy:Copy text
            if "- copy:" in btn_raw.lower() or "— copy:" in btn_raw.lower():
                sep = "- copy:" if "- copy:" in btn_raw.lower() else "— copy:"
                name_part, copy_part = re.split(re.escape(sep), btn_raw, flags=re.IGNORECASE, maxsplit=1)
                name_part = name_part.strip()
                copy_part = copy_part.strip()
                if not name_part or not copy_part:
                    raise ValueError(
                        "Формат копирования: <code>Текст кнопки - copy:Текст для копирования</code>."
                    )
                if len(name_part) > 64:
                    raise ValueError(f"Текст кнопки «{name_part[:30]}…» длиннее 64 символов.")
                if len(copy_part) > 256:
                    raise ValueError("Текст для копирования не может быть длиннее 256 символов.")
                row_buttons.append({"text": name_part, "copy_text": copy_part})
                total_buttons += 1
                continue

            # Match URL
            match = re.search(r'(https?://\S+|tg://\S+)', btn_raw)
            if not match:
                raise ValueError(f"В кнопке «{btn_raw}» не найдена ссылка или формат copy:.")
            url = match.group(1).strip().rstrip(',.;')
            name = btn_raw[:match.start()].strip()
            name = re.sub(r'\s*[-\u2014]\s*$', '', name).strip()

            if not name:
                raise ValueError("Текст кнопки не может быть пустым.")
            if len(name) > 64:
                raise ValueError(f"Текст кнопки «{name[:30]}…» длиннее 64 символов.")

            post_url_part = btn_raw[match.end():].strip()
            style = None
            words = re.split(r'[\s\-—|]+', post_url_part)
            for word in words:
                clean_word = word.strip().lower().replace('style:', '').strip()
                if clean_word in color_map:
                    style = color_map[clean_word]

            btn_dict = {"text": name, "url": url}
            if style:
                btn_dict["style"] = style
            row_buttons.append(btn_dict)
            total_buttons += 1

        if row_buttons:
            rows.append(row_buttons)
        if total_buttons > 100:
            raise ValueError("Слишком много кнопок: Telegram принимает не более 100.")

    if not rows:
        raise ValueError("Не найдено ни одной кнопки.")
    return rows


# 5. Reactions input
@router.callback_query(PostCreator.edit_post, F.data == "post_edit_react")
async def request_reactions(callback: CallbackQuery, state: FSMContext):
    text = (
        "😀 <b>Добавление кнопок-реакций</b>\n\n"
        "Отправьте эмоджи через пробел или запятую (до 8 реакций).\n\n"
        "<b>Пример:</b> <code>👍 👎 🔥 ❤️ 🎉</code>\n\n"
        "Отправьте <code>none</code> для удаления реакций."
    )
    await callback.message.answer(text, parse_mode="HTML")
    await state.set_state(PostCreator.input_reactions)
    await callback.answer()


@router.message(PostCreator.input_reactions, ~F.text.startswith("/"))
async def process_reactions(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("⚠️ Пожалуйста, отправьте эмоджи текстом или <code>none</code> для удаления реакций.", parse_mode="HTML")
        return
    text = message.text.strip()
    
    if text.lower() == 'none':
        await state.update_data(reactions=[])
        await message.answer("✅ Реакции удалены.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
        return
        
    try:
        reactions = parse_reactions(text)
        await state.update_data(reactions=reactions)
        await message.answer("✅ Кнопки-реакции добавлены.")
        await state.set_state(PostCreator.edit_post)
        await show_preview(message, state)
    except ValueError as e:
        await message.answer(f"❌ <b>Ошибка:</b>\n{e}\n\nПопробуйте еще раз или отправьте <code>none</code>.", parse_mode="HTML")


def parse_reactions(text: str) -> list:
    raw_list = re.split(r'[\s,\n]+', text.strip())
    reactions = []
    for token in raw_list:
        token = token.strip()
        if not token:
            continue
        # Complex emoji (ZWJ families, flags) are longer than one code point,
        # so only cap the length that fits into a Telegram button.
        if len(token) > 64:
            continue
        reactions.append(token)
    if not reactions:
        raise ValueError("Не найдено подходящих эмоджи.")
    return reactions[:8]


# 6. Change text/media during creation
@router.callback_query(PostCreator.edit_post, F.data == "post_refresh_preview")
async def callback_refresh_preview(callback: CallbackQuery, state: FSMContext):
    await callback.answer("Обновляю предпросмотр...")
    await show_preview(callback.message, state)


@router.callback_query(PostCreator.edit_post, F.data == "post_edit_text")
async def edit_text_request(callback: CallbackQuery, state: FSMContext):
    await callback.message.answer(
        "📝 <b>Отправьте новый текст поста:</b>\n"
        "<i>(Прикреплённые медиафайлы и кнопки сохранятся без изменений)</i>",
        parse_mode="HTML",
        reply_markup=get_cancel_keyboard()
    )
    await state.set_state(PostCreator.edit_text)
    await callback.answer()


@router.message(PostCreator.edit_text, ~F.text.startswith("/"))
async def process_edit_text(message: Message, state: FSMContext):
    extracted_text, _ = extract_text_and_table_from_message(message)
    new_text = message.html_text or extracted_text or message.text or message.caption or ""
    new_raw = message.text or message.caption or new_text

    if not str(new_text).strip():
        await message.answer("⚠️ Текст не может быть пустым. Отправьте текст поста.")
        return

    data = await state.get_data()
    if data.get('content_type') == 'poll':
        await state.update_data(content_type='text', poll_data=None)

    await state.update_data(
        text=new_text,
        html_text=new_text,
        raw_text=new_raw
    )
    await message.answer("✅ Текст поста обновлён!")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)


@router.callback_query(PostCreator.edit_post, F.data == "post_edit_media")
async def edit_media_request(callback: CallbackQuery, state: FSMContext):
    await callback.message.answer(
        "🖼️ <b>Отправьте новое медиа (фото, видео, гифку, стикер, аудио, документ):</b>\n"
        "<i>(Если отправить без подписи, текущий текст поста сохранится)</i>",
        parse_mode="HTML",
        reply_markup=get_cancel_keyboard()
    )
    await state.set_state(PostCreator.edit_media)
    await callback.answer()


@router.message(PostCreator.edit_media, ~F.text.startswith("/"))
async def process_edit_media(message: Message, state: FSMContext):
    data = await state.get_data()
    existing_text = data.get('text')
    existing_html_text = data.get('html_text')
    existing_raw_text = data.get('raw_text')
    
    content_type = None
    media_file_id = None
    
    if message.photo:
        content_type = 'photo'
        media_file_id = message.photo[-1].file_id
    elif message.video:
        content_type = 'video'
        media_file_id = message.video.file_id
    elif message.document:
        content_type = 'document'
        media_file_id = message.document.file_id
    elif message.animation:
        content_type = 'animation'
        media_file_id = message.animation.file_id
    elif message.audio:
        content_type = 'audio'
        media_file_id = message.audio.file_id
    elif message.voice:
        content_type = 'voice'
        media_file_id = message.voice.file_id
    elif message.video_note:
        content_type = 'video_note'
        media_file_id = message.video_note.file_id
    elif message.sticker:
        content_type = 'sticker'
        media_file_id = message.sticker.file_id
    elif getattr(message, 'paid_media', None):
        pm = message.paid_media
        if hasattr(pm, 'photos') and pm.photos:
            content_type = 'photo'
            media_file_id = pm.photos[-1].file_id
        elif hasattr(pm, 'videos') and pm.videos:
            content_type = 'video'
            media_file_id = pm.videos[-1].file_id
    else:
        await message.answer("⚠️ Пожалуйста, отправьте медиафайл (фото, видео, документ и т.д.) или нажмите «❌ Отменить создание».")
        return

    update_kwargs = {
        "content_type": content_type,
        "media_file_id": media_file_id,
        "album_media": [],  # Single media replaces album
        "album_group_id": None,
        "album_media_manual": False,
        "poll_data": None,
    }
    
    # If media has caption, update text; if not, preserve existing text
    if message.caption:
        update_kwargs["text"] = message.html_text or message.caption
        update_kwargs["html_text"] = message.html_text or message.caption
        update_kwargs["raw_text"] = message.caption
    else:
        update_kwargs["text"] = existing_text or ""
        update_kwargs["html_text"] = existing_html_text if existing_html_text is not None else (existing_text or "")
        update_kwargs["raw_text"] = existing_raw_text if existing_raw_text is not None else (existing_text or "")
        
    await state.update_data(**update_kwargs)
    await message.answer("✅ Медиа обновлено!")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)



# 6.1 Table formatting handlers
@router.callback_query(PostCreator.edit_post, F.data == "post_edit_table")
@router.callback_query(PostCreator.edit_post, F.data.startswith("post_table_format:"))
async def handle_table_menu(callback: CallbackQuery, state: FSMContext):
    if callback.data.startswith("post_table_format:"):
        style = callback.data.split(":", 1)[1]
        if style not in ('box', 'ascii', 'compact', 'simple'):
            await callback.answer("Неизвестный стиль таблицы.", show_alert=True)
            return
        data = await state.get_data()
        current_html = str(data.get('html_text') or data.get('text') or "")
        current_raw = str(data.get('raw_text') or data.get('text') or "")

        new_html = convert_markdown_tables_in_text(current_html, style=style, format_html=True)
        new_raw = convert_markdown_tables_in_text(current_raw, style=style, format_html=False)

        await state.update_data(html_text=new_html, raw_text=new_raw, text=new_html)
        await callback.answer("✅ Таблицы в тексте успешно отформатированы!")
        await show_preview(callback.message, state)
        return

    menu_text = (
        "📊 <b>Управление таблицами в посте:</b>\n\n"
        "Бот найдёт Markdown-таблицы (строки, начинающиеся и заканчивающиеся на <code>|</code>) "
        "и заменит их на аккуратную моноширинную таблицу."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📦 Рамка Unicode (┌─┬─┐)", callback_data="post_table_format:box"),
            InlineKeyboardButton(text="📐 ASCII (+---+)", callback_data="post_table_format:ascii")
        ],
        [
            InlineKeyboardButton(text="📋 Компактная (a | b)", callback_data="post_table_format:compact"),
            InlineKeyboardButton(text="➖ Простая (без рамки)", callback_data="post_table_format:simple")
        ],
        [
            InlineKeyboardButton(text="➕ Вставить новую таблицу", callback_data="post_table_input")
        ],
        [
            InlineKeyboardButton(text="🔙 Назад к превью", callback_data="post_table_back")
        ]
    ])
    await callback.message.answer(menu_text, reply_markup=kb)
    await callback.answer()


@router.callback_query(PostCreator.edit_post, F.data == "post_table_back")
async def table_back(callback: CallbackQuery, state: FSMContext):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await show_preview(callback.message, state)
    await callback.answer()


@router.callback_query(PostCreator.edit_post, F.data == "post_table_input")
async def request_table_input(callback: CallbackQuery, state: FSMContext):
    text = (
        "➕ <b>Добавление таблицы</b>\n\n"
        "Отправьте данные таблицы в формате <code>Столбец 1 | Столбец 2</code>:\n\n"
        "<code>Товар | Цена | В наличии\nЯблоки | 100р | Да\nГруши | 150р | Нет</code>"
    )
    await callback.message.answer(text)
    await state.set_state(PostCreator.input_table)
    await callback.answer()


@router.message(PostCreator.input_table, ~F.text.startswith("/"))
async def process_table_input(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("⚠️ Пожалуйста, отправьте таблицу в текстовом виде.")
        return
    raw_input = message.text.strip()
    rows = parse_markdown_table(raw_input)
    if not rows:
        lines = [line.strip() for line in raw_input.split("\n") if line.strip()]
        rows = [[cell.strip() for cell in line.split("|")] for line in lines]

    if not rows:
        await message.answer("❌ <b>Не удалось распознать таблицу.</b> Попробуйте еще раз.")
        return

    data = await state.get_data()
    current_html = str(data.get('html_text') or data.get('text') or "")
    current_raw = str(data.get('raw_text') or data.get('text') or "")
    parse_mode = data.get('parse_mode') or 'HTML'

    table_plain = render_table(rows, style="box")
    table_html = f"<pre><code>{escape_html(table_plain)}</code></pre>"
    if parse_mode in ('Markdown', 'MarkdownV2'):
        safe_table_plain = table_plain.replace("```", "'''")
        table_raw = f"```\n{safe_table_plain}\n```"
    else:
        table_raw = table_plain

    new_html = (current_html + "\n\n" + table_html) if current_html else table_html
    new_raw = (current_raw + "\n\n" + table_raw) if current_raw else table_raw

    await state.update_data(
        html_text=new_html,
        raw_text=new_raw,
        text=new_html,
        table_matrix=rows
    )
    await message.answer("✅ Таблица успешно добавлена в пост!")
    await state.set_state(PostCreator.edit_post)
    await show_preview(message, state)


# 7. Publish now
@router.callback_query(PostCreator.edit_post, F.data == "post_publish")
async def publish_now(callback: CallbackQuery, state: FSMContext, db: Database, bot: Bot, scheduler_service: SchedulerService):
    data = await state.get_data()
    user_id = callback.from_user.id
    channel_id = data.get('channel_id')
    content_type = data.get('content_type')

    if not channel_id or not content_type:
        await callback.answer("Сначала выберите канал и отправьте содержимое поста.", show_alert=True)
        return

    edit_post_id = data.get('edit_post_id')
    created_draft_id = data.get('created_draft_id')
    post_id = edit_post_id or created_draft_id

    parse_mode = data.get('parse_mode') or 'HTML'
    actual_db_parse_mode = 'HTML' if parse_mode in ('HTML', 'HTML_MANUAL') else parse_mode
    text_to_save = data.get('html_text') if parse_mode == 'HTML' else data.get('raw_text')
    if text_to_save is None:
        text_to_save = data.get('text')
    text_to_save = str(text_to_save or "")

    album_media = data.get('album_media') or []
    if len(album_media) > MAX_ALBUM_ITEMS:
        await callback.message.answer(
            f"❌ В альбоме {len(album_media)} элементов, а Telegram принимает не более "
            f"{MAX_ALBUM_ITEMS}. Удалите лишние через «🖼️ Медиа»."
        )
        await callback.answer()
        return

    has_media = bool(data.get('media_file_id') or album_media)
    if content_type == 'text' and not text_to_save.strip():
        await callback.message.answer("❌ Добавьте текст поста перед публикацией.")
        await callback.answer()
        return
    if content_type in ('photo', 'video', 'media_group') and not has_media:
        await callback.message.answer("❌ Не найдено медиа для публикации. Отправьте фото или видео заново.")
        await callback.answer()
        return

    if content_type != 'poll':
        limit = text_limit_for_content(content_type, has_media=has_media)
        if telegram_text_length(text_to_save) > limit:
            await callback.message.answer(
                f"❌ Текст не помещается в лимит Telegram: "
                f"{telegram_text_length(text_to_save)} из {limit} символов. "
                "Сократите текст (или перенесите часть в подпись к другому медиа)."
            )
            await callback.answer()
            return

    table_matrix_json = json.dumps(data['table_matrix'], ensure_ascii=False) if data.get('table_matrix') else None

    # Link preview options JSON
    link_preview_mode = data.get('link_preview_mode', 'default')
    lpo_dict = None
    if link_preview_mode == 'disabled':
        lpo_dict = {"is_disabled": True}
    elif link_preview_mode == 'above':
        lpo_dict = {"show_above_text": True}
    link_preview_options_json = json.dumps(lpo_dict) if lpo_dict else None

    show_caption_above = bool(data.get('show_caption_above_media', False))
    has_spoiler = bool(data.get('has_spoiler', False))
    star_count = int(data.get('star_count') or 0)
    poll_data_json = json.dumps(data['poll_data'], ensure_ascii=False) if data.get('poll_data') else None
    buttons_json = json.dumps(data.get('buttons', []), ensure_ascii=False) if data.get('buttons') else None
    reactions_json = json.dumps(data.get('reactions', []), ensure_ascii=False) if data.get('reactions') else None

    post_kwargs = dict(
        content_type=content_type,
        text=text_to_save,
        media_file_id=data.get('media_file_id'),
        buttons_json=buttons_json,
        reactions_json=reactions_json,
        parse_mode=actual_db_parse_mode,
        table_matrix_json=table_matrix_json,
        from_chat_id=data.get('from_chat_id'),
        source_message_id=data.get('source_message_id'),
        show_caption_above_media=show_caption_above,
        has_spoiler=has_spoiler,
        link_preview_options_json=link_preview_options_json,
        star_count=star_count,
        poll_data_json=poll_data_json,
    )

    if post_id:
        await db.update_post(post_id, status='draft', **post_kwargs)
    else:
        post_id = await db.create_post(
            user_id=user_id,
            channel_id=channel_id,
            status='draft',
            **post_kwargs
        )
        await state.update_data(created_draft_id=post_id)

    # Always replace album items so switching from an album to single media
    # doesn't leave stale rows behind.
    await db.clear_post_media(post_id)
    for idx, item in enumerate(album_media):
        if not item.get('file_id'):
            continue
        await db.add_post_media(
            post_id=post_id,
            media_type=item.get('media_type', 'photo'),
            file_id=item['file_id'],
            position=idx,
            has_spoiler=item.get('has_spoiler', False) or has_spoiler
        )

    success, error = await send_post(bot, db, post_id, channel_id)

    if success:
        if edit_post_id:
            try:
                scheduler_service.remove_job(post_id)
            except Exception as exc:  # noqa: BLE001 - publishing already succeeded
                logger.warning("Could not remove scheduler job for post %s: %s", post_id, exc)
        preview_data = await state.get_data()
        await delete_preview_messages(bot, callback.message.chat.id, preview_data)
        await state.clear()
        await callback.message.answer(
            "🚀 <b>Пост успешно опубликован!</b>",
            reply_markup=get_main_menu_keyboard()
        )
    else:
        friendly = friendly_telegram_error(error, action="send")
        await callback.message.answer(
            f"❌ <b>Не удалось отправить пост.</b>\n\n"
            f"<b>Причина:</b> <code>{escape_html(friendly)[:600]}</code>\n\n"
            f"<i>Проверьте права бота в канале и попробуйте ещё раз — черновик сохранён.</i>"
        )

    await callback.answer()


# 8. Cancel button handling
@router.callback_query(F.data == "post_cancel")
async def cancel_creation_callback(callback: CallbackQuery, state: FSMContext, db: Database):
    await reset_creation_state(callback.message.bot, callback.message.chat.id, state, db)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.message.answer("❌ Создание поста отменено.", reply_markup=get_main_menu_keyboard())
    await callback.answer()


# 9. Schedule post handlers
@router.callback_query(PostCreator.edit_post, F.data == "post_schedule")
async def request_schedule_time(callback: CallbackQuery, state: FSMContext):
    text = (
        "📅 <b>Планирование публикации</b>\n\n"
        "Отправьте дату и время публикации в формате: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code> (по Московскому времени, UTC+3).\n\n"
        "<b>Пример:</b> <code>08.07.2026 18:30</code>"
    )
    await callback.message.answer(text, parse_mode="HTML")
    await state.set_state(PostCreator.input_schedule_time)
    await callback.answer()


@router.message(PostCreator.input_schedule_time, ~F.text.startswith("/"))
async def process_schedule_time(message: Message, state: FSMContext, db: Database, scheduler_service: SchedulerService):
    if not message.text:
        await message.answer("⚠️ Пожалуйста, отправьте дату и время текстом в формате: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>.")
        return
    text = message.text.strip()

    try:
        schedule_dt = parse_schedule_time_string(text)
    except ValueError as e:
        await message.answer(
            f"❌ <b>Ошибка:</b> {escape_html(e)}\n\n"
            f"Пожалуйста, отправьте корректную дату в формате: <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>."
        )
        return

    data = await state.get_data()
    user_id = message.from_user.id
    channel_id = data.get('channel_id')
    content_type = data.get('content_type')
    if not channel_id or not content_type:
        await message.answer("❌ Сессия создания поста устарела. Начните заново через «✍️ Создать пост».")
        return

    edit_post_id = data.get('edit_post_id')
    created_draft_id = data.get('created_draft_id')
    post_id = edit_post_id or created_draft_id
    # When editing an existing scheduled post, keep its scheduler job until the
    # new time is saved; add_job(replace_existing=True) updates it in place.

    parse_mode = data.get('parse_mode') or 'HTML'
    actual_db_parse_mode = 'HTML' if parse_mode in ('HTML', 'HTML_MANUAL') else parse_mode
    text_to_save = data.get('html_text') if parse_mode == 'HTML' else data.get('raw_text')
    if text_to_save is None:
        text_to_save = data.get('text')
    text_to_save = str(text_to_save or "")

    album_media = data.get('album_media') or []
    if len(album_media) > MAX_ALBUM_ITEMS:
        await message.answer(
            f"❌ В альбоме {len(album_media)} элементов, а Telegram принимает не более "
            f"{MAX_ALBUM_ITEMS}."
        )
        return

    has_media = bool(data.get('media_file_id') or album_media)
    if content_type == 'text' and not text_to_save.strip():
        await message.answer("❌ Добавьте текст поста перед планированием.")
        return
    if content_type in ('photo', 'video', 'media_group') and not has_media:
        await message.answer("❌ Не найдено медиа для публикации. Отправьте фото или видео заново.")
        return
    if content_type != 'poll':
        limit = text_limit_for_content(content_type, has_media=has_media)
        if telegram_text_length(text_to_save) > limit:
            await message.answer(
                f"❌ Текст не помещается в лимит Telegram: "
                f"{telegram_text_length(text_to_save)} из {limit} символов."
            )
            return

    scheduled_at_str = schedule_dt.strftime("%Y-%m-%d %H:%M:%S")
    show_caption_above = bool(data.get('show_caption_above_media', False))
    has_spoiler = bool(data.get('has_spoiler', False))

    link_preview_mode = data.get('link_preview_mode', 'default')
    lpo_dict = None
    if link_preview_mode == 'disabled':
        lpo_dict = {"is_disabled": True}
    elif link_preview_mode == 'above':
        lpo_dict = {"show_above_text": True}
    link_preview_options_json = json.dumps(lpo_dict) if lpo_dict else None

    star_count = int(data.get('star_count') or 0)
    if star_count > 0 and not has_media:
        await message.answer("❌ Для платного контента нужно прикрепить фото или видео.")
        return

    poll_data_json = json.dumps(data['poll_data'], ensure_ascii=False) if data.get('poll_data') else None
    buttons_json = json.dumps(data.get('buttons', []), ensure_ascii=False) if data.get('buttons') else None
    reactions_json = json.dumps(data.get('reactions', []), ensure_ascii=False) if data.get('reactions') else None
    table_matrix_json = json.dumps(data['table_matrix'], ensure_ascii=False) if data.get('table_matrix') else None

    post_kwargs = dict(
        content_type=content_type,
        text=text_to_save,
        media_file_id=data.get('media_file_id'),
        buttons_json=buttons_json,
        reactions_json=reactions_json,
        parse_mode=actual_db_parse_mode,
        status='scheduled',
        scheduled_at=scheduled_at_str,
        table_matrix_json=table_matrix_json,
        from_chat_id=data.get('from_chat_id'),
        source_message_id=data.get('source_message_id'),
        show_caption_above_media=show_caption_above,
        has_spoiler=has_spoiler,
        link_preview_options_json=link_preview_options_json,
        star_count=star_count,
        poll_data_json=poll_data_json,
    )

    if post_id:
        await db.update_post(post_id, **post_kwargs)
    else:
        post_id = await db.create_post(
            user_id=user_id,
            channel_id=channel_id,
            **post_kwargs
        )

    await db.clear_post_media(post_id)
    for idx, item in enumerate(album_media):
        if not item.get('file_id'):
            continue
        await db.add_post_media(
            post_id=post_id,
            media_type=item.get('media_type', 'photo'),
            file_id=item['file_id'],
            position=idx,
            has_spoiler=item.get('has_spoiler', False) or has_spoiler
        )

    try:
        scheduler_service.add_job(post_id, channel_id, schedule_dt)
    except Exception as exc:  # noqa: BLE001 - surface scheduler failures
        logger.error("Could not schedule post %s: %s", post_id, exc, exc_info=True)
        await message.answer(
            "❌ <b>Пост сохранён, но не удалось создать задачу планировщика.</b>\n"
            "Попробуйте ещё раз или перезапустите бота.",
            reply_markup=get_main_menu_keyboard()
        )
        return

    await delete_preview_messages(message.bot, message.chat.id, data)
    await state.clear()

    success_text = (
        f"✅ <b>Пост успешно запланирован!</b>\n\n"
        f"<b>Канал:</b> {escape_html(data.get('channel_title') or 'Канал')}\n"
        f"<b>Время отправки:</b> {schedule_dt.strftime('%d.%m.%Y %H:%M')} (МСК)"
    )
    await message.answer(success_text, reply_markup=get_main_menu_keyboard())


def parse_schedule_time_string(text: str) -> datetime:
    try:
        dt = datetime.strptime(text.strip(), "%d.%m.%Y %H:%M")
    except ValueError:
        raise ValueError("Неверный формат даты. Используйте ДД.ММ.ГГГГ ЧЧ:ММ") from None

    # scheduled_at is stored as Moscow wall-clock time everywhere.
    dt = dt.replace(tzinfo=MOSCOW_TZ)

    if dt <= datetime.now(MOSCOW_TZ):
        raise ValueError("Время публикации должно быть в будущем!")

    return dt


# 10. Edit scheduled post entry point
@router.callback_query(F.data.startswith("sched_edit:"))
async def edit_scheduled_post(callback: CallbackQuery, state: FSMContext, db: Database):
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
    channel_title = channel['title'] if channel else f"ID: {post['channel_id']}"
    
    buttons = []
    if post.get('buttons_json'):
        try:
            buttons = json.loads(post['buttons_json'])
        except Exception:
            pass

    reactions = []
    if post.get('reactions_json'):
        try:
            reactions = json.loads(post['reactions_json'])
        except Exception:
            pass

    album_media = await db.get_post_media(post_id)

    poll_data = None
    if post.get('poll_data_json'):
        try:
            poll_data = json.loads(post['poll_data_json'])
        except Exception:
            pass

    table_matrix = None
    if post.get('table_matrix_json'):
        try:
            table_matrix = json.loads(post['table_matrix_json'])
        except Exception:
            pass

    link_preview_mode = 'default'
    if post.get('link_preview_options_json'):
        try:
            lpo = json.loads(post['link_preview_options_json'])
            if lpo.get('is_disabled'):
                link_preview_mode = 'disabled'
            elif lpo.get('show_above_text'):
                link_preview_mode = 'above'
        except Exception:
            pass

    parse_mode = post.get('parse_mode') or 'HTML'
    if parse_mode not in ('HTML', 'HTML_MANUAL', 'Markdown', 'MarkdownV2'):
        parse_mode = 'HTML'

    await state.clear()
    await state.update_data(
        edit_post_id=post_id,
        channel_id=post['channel_id'],
        channel_title=channel_title or "Канал",
        content_type=post['content_type'],
        media_file_id=post.get('media_file_id'),
        album_media=album_media,
        album_media_manual=bool(album_media),
        album_group_id=None,
        text=post.get('text'),
        html_text=post.get('text'),
        raw_text=post.get('text'),
        buttons=buttons,
        reactions=reactions,
        show_caption_above_media=bool(post.get('show_caption_above_media', 0)),
        has_spoiler=bool(post.get('has_spoiler', 0)),
        parse_mode=parse_mode,
        link_preview_mode=link_preview_mode,
        table_matrix=table_matrix,
        star_count=int(post.get('star_count') or 0),
        poll_data=poll_data
    )
    
    await state.set_state(PostCreator.edit_post)
    
    try:
        await callback.message.delete()
    except Exception:
        pass
        
    await show_preview(callback.message, state)
    await callback.answer()


# GLOBAL REACTION CLICK HANDLER
@router.callback_query(F.data.startswith("vote:"))
async def handle_reaction_vote(callback: CallbackQuery, db: Database, bot: Bot):
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await callback.answer("Некорректная кнопка реакции.", show_alert=True)
        return
    try:
        post_id = int(parts[1])
    except ValueError:
        await callback.answer("Некорректная кнопка реакции.", show_alert=True)
        return
    emoji = parts[2]
    user_id = callback.from_user.id

    post = await db.get_post(post_id)
    if not post:
        await callback.answer("Пост не найден.", show_alert=True)
        return

    # Record/toggle vote in DB
    await db.add_vote(post_id, user_id, emoji)

    # Rebuild keyboard with updated counts
    markup = await build_inline_keyboard(post, db)

    # Edit the channel post reply markup
    try:
        await callback.message.edit_reply_markup(reply_markup=markup)
        await callback.answer("Голос учтен!")
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            await callback.answer("Голос учтен!")
        else:
            logger.error("Failed to update reaction button counts: %s", e)
            await callback.answer(
                friendly_telegram_error(e, action="edit"),
                show_alert=True
            )
    except Exception as e:  # noqa: BLE001
        logger.error("Error handling reaction vote: %s", e)
        await callback.answer("Произошла ошибка.", show_alert=True)


# Text formatting toggle handler
@router.callback_query(PostCreator.edit_post, F.data == "post_toggle_markup")
async def post_toggle_markup_mode(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    current = data.get('parse_mode') or 'HTML'
    modes = ['HTML', 'HTML_MANUAL', 'Markdown', 'MarkdownV2']
    if current not in modes:
        current = 'HTML'
    next_index = (modes.index(current) + 1) % len(modes)
    next_mode = modes[next_index]
    
    await state.update_data(parse_mode=next_mode)
    
    mode_names = {
        'HTML': 'Авто Telegram (использует форматирование вашего приложения)',
        'HTML_MANUAL': 'Вручную HTML (для ввода тегов <b>, <i>, <a> и т.д.)',
        'Markdown': 'Markdown (для ввода *bold*, _italic_ и т.д.)',
        'MarkdownV2': 'MarkdownV2 (для продвинутого Markdown)'
    }
    await callback.answer(f"Режим изменен на: {mode_names[next_mode]}", show_alert=True)
    await show_preview(callback.message, state)
