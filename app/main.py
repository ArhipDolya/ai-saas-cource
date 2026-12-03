import asyncio
import logging
import os

import psycopg
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy.exc import SQLAlchemyError

from app.actions import PostgresPendingActionStore
from app.ai import TransactionAnalysisService
from app.api import resolve_api_address, start_api_server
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

BOT_TOKEN_VARIABLE = "BOT_TOKEN"
START_GREETING = "Привіт! Бот працює 👋"
HELP_COMMAND = "help"
HELP_MESSAGE = "Це фінансовий бот 💰\nДодати витрату: /expense 120 кава"
EXPENSE_COMMAND = "expense"
DROP_PENDING_UPDATES_ON_WEBHOOK_DELETE = False  # Keep queued updates on mode switch.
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


async def ensure_polling_ready(
    *,
    bot: Bot,
    drop_pending_updates: bool = DROP_PENDING_UPDATES_ON_WEBHOOK_DELETE,
) -> str | None:
    """Inspect Telegram webhook state and delete any active webhook before polling."""
    webhook_info = await bot.get_webhook_info()
    active_webhook_url = (webhook_info.url or "").strip()
    if not active_webhook_url:
        return None

    LOGGER.warning(
        "Active Telegram webhook detected; deleting before starting polling",
        extra={
            "webhook_url": active_webhook_url,
            "pending_update_count": webhook_info.pending_update_count,
        },
    )
    await bot.delete_webhook(drop_pending_updates=drop_pending_updates)
    return active_webhook_url


async def main() -> None:
    load_dotenv(dotenv_path=ENV_PATH)
    bot_token: str | None = os.getenv(BOT_TOKEN_VARIABLE)
    if not bot_token:
        raise ValueError("Set BOT_TOKEN in the environment or the project .env file.")

    admin_password = load_admin_password()
    auth_service = AdminAuthService(admin_password=admin_password)
    engine = create_database_engine()
    api_runner = None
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
            api_runner = await start_api_server(
                expense_service=expense_service,
                auth_service=auth_service,
                analysis_service=analysis_service,
                chat_service=chat_service,
                pending_action_store=pending_action_store,
                host=api_host,
                port=api_port,
            )
            dispatcher = create_dispatcher(expense_service=expense_service)

            async with Bot(token=bot_token) as bot:
                await ensure_polling_ready(bot=bot)
                LOGGER.info("Бот почав роботу")
                await dispatcher.start_polling(bot)
    finally:
        if api_runner is not None:
            await api_runner.cleanup()
        await asyncio.to_thread(engine.dispose)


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
