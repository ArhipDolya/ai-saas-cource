import re

from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web


TELEGRAM_WEBHOOK_PATH = "/telegram/webhook"
TELEGRAM_WEBHOOK_ROUTE = "telegram-webhook"
TELEGRAM_WEBHOOK_SECRET_VARIABLE = "TELEGRAM_WEBHOOK_SECRET"
TELEGRAM_WEBHOOK_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
TELEGRAM_WEBHOOK_SECRET_MESSAGE = (
    "Set TELEGRAM_WEBHOOK_SECRET to 1-256 letters, digits, underscores or hyphens."
)


def register_telegram_webhook(
    *,
    app: web.Application,
    dispatcher: Dispatcher,
    bot: Bot,
    public_url: str,
    secret_token: str,
) -> None:
    """Register a single bot on the public web server and configure Telegram on startup."""
    if TELEGRAM_WEBHOOK_SECRET_PATTERN.fullmatch(secret_token) is None:
        raise ValueError(TELEGRAM_WEBHOOK_SECRET_MESSAGE)

    webhook_url = public_url.rstrip("/") + TELEGRAM_WEBHOOK_PATH

    async def set_webhook() -> None:
        """Deliver Telegram updates to this deploy's authenticated callback."""
        await bot.set_webhook(
            url=webhook_url,
            secret_token=secret_token,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )

    dispatcher.startup.register(set_webhook)
    webhook = SimpleRequestHandler(
        dispatcher=dispatcher,
        bot=bot,
        secret_token=secret_token,
        handle_in_background=False,
    )
    # The caller owns the bot session and closes it after the HTTP runner drains.
    app.router.add_post(
        TELEGRAM_WEBHOOK_PATH,
        webhook.handle,
        name=TELEGRAM_WEBHOOK_ROUTE,
    )
    setup_application(app, dispatcher, bot=bot)
