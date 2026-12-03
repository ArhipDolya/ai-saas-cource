from __future__ import annotations

import os
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase
from langgraph.checkpoint.memory import InMemorySaver

from app.api import (
    DEFAULT_API_PORT,
    HEALTH_PATH,
    UNAUTHORIZED_MESSAGE,
    _resolve_static_file,
    create_api_app,
    resolve_api_address,
)
from app.auth import AdminAuthService
from app.chat import ProjectChatService
from tests.test_ai_chat import FakeExpenseService


class RenderAddressResolutionTests(unittest.TestCase):
    def test_invariant_1_prefers_api_port_then_render_port_then_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_api_address(), ("0.0.0.0", DEFAULT_API_PORT))

        with patch.dict(os.environ, {"PORT": "10000"}, clear=True):
            self.assertEqual(resolve_api_address(), ("0.0.0.0", 10000))

        with patch.dict(
            os.environ,
            {"API_PORT": "9001", "PORT": "10000"},
            clear=True,
        ):
            self.assertEqual(resolve_api_address(), ("0.0.0.0", 9001))

        for bad_port in ("not-a-port", "0", "65536", "-1"):
            with (
                self.subTest(bad_port=bad_port),
                patch.dict(os.environ, {"PORT": bad_port}, clear=True),
                self.assertRaises(ValueError),
            ):
                resolve_api_address()


class RenderSingleOriginSpaTests(AioHTTPTestCase):
    async def get_application(self):  # type: ignore[override]
        self.temp_dir = tempfile.TemporaryDirectory()
        self.dist_dir = Path(self.temp_dir.name) / "dist"
        assets_dir = self.dist_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        (self.dist_dir / "index.html").write_text(
            "<!doctype html><html><body><div id='root'>SPA</div></body></html>",
            encoding="utf-8",
        )
        (assets_dir / "bundle.js").write_text(
            "console.log('render-bundle');",
            encoding="utf-8",
        )
        outside_secret = self.dist_dir.parent / "secret.txt"
        outside_secret.write_text(
            "outside-dist-secret",
            encoding="utf-8",
        )
        (assets_dir / "leak.txt").symlink_to(outside_secret)

        self.auth_service = AdminAuthService(admin_password="render-admin-stub")
        self.token = self.auth_service.issue_token()
        expense_service = FakeExpenseService()
        chat_service = ProjectChatService(
            expense_service=expense_service,  # type: ignore[arg-type]
            checkpointer=InMemorySaver(),
        )
        return create_api_app(
            expense_service=expense_service,  # type: ignore[arg-type]
            auth_service=self.auth_service,
            chat_service=chat_service,
            frontend_dist_dir=self.dist_dir,
        )

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self.temp_dir.cleanup()

    async def test_invariant_2_health_and_spa_are_public_while_api_stays_protected(
        self,
    ) -> None:
        health_resp = await self.client.get(HEALTH_PATH)
        self.assertEqual(health_resp.status, HTTPStatus.OK)
        self.assertEqual(await health_resp.json(), {"status": "ok"})

        root_resp = await self.client.get("/")
        self.assertEqual(root_resp.status, HTTPStatus.OK)
        self.assertIn("no-cache", root_resp.headers.get("Cache-Control", ""))
        self.assertIn("<div id='root'>SPA</div>", await root_resp.text())

        asset_resp = await self.client.get("/assets/bundle.js")
        self.assertEqual(asset_resp.status, HTTPStatus.OK)
        self.assertIn("render-bundle", await asset_resp.text())

        spa_route_resp = await self.client.get("/dashboard/overview")
        self.assertEqual(spa_route_resp.status, HTTPStatus.OK)
        self.assertIn("<div id='root'>SPA</div>", await spa_route_resp.text())

        missing_asset_resp = await self.client.get("/assets/does-not-exist.js")
        self.assertEqual(missing_asset_resp.status, HTTPStatus.NOT_FOUND)

        self.assertIsNone(
            _resolve_static_file(
                root_dir=self.dist_dir.resolve(),
                raw_relative_path="../secret.txt",
            ),
        )

        symlink_escape_resp = await self.client.get("/assets/leak.txt")
        self.assertEqual(symlink_escape_resp.status, HTTPStatus.NOT_FOUND)

        unauth_api_resp = await self.client.get("/api/transactions")
        self.assertEqual(unauth_api_resp.status, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(
            (await unauth_api_resp.json())["detail"],
            UNAUTHORIZED_MESSAGE,
        )

        unauth_non_get = await self.client.post("/non-api-write")
        self.assertEqual(unauth_non_get.status, HTTPStatus.UNAUTHORIZED)

        unknown_api_resp = await self.client.get(
            "/api/unknown-route",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(unknown_api_resp.status, HTTPStatus.NOT_FOUND)


class RenderHealthWithoutDistTests(AioHTTPTestCase):
    async def get_application(self):  # type: ignore[override]
        expense_service = FakeExpenseService()
        chat_service = ProjectChatService(
            expense_service=expense_service,  # type: ignore[arg-type]
            checkpointer=InMemorySaver(),
        )
        return create_api_app(
            expense_service=expense_service,  # type: ignore[arg-type]
            auth_service=AdminAuthService(admin_password="render-admin-stub"),
            chat_service=chat_service,
            frontend_dist_dir=Path("/nonexistent-dist-path"),
        )

    async def test_health_is_public_even_without_frontend_dist(self) -> None:
        health_resp = await self.client.get(HEALTH_PATH)
        self.assertEqual(health_resp.status, HTTPStatus.OK)
        self.assertEqual(await health_resp.json(), {"status": "ok"})

        unauth_non_health = await self.client.get("/unknown")
        self.assertEqual(unauth_non_health.status, HTTPStatus.UNAUTHORIZED)
