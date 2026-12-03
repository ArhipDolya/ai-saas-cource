import asyncio
import os
import signal
import socket
import tempfile
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from http import HTTPStatus
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.types import Message
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import create_engine

from app.api import create_api_app, resolve_api_address, start_api_server
from app.auth import AdminAuthService
from app.expenses import ExpenseService
from app.main import main
from app.telegram_webhook import register_telegram_webhook


class RenderDeployTests(unittest.IsolatedAsyncioTestCase):
    async def test_render_port_is_the_listening_port(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            expected_port = probe.getsockname()[1]

        with patch.dict(os.environ, {"PORT": str(expected_port), "API_PORT": "8000"}):
            host, port = resolve_api_address()
        runner = await start_api_server(app=self.make_app(), host=host, port=port)
        self.addAsyncCleanup(runner.cleanup)

        async with (
            ClientSession() as client,
            client.get(f"http://127.0.0.1:{expected_port}/health") as response,
        ):
            self.assertEqual(response.status, HTTPStatus.OK)

    def test_local_api_port_still_works_without_render_port(self) -> None:
        with patch.dict(os.environ, {"API_PORT": "8181"}, clear=True):
            self.assertEqual(resolve_api_address(), ("0.0.0.0", 8181))

    async def test_app_entrypoint_keeps_http_running_until_shutdown(self) -> None:
        loop = asyncio.get_running_loop()
        shutdown_callback: asyncio.Future[Callable[[], None]] = loop.create_future()

        def capture_shutdown(
            signal_number: signal.Signals,
            callback: Callable[[], None],
        ) -> None:
            self.assertEqual(signal_number, signal.SIGTERM)
            shutdown_callback.set_result(callback)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        with (
            self.configured_app(port=port),
            patch.dict(
                os.environ,
                {
                    "RENDER_EXTERNAL_URL": "https://demo.onrender.com",
                    "TELEGRAM_WEBHOOK_SECRET": "unit-test-secret",
                },
            ),
            patch.object(Bot, "set_webhook", new_callable=AsyncMock) as set_webhook,
            patch.object(loop, "add_signal_handler", side_effect=capture_shutdown),
            patch.object(loop, "remove_signal_handler") as remove_signal_handler,
        ):
            deployment = asyncio.create_task(main())
            try:
                shutdown = await asyncio.wait_for(shutdown_callback, timeout=3)
                async with (
                    ClientSession() as client,
                    client.get(f"http://127.0.0.1:{port}/health") as response,
                ):
                    self.assertEqual(response.status, HTTPStatus.OK)
                set_webhook.assert_awaited_once()
                shutdown()
                await asyncio.wait_for(deployment, timeout=3)
                remove_signal_handler.assert_called_once_with(signal.SIGTERM)
            finally:
                if not deployment.done():
                    deployment.cancel()
                    with suppress(asyncio.CancelledError):
                        await deployment

    async def test_local_entrypoint_still_uses_polling(self) -> None:
        with (
            self.configured_app(port=0),
            patch.object(
                Dispatcher,
                "start_polling",
                new_callable=AsyncMock,
            ) as poll_telegram,
        ):
            await main()
        poll_telegram.assert_awaited_once()

    async def test_bind_failure_cleans_up_the_app(self) -> None:
        app = self.make_app()
        on_cleanup = AsyncMock()
        app.on_cleanup.append(on_cleanup)
        with socket.socket() as reserved_port:
            reserved_port.bind(("127.0.0.1", 0))
            reserved_port.listen()
            port = reserved_port.getsockname()[1]
            with self.assertRaises(OSError):
                await start_api_server(app=app, host="127.0.0.1", port=port)
        on_cleanup.assert_awaited_once_with(app)

    def test_configured_dashboard_requires_a_built_index(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaises(FileNotFoundError),
        ):
            self.make_app(frontend_dir=Path(directory))

    async def test_dashboard_assets_and_health_are_public_but_finance_api_is_private(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            frontend_dir = Path(directory)
            assets_dir = frontend_dir / "assets"
            assets_dir.mkdir()
            html = '<script type="module" src="/assets/dashboard.js"></script>'
            script = 'console.log("dashboard");'
            (frontend_dir / "index.html").write_text(html, encoding="utf-8")
            (assets_dir / "dashboard.js").write_text(script, encoding="utf-8")
            async with TestClient(
                TestServer(self.make_app(frontend_dir=frontend_dir)),
            ) as client:
                async with client.get("/") as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(response.content_type, "text/html")
                    self.assertEqual(await response.text(), html)
                async with client.get("/assets/dashboard.js") as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(await response.text(), script)
                async with client.get("/health") as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                async with client.get("/api/summary") as response:
                    self.assertEqual(response.status, HTTPStatus.UNAUTHORIZED)

    async def test_webhook_dispatches_only_with_the_configured_secret(self) -> None:
        received_messages: list[str | None] = []
        bot = Bot(token="123:test")
        self.addAsyncCleanup(bot.session.close)
        dispatcher = Dispatcher()

        async def remember_message(message: Message) -> None:
            received_messages.append(message.text)

        dispatcher.message.register(remember_message)
        app = self.make_app()
        register_telegram_webhook(
            app=app,
            dispatcher=dispatcher,
            bot=bot,
            public_url="https://demo.onrender.com/",
            secret_token="unit-test-secret",
        )
        telegram_update = {
            "update_id": 100,
            "message": {
                "message_id": 200,
                "date": 0,
                "chat": {"id": 300, "type": "private"},
                "text": "/start",
            },
        }
        header_name = "X-Telegram-Bot-Api-Secret-Token"
        with patch.object(bot, "set_webhook", new_callable=AsyncMock) as set_webhook:
            async with TestClient(TestServer(app)) as client:
                set_webhook.assert_awaited_once_with(
                    url="https://demo.onrender.com/telegram/webhook",
                    secret_token="unit-test-secret",
                    allowed_updates=["message"],
                )
                for headers in ({}, {header_name: "wrong-secret"}):
                    async with client.post(
                        "/telegram/webhook",
                        headers=headers,
                        json=telegram_update,
                    ) as response:
                        self.assertEqual(response.status, HTTPStatus.UNAUTHORIZED)
                self.assertEqual(received_messages, [])
                async with client.post(
                    "/telegram/webhook",
                    headers={header_name: "unit-test-secret"},
                    json=telegram_update,
                ) as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                self.assertEqual(received_messages, ["/start"])

    async def test_webhook_rejects_missing_secret_configuration(self) -> None:
        bot = Bot(token="123:test")
        self.addAsyncCleanup(bot.session.close)

        with self.assertRaisesRegex(ValueError, "TELEGRAM_WEBHOOK_SECRET"):
            register_telegram_webhook(
                app=self.make_app(),
                dispatcher=Dispatcher(),
                bot=bot,
                public_url="https://demo.onrender.com",
                secret_token="",
            )

    def make_app(self, *, frontend_dir: Path | None = None) -> web.Application:
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        return create_api_app(
            expense_service=ExpenseService(engine),
            auth_service=AdminAuthService(admin_password="test-password"),
            frontend_dir=frontend_dir,
        )

    @contextmanager
    def configured_app(self, *, port: int) -> Iterator[None]:
        with (
            patch.dict(
                os.environ,
                {
                    "ADMIN_PASSWORD": "test-password",
                    "BOT_TOKEN": "123:test",
                    "DATABASE_URL": "postgresql://localhost/test",
                    "PORT": str(port),
                    "PYTHON_DOTENV_DISABLED": "1",
                },
                clear=True,
            ),
            patch("app.main.initialize_database"),
            patch(
                "app.main.create_langgraph_postgres_pool",
                return_value=nullcontext(),
            ),
            patch.object(PostgresSaver, "setup"),
        ):
            yield
