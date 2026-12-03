import asyncio
import logging
import os
import signal
from pathlib import Path

import psycopg
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy.exc import SQLAlchemyError

from app.actions import PostgresPendingActionStore
from app.ai import TransactionAnalysisService
from app.api import create_api_app, resolve_api_address, start_api_server
from app.auth import AdminAuthConfigError, AdminAuthService, load_admin_password
from app.chat import ProjectChatService
from app.database import (
    ENV_PATH,
    DatabaseConfigurationError,
    create_database_engine,
    create_langgraph_postgres_pool,
    initialize_database,
)
from app.expenses import ExpenseService, ExpenseValidationError, parse_expense
from app.telegram_webhook import (
    TELEGRAM_WEBHOOK_SECRET_VARIABLE,
    register_telegram_webhook,
)


BOT_TOKEN_VARIABLE = "BOT_TOKEN"
FRONTEND_DIST_VARIABLE = "FRONTEND_DIST"
RENDER_EXTERNAL_URL_VARIABLE = "RENDER_EXTERNAL_URL"
START_GREETING = "Привіт! Бот працює 👋"
HELP_COMMAND = "help"
HELP_MESSAGE = "Це фінансовий бот 💰\nДодати витрату: /expense 120 кава"
EXPENSE_COMMAND = "expense"
LOGGER = logging.getLogger(__name__)


async def handle_start(message: Message) -> None:
    await message.answer(text=START_GREETING)


async def handle_help(message: Message) -> None:
    await message.answer(text=HELP_MESSAGE)


async def handle_expense(
    message: Message,
    *,
    command: CommandObject,
    expense_service: ExpenseService,
) -> None:
    sender = message.from_user
    if sender is None:
        await message.answer(
            text="Не вдалося визначити користувача. Напиши боту особисто.",
        )
        return

    try:
        expense_input = parse_expense(command_args=command.args)
    except ExpenseValidationError as error:
        await message.answer(text=str(error))
        return

    try:
        expense = await asyncio.to_thread(
            expense_service.create_expense,
            telegram_id=sender.id,
            expense=expense_input,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Expense creation failed",
            extra={"telegram_id": sender.id, "error_type": type(error).__name__},
        )
        await message.answer(text="Не вдалося зберегти витрату. Спробуй пізніше.")
        return

    await message.answer(
        text=f"Витрату створено: {expense.amount:.2f} грн, категорія: {expense.category_name}.",
    )


async def main() -> None:
    load_dotenv(dotenv_path=ENV_PATH)
    bot_token: str | None = os.getenv(BOT_TOKEN_VARIABLE)
    if not bot_token:
        raise ValueError("Set BOT_TOKEN in the environment or the project .env file.")

    admin_password = load_admin_password()
    auth_service = AdminAuthService(admin_password=admin_password)
    engine = create_database_engine()
    frontend_dist = os.getenv(FRONTEND_DIST_VARIABLE, "").strip()
    frontend_dir: Path | None = Path(frontend_dist) if frontend_dist else None
    public_url = os.getenv(RENDER_EXTERNAL_URL_VARIABLE, "").strip()
    try:
        await asyncio.to_thread(initialize_database, engine=engine)
        expense_service = ExpenseService(engine)
        pending_action_store = PostgresPendingActionStore(engine)
        analysis_service = TransactionAnalysisService()
        api_host, api_port = resolve_api_address()
        with create_langgraph_postgres_pool() as langgraph_pool:
            checkpointer = PostgresSaver(langgraph_pool)
            await asyncio.to_thread(checkpointer.setup)
            chat_service = ProjectChatService(
                expense_service=expense_service,
                pending_action_store=pending_action_store,
                checkpointer=checkpointer,
            )
            app = create_api_app(
                expense_service=expense_service,
                auth_service=auth_service,
                analysis_service=analysis_service,
                chat_service=chat_service,
                pending_action_store=pending_action_store,
                frontend_dir=frontend_dir,
            )
            dispatcher = create_dispatcher(expense_service=expense_service)

            async with Bot(token=bot_token) as bot:
                if public_url:
                    register_telegram_webhook(
                        app=app,
                        dispatcher=dispatcher,
                        bot=bot,
                        public_url=public_url,
                        secret_token=os.getenv(TELEGRAM_WEBHOOK_SECRET_VARIABLE, ""),
                    )
                api_runner = await start_api_server(
                    app=app,
                    host=api_host,
                    port=api_port,
                )
                try:
                    if public_url:
                        LOGGER.info("Telegram bot is receiving updates by webhook")
                        await wait_for_webhook_shutdown()
                    else:
                        LOGGER.info("Бот почав роботу")
                        await dispatcher.start_polling(bot, close_bot_session=False)
                finally:
                    await api_runner.cleanup()
    finally:
        await asyncio.to_thread(engine.dispose)


async def wait_for_webhook_shutdown() -> None:
    """Keep the Render process alive until the platform stops the container."""
    loop = asyncio.get_running_loop()
    shutdown = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, shutdown.set)
    try:
        await shutdown.wait()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def create_dispatcher(expense_service: ExpenseService) -> Dispatcher:
    dispatcher = Dispatcher(expense_service=expense_service)
    dispatcher.message.register(handle_start, CommandStart())
    dispatcher.message.register(handle_help, Command(HELP_COMMAND))
    dispatcher.message.register(handle_expense, Command(EXPENSE_COMMAND))
    return dispatcher


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except AdminAuthConfigError:
        LOGGER.error("Admin password configuration failed")
        raise SystemExit(
            "Cannot start bot. Set ADMIN_PASSWORD in the environment or .env.",
        ) from None
    except (DatabaseConfigurationError, SQLAlchemyError, psycopg.Error) as error:
        LOGGER.error(
            "Database startup failed",
            extra={"error_type": type(error).__name__},
        )
        raise SystemExit(
            "Cannot start bot. Check DATABASE_URL and database availability.",
        ) from None
