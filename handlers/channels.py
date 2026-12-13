from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message, ReplyKeyboardMarkup, KeyboardButton,
    KeyboardButtonRequestChat, ChatAdministratorRights,
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
)

from database import Database
from handlers.common import escape_html, reset_creation_state
from handlers.start import get_main_menu_keyboard

router = Router(name="channels")


def make_channel_admin_rights(**overrides) -> ChatAdministratorRights:
    """
    Dynamically constructs ChatAdministratorRights guaranteeing all required fields
    (such as can_send_welcome_messages, can_post_stories, can_manage_topics, etc.)
    are satisfied across any version of aiogram / Telegram Bot API.
    """
    data = {}
    if hasattr(ChatAdministratorRights, "model_fields"):
        data = {field_name: False for field_name in ChatAdministratorRights.model_fields}
    elif hasattr(ChatAdministratorRights, "__fields__"):
        data = {field_name: False for field_name in ChatAdministratorRights.__fields__}

    data.update({
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_post_messages": True,
        "can_edit_messages": True,
        "can_delete_messages": True,
    })
    for key, value in overrides.items():
        data[key] = value

    return ChatAdministratorRights(**data)


def get_channels_keyboard() -> ReplyKeyboardMarkup:
    # Button to request a channel chat
    btn = KeyboardButton(
        text="➕ Добавить новый канал",
        request_chat=KeyboardButtonRequestChat(
            request_id=1001,
            chat_is_channel=True,
            user_administrator_rights=make_channel_admin_rights(),
            bot_administrator_rights=make_channel_admin_rights(),
            bot_is_member=True,
            request_title=True,
            request_username=True
        )
    )
    back_btn = KeyboardButton(text="🔙 Назад в меню")
    return ReplyKeyboardMarkup(keyboard=[[btn], [back_btn]], resize_keyboard=True)


async def _safe_edit(message: Message, text: str, **kwargs) -> None:
    try:
        await message.edit_text(text, **kwargs)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def _channels_inline_markup(channels: list) -> InlineKeyboardMarkup:
    keyboard_rows = []
    for chan in channels:
        title = chan['title'] or "Без названия"
        username = chan['username']
        display_name = f"{title} (@{username})" if username else title
        keyboard_rows.append([
            InlineKeyboardButton(
                text=display_name[:64],
                callback_data=f"chan_view:{chan['channel_id']}"
            )
        ])
    keyboard_rows.append([InlineKeyboardButton(text="➕ Подключить ещё канал", callback_data="chan_add_prompt")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


@router.message(F.text == "📢 Мои каналы")
async def show_channels_list(message: Message, state: FSMContext, db: Database):
    await reset_creation_state(message.bot, message.chat.id, state, db)
    user_id = message.from_user.id
    channels = await db.get_channels_by_user(user_id)

    # Always update reply keyboard when entering channels section
    await message.answer("📢 Управление каналами:", reply_markup=get_channels_keyboard())

    if not channels:
        text = (
            "📢 <b>У вас пока нет подключенных каналов.</b>\n\n"
            "Чтобы добавить канал, нажмите на кнопку <b>«➕ Добавить новый канал»</b> на клавиатуре ниже. "
            "Вам будет предложено выбрать канал, в котором вы являетесь администратором, "
            "и добавить туда нашего бота с правами на публикацию постов."
        )
        await message.answer(text)
        return

    text = "📢 <b>Ваши подключенные каналы:</b>\n\nВыберите канал для управления:"
    await message.answer(text, reply_markup=_channels_inline_markup(channels))


@router.message(F.chat_shared)
async def handle_chat_shared(message: Message, bot: Bot, db: Database):
    chat_shared = message.chat_shared
    if not chat_shared or chat_shared.request_id != 1001:
        return

    channel_id = chat_shared.chat_id
    user_id = message.from_user.id

    try:
        # Save the user first: channels/posts have a foreign key to users.
        await db.add_user(
            user_id,
            message.from_user.username or "",
            message.from_user.first_name or "",
        )

        # Check bot's status and permissions in the channel
        member = await bot.get_chat_member(channel_id, bot.id)
        if member.status not in ('administrator', 'creator'):
            await message.answer(
                "❌ <b>Ошибка:</b> Бот не является администратором в выбранном канале.\n"
                "Пожалуйста, добавьте бота в канал как администратора с правом отправки сообщений."
            )
            return

        if member.status == 'administrator' and not getattr(member, 'can_post_messages', False):
            await message.answer(
                "❌ <b>Ошибка:</b> У бота нет разрешения на публикацию сообщений в канале.\n"
                "Пожалуйста, дайте боту право «Публикация сообщений» (Post Messages)."
            )
            return

        # Get up-to-date channel info
        chat = await bot.get_chat(channel_id)
        title = chat.title or "Канал"
        username = chat.username or ""
        await db.add_channel(channel_id, title, username, user_id)

        await message.answer(
            f"✅ <b>Канал успешно подключен!</b>\n\n"
            f"<b>Название:</b> {escape_html(title)}\n"
            f"<b>ID:</b> <code>{channel_id}</code>\n"
            f"<b>Ссылка:</b> " + (f"@{escape_html(username)}" if username else "Приватный канал") + "\n\n"
            "Теперь вы можете создавать посты для этого канала!",
            reply_markup=get_channels_keyboard()
        )

    except Exception as e:  # noqa: BLE001 - show a useful message to the user
        await message.answer(
            "❌ <b>Не удалось проверить права бота в канале.</b>\n"
            f"Убедитесь, что бот добавлен в канал в качестве администратора с правами публикации.\n\n"
            f"<b>Детали:</b> <code>{escape_html(e)[:400]}</code>"
        )


@router.callback_query(F.data.startswith("chan_view:"))
async def view_channel_details(callback: CallbackQuery, db: Database, bot: Bot):
    try:
        channel_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id

    # Verify user has access to this channel in our DB
    user_channels = await db.get_channels_by_user(user_id)
    channel = next((c for c in user_channels if c['channel_id'] == channel_id), None)

    if not channel:
        await callback.answer("Канал не найден или у вас нет прав.", show_alert=True)
        return

    # Query current details
    try:
        chat = await bot.get_chat(channel_id)
        title = chat.title or channel['title'] or "Канал"
        username = chat.username or channel['username'] or ""
    except Exception:
        title = channel['title'] or "Канал"
        username = channel['username'] or ""

    text = (
        f"📢 <b>Информация о канале:</b>\n\n"
        f"<b>Название:</b> {escape_html(title)}\n"
        f"<b>ID:</b> <code>{channel_id}</code>\n"
        f"<b>Ссылка:</b> " + (f"@{escape_html(username)}" if username else "Приватный канал") + "\n"
    )

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑️ Удалить канал из бота", callback_data=f"chan_del:{channel_id}")],
        [InlineKeyboardButton(text="🔙 Назад к списку", callback_data="chan_list")]
    ])

    await _safe_edit(callback.message, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data == "chan_list")
async def back_to_channels_list(callback: CallbackQuery, db: Database):
    user_id = callback.from_user.id
    channels = await db.get_channels_by_user(user_id)

    if not channels:
        text = "📢 <b>У вас пока нет подключенных каналов.</b>"
        markup = None
    else:
        text = "📢 <b>Ваши подключенные каналы:</b>\n\nВыберите канал для управления:"
        markup = _channels_inline_markup(channels)

    await _safe_edit(callback.message, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.startswith("chan_del:"))
async def delete_channel(callback: CallbackQuery, db: Database):
    try:
        channel_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    user_id = callback.from_user.id
    await db.remove_channel(channel_id, user_id)
    await callback.answer("Канал удален из вашего списка.", show_alert=True)

    # Refresh list
    channels = await db.get_channels_by_user(user_id)
    if not channels:
        await _safe_edit(
            callback.message,
            "📢 <b>У вас пока нет подключенных каналов.</b>",
            reply_markup=None
        )
    else:
        text = "📢 <b>Ваши подключенные каналы:</b>\n\nВыберите канал для управления:"
        await _safe_edit(callback.message, text, reply_markup=_channels_inline_markup(channels))


@router.callback_query(F.data == "chan_add_prompt")
async def channel_add_prompt(callback: CallbackQuery):
    await callback.message.answer(
        "Чтобы подключить новый канал, нажмите на кнопку <b>«➕ Добавить новый канал»</b> на клавиатуре внизу 👇",
        reply_markup=get_channels_keyboard()
    )
    await callback.answer()


@router.message(F.text == "🔙 Назад в меню")
async def back_to_menu(message: Message, state: FSMContext, db: Database):
    await reset_creation_state(message.bot, message.chat.id, state, db)
    await message.answer("Вы вернулись в главное меню.", reply_markup=get_main_menu_keyboard())
