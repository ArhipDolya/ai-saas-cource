from __future__ import annotations

import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

from langgraph.checkpoint.memory import InMemorySaver

from app.main import ensure_polling_ready, main


class WebhookStartupCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_invariant_1_deletes_active_webhook_and_logs_without_token_leak(
        self,
    ) -> None:
        fake_bot = MagicMock()
        fake_bot.get_webhook_info = AsyncMock(
            return_value=SimpleNamespace(
                url="https://ai-saas-cource.onrender.com/telegram/webhook",
                pending_update_count=3,
            ),
        )
        fake_bot.delete_webhook = AsyncMock(return_value=True)

        with self.assertLogs("app.main", level="WARNING") as captured_logs:
            cleared_url = await ensure_polling_ready(bot=fake_bot)

        self.assertEqual(
            cleared_url,
            "https://ai-saas-cource.onrender.com/telegram/webhook",
        )
        fake_bot.get_webhook_info.assert_awaited_once()
        fake_bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
        self.assertIn("Active Telegram webhook detected", captured_logs.output[0])

    async def test_invariant_2_skips_delete_when_no_webhook_is_active(self) -> None:
        fake_bot = MagicMock()
        fake_bot.get_webhook_info = AsyncMock(
            return_value=SimpleNamespace(url="", pending_update_count=0),
        )
        fake_bot.delete_webhook = AsyncMock(return_value=True)

        cleared_url = await ensure_polling_ready(bot=fake_bot)

        self.assertIsNone(cleared_url)
        fake_bot.get_webhook_info.assert_awaited_once()
        fake_bot.delete_webhook.assert_not_called()

    async def test_invariant_3_main_clears_webhook_strictly_before_start_polling(
        self,
    ) -> None:
        call_order: list[str] = []

        class FakeBot:
            def __init__(self, *, token: str) -> None:
                self.token = token

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def get_webhook_info(self) -> SimpleNamespace:
                call_order.append("get_webhook_info")
                return SimpleNamespace(
                    url="https://example.onrender.com/telegram/webhook",
                    pending_update_count=1,
                )

            async def delete_webhook(self, *, drop_pending_updates: bool) -> bool:
                call_order.append(f"delete_webhook:{drop_pending_updates}")
                return True

        fake_dispatcher = MagicMock()

        async def fake_start_polling(bot: object) -> None:
            call_order.append("start_polling")

        fake_dispatcher.start_polling = AsyncMock(side_effect=fake_start_polling)

        fake_engine = MagicMock()
        fake_runner = MagicMock()
        fake_runner.cleanup = AsyncMock()
        fake_pool = MagicMock()
        fake_pool.__enter__ = MagicMock(return_value=fake_pool)
        fake_pool.__exit__ = MagicMock(return_value=None)
        fake_checkpointer = InMemorySaver()
        fake_checkpointer.setup = MagicMock()  # type: ignore[method-assign]

        with ExitStack() as stack:
            stack.enter_context(patch("app.main.load_dotenv"))
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {"BOT_TOKEN": "test-bot-token-value"},
                    clear=True,
                ),
            )
            stack.enter_context(
                patch(
                    "app.main.load_admin_password",
                    return_value="admin-auth-unit-stub",
                ),
            )
            stack.enter_context(
                patch("app.main.create_database_engine", return_value=fake_engine),
            )
            stack.enter_context(patch("app.main.initialize_database"))
            stack.enter_context(
                patch(
                    "app.main.create_langgraph_postgres_pool",
                    return_value=fake_pool,
                ),
            )
            stack.enter_context(
                patch("app.main.PostgresSaver", return_value=fake_checkpointer),
            )
            stack.enter_context(
                patch(
                    "app.main.start_api_server",
                    new=AsyncMock(return_value=fake_runner),
                ),
            )
            stack.enter_context(
                patch("app.main.create_dispatcher", return_value=fake_dispatcher),
            )
            stack.enter_context(patch("app.main.Bot", FakeBot))

            await main()

        self.assertEqual(
            call_order,
            ["get_webhook_info", "delete_webhook:False", "start_polling"],
        )
