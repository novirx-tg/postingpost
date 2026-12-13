"""Last-resort handlers for stale callbacks and unknown commands."""

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message

from handlers.start import get_main_menu_keyboard

router = Router(name="fallback")


@router.callback_query()
async def stale_callback(callback: CallbackQuery):
    await callback.answer(
        "Сессия устарела. Начните заново через «✍️ Создать пост».",
        show_alert=True,
    )


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message):
    await message.answer(
        "Неизвестная команда. Используйте меню ниже 👇",
        reply_markup=get_main_menu_keyboard(),
    )
