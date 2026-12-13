import logging
import os
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

logger = logging.getLogger(__name__)

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
DATABASE_PATH = (os.getenv("DATABASE_PATH") or "posting_bot.db").strip()

# The bot always speaks about Moscow time in its UI, so use it as the single
# canonical timezone for scheduling and displaying dates.
try:
    MOSCOW_TZ = ZoneInfo("Europe/Moscow")
except Exception:  # pragma: no cover - only on systems without tzdata
    logger.warning(
        "Не удалось загрузить Europe/Moscow из базы часовых поясов, "
        "используется фиксированное смещение UTC+3. Установите пакет tzdata."
    )
    MOSCOW_TZ = timezone(timedelta(hours=3), name="MSK")

BOT_VERSION = "1.1.4"
