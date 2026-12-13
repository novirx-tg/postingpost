from __future__ import annotations

import html
import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram import Bot

from config import MOSCOW_TZ
from database import Database
from services.post_service import send_post

logger = logging.getLogger(__name__)


def parse_scheduled_at(value: str) -> datetime:
    """Parse a value from posts.scheduled_at and return an aware Moscow datetime."""
    text = str(value or "").strip()
    dt: datetime
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        dt = datetime.fromisoformat(text)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MOSCOW_TZ)
    else:
        dt = dt.astimezone(MOSCOW_TZ)
    return dt


class SchedulerService:
    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self.scheduler = AsyncIOScheduler(timezone=MOSCOW_TZ)

    async def start(self):
        if not self.scheduler.running:
            self.scheduler.start()
            logger.info("Scheduler started (timezone=%s).", MOSCOW_TZ)
        await self._load_pending_jobs()

    def shutdown(self):
        if self.scheduler.running:
            try:
                self.scheduler.shutdown(wait=False)
                logger.info("Scheduler stopped.")
            except Exception as exc:  # noqa: BLE001 - shutdown should never crash
                logger.warning("Scheduler shutdown failed: %s", exc)

    async def _load_pending_jobs(self):
        # Fetch all scheduled posts
        scheduled_posts = await self.db.get_posts_by_status('scheduled')
        logger.info("Loading scheduled posts. Found: %s", len(scheduled_posts))
        now = datetime.now(MOSCOW_TZ)
        for post in scheduled_posts:
            post_id = post['post_id']
            sched_time_str = post.get('scheduled_at')
            if not sched_time_str:
                logger.warning("Post %s is scheduled but has no scheduled_at value.", post_id)
                continue
            try:
                sched_time = parse_scheduled_at(sched_time_str)
            except (ValueError, TypeError) as exc:
                logger.error("Cannot parse scheduled time %r for post %s: %s", sched_time_str, post_id, exc)
                continue

            if sched_time <= now:
                # If time passed while bot was offline, post now.
                logger.info(
                    "Scheduled time for post %s already passed (%s). Posting now.",
                    post_id, sched_time_str
                )
                await self._run_job(post_id, post['channel_id'])
            else:
                self.add_job(post_id, post['channel_id'], sched_time)

    def add_job(self, post_id: int, channel_id: int, run_date: datetime):
        job_id = f"post_{post_id}"
        if run_date.tzinfo is None:
            run_date = run_date.replace(tzinfo=MOSCOW_TZ)

        self.scheduler.add_job(
            self._run_job,
            trigger='date',
            run_date=run_date,
            args=[post_id, channel_id],
            id=job_id,
            name=f"Publish post {post_id}",
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
            replace_existing=True,
        )
        logger.info("Scheduled job %s for %s", job_id, run_date.isoformat())

    def remove_job(self, post_id: int):
        job_id = f"post_{post_id}"
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
            logger.info("Removed job %s", job_id)

    async def _run_job(self, post_id: int, channel_id: int):
        logger.info("Executing scheduled post %s", post_id)
        ok, error = await send_post(self.bot, self.db, post_id, channel_id)
        if ok:
            logger.info("Scheduled post %s published successfully.", post_id)
        else:
            logger.error("Scheduled post %s failed: %s", post_id, error)
        await self._notify_owner(post_id, channel_id, ok, error)

    async def _notify_owner(self, post_id: int, channel_id: int, ok: bool,
                            error: str | None) -> None:
        """Send a short delivery report to the user who created the post."""
        try:
            post = await self.db.get_post(post_id)
            if not post:
                return
            user_id = post.get('user_id')
            if not user_id:
                return
            channel = await self.db.get_channel(channel_id)
            channel_title = (channel or {}).get('title') or f"ID {channel_id}"

            if ok:
                text = (
                    f"✅ <b>Запланированный пост опубликован</b>\n"
                    f"<b>Канал:</b> {html.escape(str(channel_title), quote=False)}"
                )
            else:
                safe_error = html.escape(str(error or "неизвестная ошибка"), quote=False)[:500]
                text = (
                    f"❌ <b>Не удалось опубликовать запланированный пост</b>\n"
                    f"<b>Канал:</b> {html.escape(str(channel_title), quote=False)}\n\n"
                    f"<b>Причина:</b> <code>{safe_error}</code>"
                )

            await self.bot.send_message(int(user_id), text, parse_mode="HTML")
        except Exception as exc:  # noqa: BLE001 - notifications are best effort
            logger.warning("Could not notify owner about post %s: %s", post_id, exc)
