import json
import logging
from typing import Any, Dict, List, Optional

import aiosqlite

logger = logging.getLogger(__name__)


class Database:
    ALLOWED_POST_COLUMNS = {
        'user_id', 'channel_id', 'content_type', 'text', 'media_file_id',
        'buttons_json', 'reactions_json', 'message_effect_id', 'parse_mode',
        'status', 'scheduled_at', 'table_matrix_json', 'from_chat_id',
        'source_message_id', 'show_caption_above_media', 'has_spoiler',
        'link_preview_options_json', 'star_count', 'poll_data_json'
    }

    def __init__(self, db_path: str = "posting_bot.db"):
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> aiosqlite.Connection:
        """
        Creates or returns the active persistent asynchronous SQLite connection.
        Enables WAL mode, foreign keys cascade, and busy timeout.
        """
        if self._conn is None:
            self._conn = await aiosqlite.connect(self.db_path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA foreign_keys = ON;")
            await self._conn.execute("PRAGMA journal_mode = WAL;")
            await self._conn.execute("PRAGMA synchronous = NORMAL;")
            await self._conn.execute("PRAGMA busy_timeout = 5000;")
            await self._conn.commit()
            logger.info("Persistent aiosqlite connection established (WAL mode, foreign keys ON).")
        return self._conn

    async def get_connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            return await self.connect()
        return self._conn

    async def close(self):
        """Checkpoint WAL and safely close the persistent database connection."""
        if self._conn is not None:
            try:
                await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                await self._conn.commit()
            except Exception as exc:  # noqa: BLE001 - shutdown should never crash
                logger.warning("WAL checkpoint failed during shutdown: %s", exc)
            await self._conn.close()
            self._conn = None
            logger.info("aiosqlite connection closed.")

    async def init_db(self):
        """
        Runs versioned database migrations in sequence to ensure schema integrity.
        """
        from migrations import migrate
        await migrate(self.db_path)

    # ------------------- Users -------------------
    async def ensure_user(self, user_id: int, username: Optional[str] = None,
                          first_name: Optional[str] = None) -> None:
        """Make sure a users row exists (posts/channels have foreign keys to it)."""
        conn = await self.get_connection()
        await conn.execute(
            """
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name)
            """,
            (user_id, username, first_name),
        )
        await conn.commit()

    async def add_user(self, user_id: int, username: str, first_name: str):
        conn = await self.get_connection()
        await conn.execute("""
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
        """, (user_id, username or "", first_name or ""))
        await conn.commit()

    # ------------------- Channels -------------------
    async def add_channel(self, channel_id: int, title: str, username: str, user_id: int):
        conn = await self.get_connection()
        await self.ensure_user(user_id)
        try:
            # Add or refresh the channel itself
            await conn.execute("""
                INSERT INTO channels (channel_id, title, username)
                VALUES (?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    title = excluded.title,
                    username = excluded.username
            """, (channel_id, title or "", username or ""))

            # Link the channel to the user
            await conn.execute("""
                INSERT OR IGNORE INTO user_channels (user_id, channel_id)
                VALUES (?, ?)
            """, (user_id, channel_id))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    async def remove_channel(self, channel_id: int, user_id: int):
        conn = await self.get_connection()
        await conn.execute("""
            DELETE FROM user_channels
            WHERE user_id = ? AND channel_id = ?
        """, (user_id, channel_id))
        await conn.commit()

    async def get_channels_by_user(self, user_id: int) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("""
            SELECT c.channel_id, c.title, c.username
            FROM channels c
            JOIN user_channels uc ON c.channel_id = uc.channel_id
            WHERE uc.user_id = ?
            ORDER BY c.created_at DESC
        """, (user_id,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_channel(self, channel_id: int) -> Optional[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute(
            "SELECT channel_id, title, username FROM channels WHERE channel_id = ?",
            (channel_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    # ------------------- Posts -------------------
    async def create_post(self, user_id: int, channel_id: int, content_type: str = 'text',
                          text: Optional[str] = None, media_file_id: Optional[str] = None,
                          buttons_json: Optional[str] = None, reactions_json: Optional[str] = None,
                          status: str = 'draft', scheduled_at: Optional[str] = None,
                          message_effect_id: Optional[str] = None, parse_mode: str = 'HTML',
                          table_matrix_json: Optional[str] = None, from_chat_id: Optional[int] = None,
                          source_message_id: Optional[int] = None,
                          show_caption_above_media: bool = False,
                          has_spoiler: bool = False,
                          link_preview_options_json: Optional[str] = None,
                          star_count: int = 0,
                          poll_data_json: Optional[str] = None) -> int:
        conn = await self.get_connection()
        await self.ensure_user(user_id)
        try:
            async with conn.execute("""
                INSERT INTO posts (
                    user_id, channel_id, content_type, text, media_file_id,
                    buttons_json, reactions_json, message_effect_id, parse_mode,
                    status, scheduled_at, table_matrix_json, from_chat_id, source_message_id,
                    show_caption_above_media, has_spoiler, link_preview_options_json,
                    star_count, poll_data_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id, channel_id, content_type, text, media_file_id,
                buttons_json, reactions_json, message_effect_id, parse_mode,
                status, scheduled_at, table_matrix_json, from_chat_id, source_message_id,
                1 if show_caption_above_media else 0,
                1 if has_spoiler else 0,
                link_preview_options_json,
                int(star_count or 0),
                poll_data_json
            )) as cursor:
                post_id = cursor.lastrowid
                await conn.commit()
                return post_id
        except Exception:
            await conn.rollback()
            raise

    async def update_post(self, post_id: int, **kwargs):
        if not kwargs:
            return
        fields = []
        values = []
        for key, val in kwargs.items():
            if key not in self.ALLOWED_POST_COLUMNS:
                raise ValueError(f"Недопустимое имя столбца: {key}")
            # Convert booleans to int for sqlite
            if isinstance(val, bool):
                val = 1 if val else 0
            fields.append(f"{key} = ?")
            values.append(val)
        values.append(post_id)

        conn = await self.get_connection()
        query = f"UPDATE posts SET {', '.join(fields)} WHERE post_id = ?"
        try:
            await conn.execute(query, tuple(values))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    async def get_post(self, post_id: int) -> Optional[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("SELECT * FROM posts WHERE post_id = ?", (post_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def delete_post(self, post_id: int):
        conn = await self.get_connection()
        await conn.execute("DELETE FROM posts WHERE post_id = ?", (post_id,))
        await conn.commit()

    async def get_posts_by_status(self, status: str) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("SELECT * FROM posts WHERE status = ?", (status,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_scheduled_posts_by_user(self, user_id: int) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("""
            SELECT p.*, c.title as channel_title
            FROM posts p
            JOIN channels c ON p.channel_id = c.channel_id
            WHERE p.user_id = ? AND p.status = 'scheduled'
            ORDER BY p.scheduled_at ASC
        """, (user_id,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_history_posts(self, user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        limit = max(1, min(int(limit or 10), 100))
        async with conn.execute("""
            SELECT p.*, c.title as channel_title
            FROM posts p
            JOIN channels c ON p.channel_id = c.channel_id
            WHERE p.user_id = ? AND p.status = 'posted'
            ORDER BY p.created_at DESC, p.post_id DESC
            LIMIT ?
        """, (user_id, limit)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # ------------------- Media Groups (Albums) -------------------
    async def add_post_media(self, post_id: int, media_type: str, file_id: str,
                             position: int = 0, has_spoiler: bool = False) -> int:
        conn = await self.get_connection()
        async with conn.execute("""
            INSERT INTO post_media (post_id, media_type, file_id, position, has_spoiler)
            VALUES (?, ?, ?, ?, ?)
        """, (post_id, media_type, file_id, position, 1 if has_spoiler else 0)) as cursor:
            media_id = cursor.lastrowid
            await conn.commit()
            return media_id

    async def get_post_media(self, post_id: int) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("""
            SELECT * FROM post_media
            WHERE post_id = ?
            ORDER BY position ASC, media_id ASC
        """, (post_id,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def clear_post_media(self, post_id: int):
        conn = await self.get_connection()
        await conn.execute("DELETE FROM post_media WHERE post_id = ?", (post_id,))
        await conn.commit()

    async def delete_post_media(self, media_id: int):
        conn = await self.get_connection()
        await conn.execute("DELETE FROM post_media WHERE media_id = ?", (media_id,))
        await conn.commit()

    # ------------------- Sent Posts & History -------------------
    async def add_sent_post(self, channel_id: int, message_id: int, post_id: int,
                            message_kind: str = 'content'):
        """Remember a message that belongs to a post.

        ``message_kind`` is one of:
        - ``content``  — the main message (text, media, poll, first album item)
        - ``keyboard`` — a service message that carries inline buttons for an album
        - ``text``     — a separate text message (for stickers/video notes)
        """
        conn = await self.get_connection()
        await conn.execute("""
            INSERT INTO sent_posts (channel_id, message_id, post_id, message_kind)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id, message_id) DO UPDATE SET
                post_id = excluded.post_id,
                message_kind = excluded.message_kind
        """, (channel_id, message_id, post_id, message_kind or 'content'))
        await conn.commit()

    async def get_post_by_sent_msg(self, channel_id: int, message_id: int) -> Optional[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("""
            SELECT p.* FROM posts p
            JOIN sent_posts sp ON p.post_id = sp.post_id
            WHERE sp.channel_id = ? AND sp.message_id = ?
        """, (channel_id, message_id)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_sent_messages_by_post_id(self, post_id: int) -> List[Dict[str, Any]]:
        conn = await self.get_connection()
        async with conn.execute("""
            SELECT channel_id, message_id, COALESCE(message_kind, 'content') AS message_kind
            FROM sent_posts
            WHERE post_id = ?
            ORDER BY message_id ASC
        """, (post_id,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # ------------------- Reactions & Voting -------------------
    async def add_vote(self, post_id: int, user_id: int, reaction: str) -> dict:
        """
        Adds, updates, or removes user's vote for a reaction.
        Returns the updated count of all reactions for this post.
        """
        conn = await self.get_connection()
        try:
            async with conn.execute(
                "SELECT reaction FROM votes WHERE post_id = ? AND user_id = ?",
                (post_id, user_id)
            ) as cursor:
                row = await cursor.fetchone()

            if row:
                existing_reaction = row[0]
                if existing_reaction == reaction:
                    # User clicked the same reaction -> toggle off (remove)
                    await conn.execute(
                        "DELETE FROM votes WHERE post_id = ? AND user_id = ?",
                        (post_id, user_id),
                    )
                else:
                    # User clicked a different reaction -> update
                    await conn.execute(
                        "UPDATE votes SET reaction = ? WHERE post_id = ? AND user_id = ?",
                        (reaction, post_id, user_id),
                    )
            else:
                await conn.execute(
                    "INSERT INTO votes (post_id, user_id, reaction) VALUES (?, ?, ?)",
                    (post_id, user_id, reaction),
                )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        return await self.get_post_reactions_count(post_id)

    async def get_post_reactions_count(self, post_id: int) -> dict:
        conn = await self.get_connection()
        async with conn.execute("SELECT reactions_json FROM posts WHERE post_id = ?", (post_id,)) as cursor:
            row = await cursor.fetchone()

        if not row or not row[0]:
            return {}

        try:
            reactions_list = json.loads(row[0])
        except Exception:
            return {}

        if not isinstance(reactions_list, list):
            return {}

        counts = {r: 0 for r in reactions_list if isinstance(r, str)}

        async with conn.execute("""
            SELECT reaction, COUNT(*) as cnt
            FROM votes
            WHERE post_id = ?
            GROUP BY reaction
        """, (post_id,)) as cursor:
            for r_row in await cursor.fetchall():
                react = r_row[0]
                count = r_row[1]
                if react in counts:
                    counts[react] = count

        return counts
