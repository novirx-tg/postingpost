"""Human-friendly translations for Telegram Bot API errors."""

from __future__ import annotations


def friendly_telegram_error(error: object, action: str = "send") -> str:
    """Return a short Russian explanation for a Telegram API error.

    ``action`` is either ``"send"`` (publish/schedule) or ``"edit"``
    (editing an already published message).
    """
    raw = str(error)
    low = raw.lower()

    if "message is not modified" in low:
        return "Содержимое сообщения не изменилось — новые данные совпадают с текущими."
    if "message_id_invalid" in low or "message to edit not found" in low:
        return (
            "Неверный ID сообщения (MESSAGE_ID_INVALID). Убедитесь, что это сообщение "
            "было отправлено именно этим ботом и не удалено из канала."
        )
    if "message can't be edited" in low or "message cannot be edited" in low:
        return (
            "Сообщение нельзя отредактировать. Убедитесь, что бот является администратором "
            "канала с правом «Редактирование сообщений»."
        )
    if "chat not found" in low or "chat_id is empty" in low:
        return "Канал не найден. Проверьте, что бот добавлен в канал как администратор."
    if "not enough rights" in low or "have no rights" in low or "not enough rights to send" in low:
        return (
            "У бота недостаточно прав в канале. Нужны права на публикацию сообщений "
            "и (для правок) на редактирование сообщений."
        )
    if "message is too long" in low:
        return "Текст слишком длинный: Telegram принимает не более 4096 символов в сообщении."
    if "caption is too long" in low:
        return "Подпись к медиа слишком длинная: максимум 1024 символа."
    if "can't parse entities" in low or "unsupported start tag" in low or "can't find end tag" in low:
        return "Ошибка в разметке текста. Проверьте HTML-теги или смените режим разметки."
    if "wrong file identifier" in low or "file identifier" in low or "wrong remote file" in low:
        return "Telegram не смог найти медиафайл. Отправьте медиа заново."
    if "media_group" in low or "media group" in low:
        return "Альбом отклонён Telegram: в нём должно быть от 2 до 10 фото/видео."
    if "button" in low:
        return "Telegram отклонил одну из кнопок. Проверьте текст и ссылку (URL должен начинаться с http:// или https://)."
    if "poll" in low:
        return "Telegram отклонил опрос. Проверьте вопрос и варианты ответов."
    if "too many requests" in low or "retry after" in low:
        return "Слишком много запросов к Telegram. Подождите немного и попробуйте снова."
    if "bot was blocked" in low or "user is deactivated" in low:
        return "Пользователь заблокировал бота, отправка уведомления невозможна."
    if action == "edit":
        return f"Не удалось обновить сообщение на канале: {raw}"
    return raw
