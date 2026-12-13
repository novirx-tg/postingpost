import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand

from config import BOT_TOKEN, BOT_VERSION, DATABASE_PATH
from database import Database
from services.scheduler_service import SchedulerService

# Import handlers
from handlers.start import router as start_router
from handlers.channels import router as channels_router
from handlers.post_creator import router as post_creator_router
from handlers.scheduler import router as scheduler_router
from handlers.history import router as history_router
from handlers.fallback import router as fallback_router

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN" or BOT_TOKEN == "your_bot_token_here":
        logger.error("BOT_TOKEN is not set in the .env file. Please edit .env and insert your bot token.")
        print("\n" + "=" * 80)
        print("ERROR: BOT_TOKEN is not configured!")
        print("Please open the .env file in the bot folder and replace YOUR_TELEGRAM_BOT_TOKEN with your actual token.")
        print("=" * 80 + "\n")
        return

    # Run database migrations
    from migrations import migrate
    await migrate(DATABASE_PATH)

    # Initialize database
    db = Database(DATABASE_PATH)
    await db.connect()
    logger.info("Database initialized successfully.")

    # Initialize bot and dispatcher. Event isolation serializes updates for
    # the same user/chat, which keeps FSM state consistent during album uploads.
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(events_isolation=SimpleEventIsolation())

    # Initialize scheduler service
    scheduler_service = SchedulerService(bot, db)

    # Context injection (shares instances with all handlers)
    dp.workflow_data.update(
        db=db,
        scheduler_service=scheduler_service
    )

    # This bot is designed for private chats only.
    dp.message.filter(F.chat.type == "private")

    # Register routers (order is important for FSM and command filtering)
    dp.include_router(start_router)
    dp.include_router(channels_router)
    dp.include_router(post_creator_router)
    dp.include_router(scheduler_router)
    dp.include_router(history_router)
    dp.include_router(fallback_router)

    logger.info("Handlers and routers registered. Version %s", BOT_VERSION)

    # Start the APScheduler before polling starts
    try:
        await scheduler_service.start()

        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="Главное меню"),
                BotCommand(command="help", description="Справка по боту"),
                BotCommand(command="cancel", description="Отменить создание поста"),
            ])
        except Exception as exc:  # noqa: BLE001 - commands are a nice-to-have
            logger.warning("Could not set bot commands: %s", exc)

        logger.info("Starting bot polling...")
        # Skip accumulated updates on startup
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        scheduler_service.shutdown()
        await bot.session.close()
        await db.close()
        logger.info("Bot session, scheduler and database connection closed.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
    except Exception:
        logger.exception("Bot crashed with an unhandled exception.")
        raise
