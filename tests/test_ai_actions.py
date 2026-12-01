from __future__ import annotations

import unittest
from datetime import date, datetime
from decimal import Decimal
from http import HTTPStatus
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.actions import (
    InMemoryPendingActionStore,
    PendingActionConflictError,
    PendingActionNotFoundError,
    PendingActionPayload,
    PendingActionValidationError,
    PostgresPendingActionStore,
    parse_action_id,
    resolve_draft_date_input,
    validate_pending_action_payload,
)
from app.ai import (
    DEFAULT_GEMINI_MODEL,
    GeminiCompletionResult,
    GeminiFunctionCall,
)
from app.api import (
    AI_CHAT_PATH,
    INVALID_JSON_MESSAGE,
    PENDING_ACTION_STORE_KEY,
    UNAUTHORIZED_MESSAGE,
    create_api_app,
)
from app.auth import AdminAuthService
from app.chat import ChatTurnInput, ProjectChatService
from app.expenses import ExpenseService
from app.models import (
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_CONFIRMED,
    ACTION_STATUS_PENDING,
    ACTION_TYPE_CREATE_TRANSACTION,
    AI_PENDING_ACTIONS,
    EXPENSE_TRANSACTION_TYPE,
    INCOME_TRANSACTION_TYPE,
)
from tests.test_readonly_finance_tools import create_seeded_sqlite_engine


def _create_action_test_engine() -> Engine:
    engine = create_seeded_sqlite_engine()
    AI_PENDING_ACTIONS.create(engine, checkfirst=True)
    return engine


def _count_rows(*, engine: Engine, table_name: str) -> int:
    with engine.connect() as connection:
        value = connection.execute(
            text(f"SELECT COUNT(*) FROM {table_name}"),
        ).scalar_one()
    return int(value)


class PendingActionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = _create_action_test_engine()
        self.expense_service = ExpenseService(self.engine)
        self.store = PostgresPendingActionStore(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_draft_creation_stores_pending_row_without_touching_financial_tables(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        initial_inc_count = _count_rows(engine=self.engine, table_name="incomes")

        resolved_today = resolve_draft_date_input(
            "сьогодні",
            reference_now=datetime(2026, 12, 1, 14, 0, 0),
        )
        self.assertEqual(resolved_today, "2026-12-01")
        self.assertEqual(
            resolve_draft_date_input(
                "вчора",
                reference_now=datetime(2026, 12, 1, 14, 0, 0),
            ),
            "2026-11-30",
        )

        payload = validate_pending_action_payload(
            raw_transaction_type="витрата",
            raw_amount="450",
            raw_category="  Транспорт  ",
            raw_date=resolved_today,
            raw_description="таксі",
        )
        created = self.store.create_pending_action(
            thread_id="thread-1",
            payload=payload,
        )

        self.assertEqual(created.status, ACTION_STATUS_PENDING)
        self.assertEqual(created.transaction_type, EXPENSE_TRANSACTION_TYPE)
        self.assertEqual(created.amount, Decimal("450.00"))
        self.assertEqual(created.category_name, "Транспорт")
        self.assertEqual(created.transaction_date, "2026-12-01")
        self.assertEqual(created.description, "таксі")
        self.assertIsNone(created.created_transaction_id)
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count,
        )
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="incomes"),
            initial_inc_count,
        )

    def test_confirm_persists_expense_and_income_and_updates_status_atomically(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        initial_inc_count = _count_rows(engine=self.engine, table_name="incomes")

        expense_draft = self.store.create_pending_action(
            thread_id="thread-exp",
            payload=validate_pending_action_payload(
                raw_transaction_type="expense",
                raw_amount=450,
                raw_category="Транспорт",
                raw_date="2026-12-01",
                raw_description="таксі",
            ),
        )
        expense_result = self.store.confirm_action(
            action_id=expense_draft.action_id,
            expense_service=self.expense_service,
        )

        self.assertEqual(expense_result.action.status, ACTION_STATUS_CONFIRMED)
        self.assertIsNotNone(expense_result.created_transaction)
        assert expense_result.created_transaction is not None
        self.assertEqual(
            expense_result.action.created_transaction_id,
            expense_result.created_transaction.id,
        )
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count + 1,
        )

        income_draft = self.store.create_pending_action(
            thread_id="thread-inc",
            payload=validate_pending_action_payload(
                raw_transaction_type="дохід",
                raw_amount="1500.50",
                raw_category="Фріланс",
                raw_date="2026-12-01",
                raw_description="консультація",
            ),
        )
        income_result = self.store.confirm_action(
            action_id=income_draft.action_id,
            expense_service=self.expense_service,
        )
        self.assertEqual(income_result.action.status, ACTION_STATUS_CONFIRMED)
        self.assertEqual(
            income_result.action.transaction_type,
            INCOME_TRANSACTION_TYPE,
        )
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="incomes"),
            initial_inc_count + 1,
        )

    def test_invariant_nonexistent_action_id_raises_not_found(self) -> None:
        with self.assertRaises(PendingActionNotFoundError):
            self.store.confirm_action(
                action_id="missing-action-id",
                expense_service=self.expense_service,
            )
        with self.assertRaises(PendingActionNotFoundError):
            self.store.cancel_action(action_id="missing-action-id")

    def test_invariant_status_pending_prevents_double_confirm_or_reconfirm_after_cancel(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        draft = self.store.create_pending_action(
            thread_id="thread-idempotent",
            payload=validate_pending_action_payload(
                raw_transaction_type="expense",
                raw_amount=120,
                raw_category="Кава",
                raw_date="2026-12-01",
                raw_description=None,
            ),
        )
        self.store.confirm_action(
            action_id=draft.action_id,
            expense_service=self.expense_service,
        )

        with self.assertRaises(PendingActionConflictError):
            self.store.confirm_action(
                action_id=draft.action_id,
                expense_service=self.expense_service,
            )
        with self.assertRaises(PendingActionConflictError):
            self.store.cancel_action(action_id=draft.action_id)

        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count + 1,
        )

        second_draft = self.store.create_pending_action(
            thread_id="thread-cancel",
            payload=validate_pending_action_payload(
                raw_transaction_type="expense",
                raw_amount=220,
                raw_category="Кава",
                raw_date="2026-12-01",
            ),
        )
        cancelled = self.store.cancel_action(action_id=second_draft.action_id)
        self.assertEqual(cancelled.status, ACTION_STATUS_CANCELLED)
        self.assertIsNone(cancelled.created_transaction_id)

        with self.assertRaises(PendingActionConflictError):
            self.store.confirm_action(
                action_id=second_draft.action_id,
                expense_service=self.expense_service,
            )
        with self.assertRaises(PendingActionConflictError):
            self.store.cancel_action(action_id=second_draft.action_id)
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count + 1,
        )

    def test_invariant_invalid_payload_keeps_pending_status_and_blocks_insert(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        draft = self.store.create_pending_action(
            thread_id="thread-validation",
            payload=validate_pending_action_payload(
                raw_transaction_type="expense",
                raw_amount=450,
                raw_category="Транспорт",
                raw_date="2026-12-01",
            ),
        )

        invalid_overrides: list[dict[str, object]] = [
            {"amount": 0},
            {"amount": -450},
            {"amount": "abc"},
            {"amount": True},
            {"amount": "10.123"},
            {"transaction_type": "transfer"},
            {"type": ""},
            {"transaction_type": 123},
            {"date": ""},
            {"date": "   "},
            {"date": None},
            {"date": "2026-02-30"},
            {"date": "not-a-date"},
            {"date": "1899-01-01"},
            {"category": ""},
            {"category": "   "},
            {"category_name": None},
        ]
        for override in invalid_overrides:
            with self.subTest(override=override):
                with self.assertRaises(PendingActionValidationError):
                    self.store.confirm_action(
                        action_id=draft.action_id,
                        expense_service=self.expense_service,
                        payload_override=override,
                    )
                stored = self.store.get_action(action_id=draft.action_id)
                assert stored is not None
                self.assertEqual(stored.status, ACTION_STATUS_PENDING)

        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count,
        )

    def test_db_check_constraints_reject_invalid_rows_even_on_raw_sql(self) -> None:
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.execute(
                AI_PENDING_ACTIONS.insert().values(
                    action_id="bad-amount",
                    thread_id="t1",
                    action_type=ACTION_TYPE_CREATE_TRANSACTION,
                    status=ACTION_STATUS_PENDING,
                    transaction_type=EXPENSE_TRANSACTION_TYPE,
                    amount=Decimal("0.00"),
                    category_name="Транспорт",
                    description=None,
                    transaction_date="2026-12-01",
                ),
            )

        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.execute(
                AI_PENDING_ACTIONS.insert().values(
                    action_id="bad-type",
                    thread_id="t1",
                    action_type=ACTION_TYPE_CREATE_TRANSACTION,
                    status=ACTION_STATUS_PENDING,
                    transaction_type="transfer",
                    amount=Decimal("10.00"),
                    category_name="Транспорт",
                    description=None,
                    transaction_date="2026-12-01",
                ),
            )

    def test_inmemory_store_enforces_same_contracts_as_postgres_store(self) -> None:
        memory_store = InMemoryPendingActionStore()
        draft = memory_store.create_pending_action(
            thread_id="t-mem",
            payload=validate_pending_action_payload(
                raw_transaction_type="expense",
                raw_amount=99,
                raw_category="Продукти",
                raw_date="2026-12-01",
            ),
        )
        self.assertIsNotNone(memory_store.get_action(action_id=draft.action_id))
        with self.assertRaises(PendingActionNotFoundError):
            memory_store.confirm_action(
                action_id="does-not-exist",
                expense_service=self.expense_service,
            )
        result = memory_store.confirm_action(
            action_id=draft.action_id,
            expense_service=self.expense_service,
        )
        self.assertEqual(result.action.status, ACTION_STATUS_CONFIRMED)
        with self.assertRaises(PendingActionConflictError):
            memory_store.confirm_action(
                action_id=draft.action_id,
                expense_service=self.expense_service,
            )

        second = memory_store.create_pending_action(
            thread_id="t-mem-2",
            payload=validate_pending_action_payload(
                raw_transaction_type="income",
                raw_amount=500,
                raw_category="Бонус",
                raw_date="2026-12-01",
            ),
        )
        memory_store.cancel_action(action_id=second.action_id)
        with self.assertRaises(PendingActionConflictError):
            memory_store.cancel_action(action_id=second.action_id)
        with self.assertRaises(PendingActionNotFoundError):
            memory_store.cancel_action(action_id="missing-mem-id")

    def test_validation_edges_nested_payload_action_id_and_app_wiring(self) -> None:
        self.assertEqual(parse_action_id("  act_abc123  "), "act_abc123")
        for bad_id in (123, "", "   ", "act with space", "act/slash", "x" * 65):
            with (
                self.subTest(bad_id=bad_id),
                self.assertRaises(PendingActionValidationError),
            ):
                parse_action_id(bad_id)

        fixed_now = datetime(2026, 12, 1, 9, 30, 0)
        self.assertEqual(
            resolve_draft_date_input(None, reference_now=fixed_now),
            "2026-12-01",
        )
        with self.assertRaises(PendingActionValidationError):
            resolve_draft_date_input(12345, reference_now=fixed_now)
        with self.assertRaises(PendingActionValidationError):
            resolve_draft_date_input("2026-99-99", reference_now=fixed_now)

        valid_payload = validate_pending_action_payload(
            raw_transaction_type="expense",
            raw_amount=150,
            raw_category="Транспорт",
            raw_date="2026-12-01",
        )
        with self.assertRaises(PendingActionValidationError):
            self.store.create_pending_action(thread_id="  ", payload=valid_payload)
        with self.assertRaises(PendingActionValidationError):
            self.store.create_pending_action(
                thread_id="t" * 129,
                payload=valid_payload,
            )

        draft = self.store.create_pending_action(
            thread_id="thread-nested",
            action_id="custom_act_1",
            payload=valid_payload,
        )
        with self.assertRaises(PendingActionValidationError):
            self.store.confirm_action(
                action_id=draft.action_id,
                expense_service=self.expense_service,
                payload_override=["not-a-dict"],
            )
        nested_result = self.store.confirm_action(
            action_id=draft.action_id,
            expense_service=self.expense_service,
            payload_override={
                "payload": {
                    "transaction_type": "expense",
                    "amount": "275.50",
                    "category": "Таксі",
                    "date": "2026-12-01",
                    "description": "поїздка",
                },
            },
        )
        self.assertEqual(nested_result.action.amount, Decimal("275.50"))
        self.assertEqual(nested_result.action.category_name, "Таксі")

        app_default_sql = create_api_app(
            expense_service=self.expense_service,
            auth_service=AdminAuthService(admin_password="secret-password"),
        )
        self.assertIsInstance(
            app_default_sql[PENDING_ACTION_STORE_KEY],
            PostgresPendingActionStore,
        )
        app_fallback_mem = create_api_app(
            expense_service=object(),  # type: ignore[arg-type]
            auth_service=AdminAuthService(admin_password="secret-password"),
            chat_service=None,
        )
        self.assertIsInstance(
            app_fallback_mem[PENDING_ACTION_STORE_KEY],
            InMemoryPendingActionStore,
        )


class ChatPendingActionToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = _create_action_test_engine()
        self.expense_service = ExpenseService(self.engine)
        self.action_store = PostgresPendingActionStore(self.engine)
        self.chat_service = ProjectChatService(
            expense_service=self.expense_service,
            pending_action_store=self.action_store,
            checkpointer=InMemorySaver(),
            candidate_models=(DEFAULT_GEMINI_MODEL,),
        )

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_chat_propose_tool_creates_pending_draft_only_and_clears_on_next_turn(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        gemini_calls = 0

        def fake_request(
            *,
            auth_key: str,
            model: str,
            contents: list[dict[str, object]],
            system_instruction: str | None = None,
            tools: list[dict[str, object]] | None = None,
            expect_json: bool = False,
            timeout_seconds: int = 25,
        ) -> GeminiCompletionResult:
            nonlocal gemini_calls
            gemini_calls += 1

            assert tools is not None
            propose_decl = next(
                decl for decl in tools if decl["name"] == "propose_create_transaction"
            )
            description_schema = propose_decl["parameters"]["properties"]["description"]  # type: ignore[index]
            self.assertEqual(description_schema["type"], "string")

            if gemini_calls == 1:
                return GeminiCompletionResult(
                    model=model,
                    reply_text="",
                    function_calls=(
                        GeminiFunctionCall(
                            name="propose_create_transaction",
                            args={
                                "transaction_type": "expense",
                                "amount": 450,
                                "category_name": "Транспорт",
                                "date": "today",
                                "description": "таксі",
                            },
                            thought_signature="sig-draft-1",
                        ),
                    ),
                    raw_parts=(
                        {
                            "functionCall": {
                                "name": "propose_create_transaction",
                                "args": {
                                    "transaction_type": "expense",
                                    "amount": 450,
                                    "category_name": "Транспорт",
                                    "date": "today",
                                    "description": "таксі",
                                },
                            },
                            "thoughtSignature": "sig-draft-1",
                        },
                    ),
                )
            if gemini_calls == 2:
                return GeminiCompletionResult(
                    model=model,
                    reply_text=(
                        "Підготував запропоновану дію: витрата 450 грн у категорії "
                        "Транспорт (таксі). Підтвердьте або скасуйте її нижче."
                    ),
                )
            return GeminiCompletionResult(
                model=model,
                reply_text="Звичайна відповідь без чернетки.",
            )

        with patch("app.chat.request_gemini_contents", side_effect=fake_request):
            draft_reply = self.chat_service.answer_message(
                chat_input=ChatTurnInput(
                    thread_id="thread-chat-draft",
                    message="Додай витрату 450 грн на таксі за сьогодні",
                ),
            )
            followup_reply = self.chat_service.answer_message(
                chat_input=ChatTurnInput(
                    thread_id="thread-chat-draft",
                    message="Дякую!",
                ),
            )

        # Invariant 4: chat only proposes draft, zero direct financial inserts.
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count,
        )
        assert draft_reply.pending_action is not None
        self.assertEqual(draft_reply.pending_action["status"], ACTION_STATUS_PENDING)
        self.assertEqual(draft_reply.pending_action["transaction_type"], "expense")
        self.assertEqual(draft_reply.pending_action["amount"], 450.0)
        self.assertEqual(draft_reply.pending_action["category_name"], "Транспорт")
        self.assertEqual(
            draft_reply.pending_action["date"],
            date.today().isoformat(),
        )
        self.assertEqual(draft_reply.pending_action["description"], "таксі")

        persisted = self.action_store.get_action(
            action_id=str(draft_reply.pending_action["action_id"]),
        )
        assert persisted is not None
        self.assertEqual(persisted.status, ACTION_STATUS_PENDING)
        self.assertEqual(persisted.thread_id, "thread-chat-draft")

        # Turn 2 must NOT re-emit stale Turn 1 card.
        self.assertIsNone(followup_reply.pending_action)

    def test_chat_tool_validation_error_returns_error_to_model_without_saving_draft(
        self,
    ) -> None:
        gemini_calls = 0

        def fake_request(
            *,
            auth_key: str,
            model: str,
            contents: list[dict[str, object]],
            system_instruction: str | None = None,
            tools: list[dict[str, object]] | None = None,
            expect_json: bool = False,
            timeout_seconds: int = 25,
        ) -> GeminiCompletionResult:
            nonlocal gemini_calls
            gemini_calls += 1
            if gemini_calls == 1:
                return GeminiCompletionResult(
                    model=model,
                    reply_text="",
                    function_calls=(
                        GeminiFunctionCall(
                            name="propose_create_transaction",
                            args={
                                "transaction_type": "expense",
                                "amount": -50,
                                "category_name": "Таксі",
                                "date": "today",
                            },
                            thought_signature="sig-bad",
                        ),
                    ),
                )
            return GeminiCompletionResult(
                model=model,
                reply_text="Сума має бути більшою за 0, вкажіть коректну суму.",
            )

        with patch("app.chat.request_gemini_contents", side_effect=fake_request):
            reply = self.chat_service.answer_message(
                chat_input=ChatTurnInput(
                    thread_id="thread-bad-draft",
                    message="Додай витрату -50 грн на таксі",
                ),
            )

        self.assertIsNone(reply.pending_action)
        self.assertIn("Сума", reply.answer)


class AiActionEndpointsTests(AioHTTPTestCase):
    async def get_application(self):  # type: ignore[override]
        self.engine = _create_action_test_engine()
        self.expense_service = ExpenseService(self.engine)
        self.action_store = PostgresPendingActionStore(self.engine)
        self.auth_service = AdminAuthService(admin_password="secret-password")
        self.token = self.auth_service.issue_token()
        self.chat_service = ProjectChatService(
            expense_service=self.expense_service,
            pending_action_store=self.action_store,
            checkpointer=InMemorySaver(),
            candidate_models=(DEFAULT_GEMINI_MODEL,),
        )
        return create_api_app(
            expense_service=self.expense_service,
            auth_service=self.auth_service,
            chat_service=self.chat_service,
            pending_action_store=self.action_store,
        )

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self.engine.dispose()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def test_auth_and_cors_preflight_on_confirm_and_cancel_routes(self) -> None:
        unauth_confirm = await self.client.post("/api/ai/actions/act_1/confirm")
        self.assertEqual(unauth_confirm.status, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(
            (await unauth_confirm.json())["detail"],
            UNAUTHORIZED_MESSAGE,
        )

        unauth_cancel = await self.client.post("/api/ai/actions/act_1/cancel")
        self.assertEqual(unauth_cancel.status, HTTPStatus.UNAUTHORIZED)

        opt_confirm = await self.client.options("/api/ai/actions/act_1/confirm")
        self.assertEqual(opt_confirm.status, HTTPStatus.NO_CONTENT)
        self.assertIn("POST", opt_confirm.headers["Access-Control-Allow-Methods"])

        opt_cancel = await self.client.options("/api/ai/actions/act_1/cancel")
        self.assertEqual(opt_cancel.status, HTTPStatus.NO_CONTENT)

    async def test_end_to_end_chat_draft_then_confirm_and_reject_duplicate(
        self,
    ) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")
        gemini_calls = 0

        def fake_request(**kwargs: object) -> GeminiCompletionResult:
            nonlocal gemini_calls
            gemini_calls += 1
            if gemini_calls == 1:
                return GeminiCompletionResult(
                    model=DEFAULT_GEMINI_MODEL,
                    reply_text="",
                    function_calls=(
                        GeminiFunctionCall(
                            name="propose_create_transaction",
                            args={
                                "transaction_type": "expense",
                                "amount": 450,
                                "category_name": "Транспорт",
                                "date": "2026-12-01",
                                "description": "таксі",
                            },
                            thought_signature="sig-1",
                        ),
                    ),
                )
            return GeminiCompletionResult(
                model=DEFAULT_GEMINI_MODEL,
                reply_text="Запропонована дія: витрата 450 грн на таксі. Підтвердьте дію.",
            )

        with patch("app.chat.request_gemini_contents", side_effect=fake_request):
            chat_resp = await self.client.post(
                AI_CHAT_PATH,
                headers=self._auth_headers(),
                json={
                    "thread_id": "thread-http-1",
                    "message": "Додай витрату 450 грн на таксі за сьогодні",
                },
            )

        self.assertEqual(chat_resp.status, HTTPStatus.OK)
        chat_body = await chat_resp.json()
        self.assertEqual(chat_body["thread_id"], "thread-http-1")
        pending = chat_body["pending_action"]
        self.assertEqual(pending["status"], ACTION_STATUS_PENDING)
        action_id = pending["action_id"]

        # DB still must not contain the expense before explicit confirm.
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count,
        )

        # Invalid payload checks must fail with 400 and leave action pending.
        invalid_payloads: list[dict[str, object]] = [
            {"amount": 0},
            {"amount": -100},
            {"transaction_type": "credit"},
            {"type": "refund"},
            {"date": "invalid-date"},
            {"date": ""},
            {"category": "   "},
            {"category_name": ""},
            {"payload": "not-an-object"},
        ]
        for bad_payload in invalid_payloads:
            bad_resp = await self.client.post(
                f"/api/ai/actions/{action_id}/confirm",
                headers=self._auth_headers(),
                json=bad_payload,
            )
            self.assertEqual(
                bad_resp.status,
                HTTPStatus.BAD_REQUEST,
                msg=f"Expected 400 for {bad_payload}",
            )

        bad_json_resp = await self.client.post(
            f"/api/ai/actions/{action_id}/confirm",
            headers={**self._auth_headers(), "Content-Type": "application/json"},
            data="{invalid-json",
        )
        self.assertEqual(bad_json_resp.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(
            (await bad_json_resp.json())["detail"],
            INVALID_JSON_MESSAGE,
        )

        # Still pending after all validation errors -> valid confirm succeeds.
        confirm_resp = await self.client.post(
            f"/api/ai/actions/{action_id}/confirm",
            headers=self._auth_headers(),
            json={
                "thread_id": "thread-http-1",
                "action_id": action_id,
                "transaction_type": "expense",
                "amount": 450,
                "category_name": "Транспорт",
                "date": "2026-12-01",
                "description": "таксі",
            },
        )
        self.assertEqual(confirm_resp.status, HTTPStatus.OK)
        confirm_body = await confirm_resp.json()
        self.assertEqual(confirm_body["status"], ACTION_STATUS_CONFIRMED)
        self.assertEqual(confirm_body["transaction"]["amount"], 450.0)
        self.assertEqual(confirm_body["transaction"]["category_name"], "Транспорт")
        self.assertEqual(confirm_body["transaction"]["description"], "таксі")
        self.assertEqual(confirm_body["transaction"]["transaction_type"], "expense")
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count + 1,
        )

        # Second confirm and subsequent cancel both return 409 Conflict.
        second_confirm = await self.client.post(
            f"/api/ai/actions/{action_id}/confirm",
            headers=self._auth_headers(),
        )
        self.assertEqual(second_confirm.status, HTTPStatus.CONFLICT)
        self.assertIn("вже підтверджено", (await second_confirm.json())["detail"])

        cancel_after_confirm = await self.client.post(
            f"/api/ai/actions/{action_id}/cancel",
            headers=self._auth_headers(),
        )
        self.assertEqual(cancel_after_confirm.status, HTTPStatus.CONFLICT)
        self.assertIn(
            "вже підтверджено",
            (await cancel_after_confirm.json())["detail"],
        )
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count + 1,
        )

    async def test_cancel_endpoint_and_404_and_db_error_paths(self) -> None:
        initial_tx_count = _count_rows(engine=self.engine, table_name="transactions")

        missing_confirm = await self.client.post(
            "/api/ai/actions/act_nonexistent/confirm",
            headers=self._auth_headers(),
        )
        self.assertEqual(missing_confirm.status, HTTPStatus.NOT_FOUND)

        missing_cancel = await self.client.post(
            "/api/ai/actions/act_nonexistent/cancel",
            headers=self._auth_headers(),
        )
        self.assertEqual(missing_cancel.status, HTTPStatus.NOT_FOUND)

        draft = self.action_store.create_pending_action(
            thread_id="thread-cancel-http",
            payload=PendingActionPayload(
                transaction_type=EXPENSE_TRANSACTION_TYPE,
                amount=Decimal("250.00"),
                category_name="Транспорт",
                transaction_date="2026-12-01",
                created_at=datetime(2026, 12, 1, 12, 0, 0),
                description="метро",
            ),
        )

        bad_cancel_json = await self.client.post(
            f"/api/ai/actions/{draft.action_id}/cancel",
            headers={**self._auth_headers(), "Content-Type": "application/json"},
            data="{broken",
        )
        self.assertEqual(bad_cancel_json.status, HTTPStatus.BAD_REQUEST)

        cancel_resp = await self.client.post(
            f"/api/ai/actions/{draft.action_id}/cancel",
            headers=self._auth_headers(),
            json={"thread_id": "thread-cancel-http", "action_id": draft.action_id},
        )
        self.assertEqual(cancel_resp.status, HTTPStatus.OK)
        cancel_body = await cancel_resp.json()
        self.assertEqual(cancel_body["status"], ACTION_STATUS_CANCELLED)
        self.assertEqual(
            _count_rows(engine=self.engine, table_name="transactions"),
            initial_tx_count,
        )

        confirm_after_cancel = await self.client.post(
            f"/api/ai/actions/{draft.action_id}/confirm",
            headers=self._auth_headers(),
        )
        self.assertEqual(confirm_after_cancel.status, HTTPStatus.CONFLICT)

        # DB failure returns clean 500 without leaking raw exception message.
        with patch.object(
            self.action_store,
            "confirm_action",
            side_effect=SQLAlchemyError("raw internal postgres detail"),
        ):
            db_fail_resp = await self.client.post(
                f"/api/ai/actions/{draft.action_id}/confirm",
                headers=self._auth_headers(),
            )
        self.assertEqual(db_fail_resp.status, HTTPStatus.INTERNAL_SERVER_ERROR)
        db_fail_body = await db_fail_resp.json()
        self.assertNotIn("raw internal postgres detail", db_fail_body["detail"])
