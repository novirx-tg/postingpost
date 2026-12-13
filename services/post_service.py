from __future__ import annotations

import json
import logging
from typing import Optional

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    InputMediaPhoto, InputMediaVideo, InputMediaAudio, InputMediaDocument,
    CopyTextButton, LinkPreviewOptions
)
from database import Database

logger = logging.getLogger(__name__)

MAX_ALBUM_ITEMS = 10
MAX_BUTTONS = 100
BUTTON_STYLES = {"primary", "success", "danger"}
ALBUM_MEDIA_TYPES = {"photo", "video", "document", "audio"}
SINGLE_MEDIA_TYPES = {"photo", "video", "animation", "document", "audio", "voice", "video_note", "sticker"}


async def build_inline_keyboard(post: dict, db: Database) -> Optional[InlineKeyboardMarkup]:
    """
    Builds the inline keyboard for a post combining URL buttons, CopyText buttons,
    and reaction/voting buttons asynchronously.
    """
    keyboard_rows = []
    total_buttons = 0

    # 1. Add URL and CopyText buttons if present
    if post.get('buttons_json'):
        try:
            buttons_structure = json.loads(post['buttons_json'])
            if isinstance(buttons_structure, list):
                for row in buttons_structure:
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
                            kwargs['url'] = str(btn['url']).strip()
                        elif btn.get('copy_text'):
                            copy_text = str(btn['copy_text']).strip()
                            if not copy_text:
                                continue
                            kwargs['copy_text'] = CopyTextButton(text=copy_text[:256])
                        elif btn.get('callback_data'):
                            kwargs['callback_data'] = str(btn['callback_data'])[:64]
                        else:
                            continue

                        style = str(btn.get('style') or '').lower()
                        if style in BUTTON_STYLES:
                            kwargs['style'] = style

                        try:
                            button_row.append(InlineKeyboardButton(**kwargs))
                        except Exception as exc:  # noqa: BLE001 - skip malformed buttons
                            logger.warning("Skipping invalid button %r: %s", btn, exc)

                    if button_row:
                        keyboard_rows.append(button_row)
                        total_buttons += len(button_row)
                        if total_buttons >= MAX_BUTTONS:
                            break
        except Exception as e:
            logger.error("Error parsing buttons JSON for post %s: %s", post.get('post_id'), e)

    # 2. Add reaction buttons if present
    if post.get('reactions_json'):
        try:
            reactions = json.loads(post['reactions_json'])
            if isinstance(reactions, list):
                post_id = post['post_id']
                counts = await db.get_post_reactions_count(post_id)

                reaction_row = []
                for emoji in reactions[:8]:
                    emoji = str(emoji).strip()
                    if not emoji:
                        continue
                    callback_data = f"vote:{post_id}:{emoji}"
                    if len(callback_data.encode("utf-8")) > 64:
                        logger.warning("Skipping too long reaction callback for post %s", post_id)
                        continue
                    cnt = counts.get(emoji, 0)
                    btn_text = f"{emoji} {cnt}" if cnt > 0 else emoji
                    reaction_row.append(InlineKeyboardButton(
                        text=btn_text[:64],
                        callback_data=callback_data
                    ))
                if reaction_row:
                    keyboard_rows.append(reaction_row)
        except Exception as e:
            logger.error("Error parsing reactions JSON for post %s: %s", post.get('post_id'), e)

    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows) if keyboard_rows else None


async def _mark_posted(db: Database, post_id: int, channel_id: int, message_id: int,
                       message_kind: str = 'content') -> None:
    await db.add_sent_post(channel_id, message_id, post_id, message_kind=message_kind)
    await db.update_post(post_id, status='posted')


def _album_to_input_media(album_media: list, text: Optional[str], parse_mode: str,
                          show_caption_above_media: bool, has_spoiler: bool,
                          limit: int = MAX_ALBUM_ITEMS) -> list:
    media_list = []
    for idx, item in enumerate(album_media[:limit]):
        m_type = item.get('media_type', 'photo')
        f_id = item.get('file_id')
        if not f_id or m_type not in ALBUM_MEDIA_TYPES:
            raise ValueError(f"Неподдерживаемый элемент альбома: {m_type}")

        item_spoiler = bool(item.get('has_spoiler', 0)) or has_spoiler
        # Caption is attached to the first item
        caption = text if idx == 0 else None
        m_parse_mode = parse_mode if idx == 0 else None
        m_show_above = show_caption_above_media if idx == 0 else None

        if m_type == 'photo':
            media_list.append(InputMediaPhoto(
                media=f_id,
                caption=caption,
                parse_mode=m_parse_mode,
                show_caption_above_media=m_show_above,
                has_spoiler=item_spoiler
            ))
        elif m_type == 'video':
            media_list.append(InputMediaVideo(
                media=f_id,
                caption=caption,
                parse_mode=m_parse_mode,
                show_caption_above_media=m_show_above,
                has_spoiler=item_spoiler
            ))
        elif m_type == 'document':
            media_list.append(InputMediaDocument(
                media=f_id,
                caption=caption,
                parse_mode=m_parse_mode
            ))
        elif m_type == 'audio':
            media_list.append(InputMediaAudio(
                media=f_id,
                caption=caption,
                parse_mode=m_parse_mode
            ))
    return media_list


async def send_post(bot: Bot, db: Database, post_id: int, channel_id: int) -> tuple[bool, Optional[str]]:
    """
    Sends the post to the specified channel.
    Supports single media, media groups (albums), link previews, paid media and polls.

    Returns ``(True, None)`` on success or ``(False, error_text)`` on failure.
    """
    post = await db.get_post(post_id)
    if not post:
        logger.error("Post %s not found in database.", post_id)
        return False, "Пост не найден в базе данных."

    try:
        reply_markup = await build_inline_keyboard(post, db)
        content_type = (post.get('content_type') or 'text').strip()
        text = post.get('text') or None
        if text is not None and not text.strip():
            text = None
        media_id = post.get('media_file_id')
        parse_mode = post.get('parse_mode') or "HTML"
        if parse_mode not in ("HTML", "Markdown", "MarkdownV2"):
            parse_mode = "HTML"
        show_caption_above_media = bool(post.get('show_caption_above_media', 0))
        has_spoiler = bool(post.get('has_spoiler', 0))

        # Link preview options for text messages
        link_preview_options = None
        if post.get('link_preview_options_json'):
            try:
                lpo_data = json.loads(post['link_preview_options_json'])
                if isinstance(lpo_data, dict):
                    link_preview_options = LinkPreviewOptions(**lpo_data)
            except Exception as e:
                logger.warning("Error parsing link_preview_options_json: %s", e)

        album_media = await db.get_post_media(post_id)

        # An album with a single item is just a normal single media post.
        if content_type == 'media_group' and len(album_media) == 1:
            item = album_media[0]
            media_id = item.get('file_id')
            content_type = item.get('media_type') if item.get('media_type') in ('photo', 'video') else 'document'
            album_media = []
        elif content_type == 'media_group' and not album_media:
            # Legacy/broken album without items: fall back to its media or text.
            if media_id:
                content_type = 'photo'
            elif text:
                content_type = 'text'
            else:
                return False, "Альбом пуст — добавьте фото или видео."

        if album_media and len(album_media) > MAX_ALBUM_ITEMS:
            return False, f"В альбоме {len(album_media)} элементов, а Telegram принимает не более {MAX_ALBUM_ITEMS}."

        # Paid Media (Telegram Stars) check. Must run before the regular media
        # branches so paid albums are sent via send_paid_media.
        star_count = int(post.get('star_count') or 0)
        if star_count > 0:
            if star_count > 2500:
                return False, "Стоимость платного контента не может превышать 2500 Stars."
            if not (album_media or media_id):
                return False, "Для платного контента нужно прикрепить фото или видео."

            from aiogram.types import InputPaidMediaPhoto, InputPaidMediaVideo
            paid_items = []
            if album_media:
                if any(item.get('media_type') not in ('photo', 'video') for item in album_media):
                    return False, "Платный контент поддерживает только фото и видео."
                for item in album_media:
                    if item.get('media_type') == 'video':
                        paid_items.append(InputPaidMediaVideo(media=item['file_id']))
                    else:
                        paid_items.append(InputPaidMediaPhoto(media=item['file_id']))
            else:
                if content_type == 'video':
                    paid_items.append(InputPaidMediaVideo(media=media_id))
                elif content_type == 'photo':
                    paid_items.append(InputPaidMediaPhoto(media=media_id))
                else:
                    return False, "Платный контент поддерживает только фото и видео."

            message = await bot.send_paid_media(
                chat_id=channel_id,
                star_count=star_count,
                media=paid_items,
                caption=text,
                parse_mode=parse_mode,
                show_caption_above_media=show_caption_above_media,
                reply_markup=reply_markup
            )
            if message:
                await _mark_posted(db, post_id, channel_id, message.message_id)
                return True, None
            return False, "Telegram не подтвердил отправку платного контента."

        # Regular media group (album)
        if content_type == 'media_group' or len(album_media) > 1:
            media_list = _album_to_input_media(
                album_media, text, parse_mode, show_caption_above_media, has_spoiler
            )
            if not media_list:
                return False, "Не удалось собрать альбом: нет подходящих медиафайлов."

            sent_group = await bot.send_media_group(chat_id=channel_id, media=media_list)
            if sent_group:
                first_msg = sent_group[0]
                await db.add_sent_post(channel_id, first_msg.message_id, post_id, message_kind='content')

                # Media groups don't accept reply_markup on send, but the
                # keyboard can be attached to the first message afterwards.
                if reply_markup:
                    try:
                        await bot.edit_message_reply_markup(
                            chat_id=channel_id,
                            message_id=first_msg.message_id,
                            reply_markup=reply_markup
                        )
                    except Exception as exc:  # noqa: BLE001 - fallback below
                        logger.warning("Could not attach keyboard to album %s: %s", post_id, exc)
                        btn_msg = await bot.send_message(
                            chat_id=channel_id,
                            text="🔗",
                            reply_markup=reply_markup
                        )
                        await db.add_sent_post(
                            channel_id, btn_msg.message_id, post_id, message_kind='keyboard'
                        )

                await db.update_post(post_id, status='posted')
                return True, None
            return False, "Telegram не подтвердил отправку альбома."

        message = None

        # Native Polls & Quizzes (Bot API)
        if content_type == 'poll':
            if post.get('poll_data_json'):
                pdata = json.loads(post['poll_data_json'])
                message = await bot.send_poll(
                    chat_id=channel_id,
                    question=pdata['question'],
                    options=pdata['options'],
                    is_anonymous=pdata.get('is_anonymous', True),
                    type=pdata.get('type', 'regular'),
                    allows_multiple_answers=pdata.get('allows_multiple_answers', False),
                    allows_revoting=pdata.get('allows_revoting', True),
                    shuffle_options=pdata.get('shuffle_options', False),
                    description=pdata.get('description'),
                    reply_markup=reply_markup
                )
            elif text:
                # Legacy poll preview text without poll data
                content_type = 'text'
            else:
                return False, "Данные опроса не найдены."

        if content_type == 'text':
            if not text:
                return False, "Добавьте текст поста — Telegram не принимает пустые сообщения."
            kwargs = {
                "chat_id": channel_id,
                "text": text,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup
            }
            if link_preview_options is not None:
                kwargs["link_preview_options"] = link_preview_options
            message = await bot.send_message(**kwargs)

        elif content_type == 'photo':
            if not media_id:
                return False, "Не найден файл фото. Отправьте медиа заново."
            message = await bot.send_photo(
                chat_id=channel_id,
                photo=media_id,
                caption=text,
                parse_mode=parse_mode,
                show_caption_above_media=show_caption_above_media,
                has_spoiler=has_spoiler,
                reply_markup=reply_markup
            )
        elif content_type == 'video':
            if not media_id:
                return False, "Не найден файл видео. Отправьте медиа заново."
            message = await bot.send_video(
                chat_id=channel_id,
                video=media_id,
                caption=text,
                parse_mode=parse_mode,
                show_caption_above_media=show_caption_above_media,
                has_spoiler=has_spoiler,
                reply_markup=reply_markup
            )
        elif content_type == 'animation':
            if not media_id:
                return False, "Не найден файл анимации. Отправьте медиа заново."
            message = await bot.send_animation(
                chat_id=channel_id,
                animation=media_id,
                caption=text,
                parse_mode=parse_mode,
                show_caption_above_media=show_caption_above_media,
                has_spoiler=has_spoiler,
                reply_markup=reply_markup
            )
        elif content_type == 'document':
            if not media_id:
                return False, "Не найден файл документа. Отправьте медиа заново."
            message = await bot.send_document(
                chat_id=channel_id,
                document=media_id,
                caption=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
        elif content_type == 'audio':
            if not media_id:
                return False, "Не найден аудиофайл. Отправьте медиа заново."
            message = await bot.send_audio(
                chat_id=channel_id,
                audio=media_id,
                caption=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
        elif content_type == 'voice':
            if not media_id:
                return False, "Не найден голосовой файл. Отправьте медиа заново."
            message = await bot.send_voice(
                chat_id=channel_id,
                voice=media_id,
                caption=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
        elif content_type == 'video_note':
            if not media_id:
                return False, "Не найден видео-кружок. Отправьте медиа заново."
            message = await bot.send_video_note(
                chat_id=channel_id,
                video_note=media_id,
                reply_markup=reply_markup
            )
            if text and message:
                text_msg = await bot.send_message(
                    chat_id=channel_id,
                    text=text,
                    parse_mode=parse_mode
                )
                await db.add_sent_post(channel_id, text_msg.message_id, post_id, message_kind='text')
        elif content_type == 'sticker':
            if not media_id:
                return False, "Не найден стикер. Отправьте медиа заново."
            message = await bot.send_sticker(
                chat_id=channel_id,
                sticker=media_id,
                reply_markup=reply_markup
            )
            if text and message:
                text_msg = await bot.send_message(
                    chat_id=channel_id,
                    text=text,
                    parse_mode=parse_mode
                )
                await db.add_sent_post(channel_id, text_msg.message_id, post_id, message_kind='text')
        elif content_type != 'poll':
            logger.error("Unsupported content type: %s", content_type)
            return False, f"Неподдерживаемый тип контента: {content_type}"

        if message:
            await _mark_posted(db, post_id, channel_id, message.message_id)
            return True, None

        return False, "Telegram не подтвердил отправку сообщения."

    except Exception as e:
        logger.error("Failed to send post %s to channel %s: %s", post_id, channel_id, e, exc_info=True)
        try:
            await db.update_post(post_id, status='failed')
        except Exception as db_error:  # noqa: BLE001 - do not mask the original error
            logger.error("Could not mark post %s as failed: %s", post_id, db_error)
        return False, str(e)
