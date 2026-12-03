import asyncio
import json
import logging
import os
from http import HTTPMethod, HTTPStatus
from pathlib import Path
from typing import Any

import psycopg
from aiohttp import web
from aiohttp.typedefs import Handler
from sqlalchemy.exc import SQLAlchemyError

from app.actions import (
    ActionResolutionResult,
    InMemoryPendingActionStore,
    PendingActionConflictError,
    PendingActionNotFoundError,
    PendingActionRecord,
    PendingActionStore,
    PendingActionValidationError,
    PostgresPendingActionStore,
    build_action_cancellation_answer,
    build_action_confirmation_answer,
    serialize_pending_action,
)
from app.ai import (
    GeminiAnalysisError,
    GeminiConfigurationError,
    TransactionAnalysisResult,
    TransactionAnalysisService,
    TransactionLimitExceededError,
)
from app.auth import TOKEN_TTL_SECONDS, AdminAuthService, extract_bearer_token
from app.chat import (
    ChatTurnInput,
    ChatValidationError,
    ProjectChatReply,
    ProjectChatService,
    parse_chat_payload,
)
from app.expenses import (
    CreateTransactionInput,
    DeletedTransaction,
    ExpenseService,
    FinancialSummary,
    TransactionConflictError,
    TransactionNotFoundError,
    TransactionRecord,
    TransactionValidationError,
    parse_optional_transaction_type,
    parse_transaction_filter,
    parse_transaction_id,
    parse_transaction_payload,
)
from app.prompts import PromptTemplateError

AUTH_LOGIN_PATH = "/api/auth/login"
AUTH_SESSION_PATH = "/api/auth/session"
TRANSACTIONS_PATH = "/api/transactions"
TRANSACTION_ITEM_PATH = "/api/transactions/{id}"
SUMMARY_PATH = "/api/summary"
AI_ANALYZE_TRANSACTIONS_PATH = "/api/ai/analyze-transactions"
AI_CHAT_PATH = "/api/ai/chat"
AI_ACTION_CONFIRM_PATH = "/api/ai/actions/{action_id}/confirm"
AI_ACTION_CANCEL_PATH = "/api/ai/actions/{action_id}/cancel"
HEALTH_PATH = "/health"
ROOT_PATH = "/"
SPA_FALLBACK_PATH = "/{tail:.*}"
API_ROOT_PATH = "/api"
API_PATH_PREFIX = "/api/"
ASSETS_PATH_PREFIX = "assets/"
DEFAULT_API_HOST = (
    "0.0.0.0"  # Bind all interfaces for local, Docker, and Render access.
)
DEFAULT_API_PORT = 8000  # Default HTTP port when neither API_PORT nor PORT is set.
API_HOST_VARIABLE = "API_HOST"
API_PORT_VARIABLE = "API_PORT"
RENDER_PORT_VARIABLE = "PORT"  # Render injects the public HTTP port via PORT.
MIN_TCP_PORT = 1
MAX_TCP_PORT = 65535
FRONTEND_DIST_VARIABLE = "FRONTEND_DIST_DIR"
DEFAULT_FRONTEND_DIST_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"
INDEX_HTML_FILENAME = "index.html"
SPA_HTML_HEADERS = {"Cache-Control": "no-cache"}
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
}
INVALID_JSON_MESSAGE = "Некоректний JSON у тілі запиту."
PASSWORD_REQUIRED_MESSAGE = "Введіть пароль адміністратора."
INVALID_PASSWORD_MESSAGE = "Невірний пароль адміністратора."
UNAUTHORIZED_MESSAGE = "Потрібна авторизація. Введіть пароль адміністратора."
AI_CONFIG_ERROR_MESSAGE = (
    "AI-аналіз недоступний: перевірте налаштування GEMINI_API_KEY."
)
CHAT_STORAGE_ERROR_MESSAGE = "Failed to load or save chat history."
ACTION_STORAGE_ERROR_MESSAGE = "Failed to process AI pending action."
CREATE_TRANSACTION_ERROR_MESSAGE = "Failed to save transaction."
DELETE_TRANSACTION_ERROR_MESSAGE = "Failed to delete transaction."
DATABASE_ERROR_MESSAGE = "Failed to fetch transactions."
SUMMARY_ERROR_MESSAGE = "Failed to fetch summary."
EXPENSE_SERVICE_KEY: web.AppKey[ExpenseService] = web.AppKey(
    "expense_service",
    ExpenseService,
)
AUTH_SERVICE_KEY: web.AppKey[AdminAuthService] = web.AppKey(
    "auth_service",
    AdminAuthService,
)
ANALYSIS_SERVICE_KEY: web.AppKey[TransactionAnalysisService] = web.AppKey(
    "analysis_service",
    TransactionAnalysisService,
)
CHAT_SERVICE_KEY: web.AppKey[ProjectChatService] = web.AppKey(
    "chat_service",
    ProjectChatService,
)
PENDING_ACTION_STORE_KEY: web.AppKey[Any] = web.AppKey(
    "pending_action_store",
)
HAS_FRONTEND_SPA_KEY: web.AppKey[bool] = web.AppKey(
    "has_frontend_spa",
    bool,
)
PUBLIC_PATHS = frozenset({AUTH_LOGIN_PATH, HEALTH_PATH})
LOGGER = logging.getLogger(__name__)


async def start_api_server(
    *,
    expense_service: ExpenseService,
    auth_service: AdminAuthService,
    analysis_service: TransactionAnalysisService | None = None,
    chat_service: ProjectChatService | None = None,
    pending_action_store: PendingActionStore | None = None,
    frontend_dist_dir: Path | None = None,
    host: str = DEFAULT_API_HOST,
    port: int = DEFAULT_API_PORT,
) -> web.AppRunner:
    app = create_api_app(
        expense_service=expense_service,
        auth_service=auth_service,
        analysis_service=analysis_service,
        chat_service=chat_service,
        pending_action_store=pending_action_store,
        frontend_dist_dir=frontend_dist_dir,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(
        runner=runner,
        host=host,
        port=port,
    )
    await site.start()
    LOGGER.info(
        "API server started",
        extra={"host": host, "port": port},
    )
    return runner


def create_api_app(
    *,
    expense_service: ExpenseService,
    auth_service: AdminAuthService,
    analysis_service: TransactionAnalysisService | None = None,
    chat_service: ProjectChatService | None = None,
    pending_action_store: PendingActionStore | None = None,
    frontend_dist_dir: Path | None = None,
) -> web.Application:
    resolved_action_store = _resolve_pending_action_store(
        expense_service=expense_service,
        chat_service=chat_service,
        pending_action_store=pending_action_store,
    )
    resolved_chat_service = chat_service or ProjectChatService(
        expense_service=expense_service,
        pending_action_store=resolved_action_store,
    )
    app = web.Application(middlewares=[require_admin_auth_middleware])
    app[EXPENSE_SERVICE_KEY] = expense_service
    app[AUTH_SERVICE_KEY] = auth_service
    app[ANALYSIS_SERVICE_KEY] = analysis_service or TransactionAnalysisService()
    app[CHAT_SERVICE_KEY] = resolved_chat_service
    app[PENDING_ACTION_STORE_KEY] = resolved_action_store
    app.router.add_get(HEALTH_PATH, handle_health)
    app.router.add_options(HEALTH_PATH, handle_cors_preflight)
    app.router.add_post(AUTH_LOGIN_PATH, handle_login)
    app.router.add_options(AUTH_LOGIN_PATH, handle_cors_preflight)
    app.router.add_get(AUTH_SESSION_PATH, handle_session_check)
    app.router.add_options(AUTH_SESSION_PATH, handle_cors_preflight)
    app.router.add_get(TRANSACTIONS_PATH, handle_get_transactions)
    app.router.add_post(TRANSACTIONS_PATH, handle_create_transaction)
    app.router.add_options(TRANSACTIONS_PATH, handle_cors_preflight)
    app.router.add_delete(TRANSACTION_ITEM_PATH, handle_delete_transaction)
    app.router.add_options(TRANSACTION_ITEM_PATH, handle_cors_preflight)
    app.router.add_get(SUMMARY_PATH, handle_get_summary)
    app.router.add_options(SUMMARY_PATH, handle_cors_preflight)
    app.router.add_post(
        AI_ANALYZE_TRANSACTIONS_PATH,
        handle_analyze_transactions,
    )
    app.router.add_options(
        AI_ANALYZE_TRANSACTIONS_PATH,
        handle_cors_preflight,
    )
    app.router.add_post(AI_CHAT_PATH, handle_chat)
    app.router.add_options(AI_CHAT_PATH, handle_cors_preflight)
    app.router.add_post(AI_ACTION_CONFIRM_PATH, handle_confirm_action)
    app.router.add_options(AI_ACTION_CONFIRM_PATH, handle_cors_preflight)
    app.router.add_post(AI_ACTION_CANCEL_PATH, handle_cancel_action)
    app.router.add_options(AI_ACTION_CANCEL_PATH, handle_cors_preflight)

    resolved_dist_dir = _resolve_frontend_dist_dir(frontend_dist_dir=frontend_dist_dir)
    app[HAS_FRONTEND_SPA_KEY] = resolved_dist_dir is not None
    if resolved_dist_dir is not None:
        _register_frontend_routes(app=app, dist_dir=resolved_dist_dir)

    return app


@web.middleware
async def require_admin_auth_middleware(
    request: web.Request,
    handler: Handler,
) -> web.StreamResponse:
    is_preflight = request.method == HTTPMethod.OPTIONS
    is_public_route = request.path in PUBLIC_PATHS
    is_api_route = request.path == API_ROOT_PATH or request.path.startswith(
        API_PATH_PREFIX,
    )
    has_frontend_spa = request.app.get(HAS_FRONTEND_SPA_KEY, False)
    is_public_frontend_read = (
        has_frontend_spa
        and not is_api_route
        and request.method in {HTTPMethod.GET, HTTPMethod.HEAD}
    )
    if is_preflight or is_public_route or is_public_frontend_read:
        return await handler(request)

    token = extract_bearer_token(request.headers.get("Authorization"))
    auth_service = request.app[AUTH_SERVICE_KEY]
    if token is None or not auth_service.verify_token(token):
        return web.json_response(
            data={"detail": UNAUTHORIZED_MESSAGE},
            status=HTTPStatus.UNAUTHORIZED,
            headers=CORS_HEADERS,
        )

    return await handler(request)


async def handle_login(request: web.Request) -> web.Response:
    try:
        raw_payload: object = await request.json()
    except ValueError:
        return web.json_response(
            data={"detail": INVALID_JSON_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    if not isinstance(raw_payload, dict):
        return web.json_response(
            data={"detail": PASSWORD_REQUIRED_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    raw_password = raw_payload.get("password")
    if not isinstance(raw_password, str) or not raw_password:
        return web.json_response(
            data={"detail": PASSWORD_REQUIRED_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    auth_service = request.app[AUTH_SERVICE_KEY]
    if not auth_service.verify_password(raw_password):
        LOGGER.warning("Admin login rejected: invalid password")
        return web.json_response(
            data={"detail": INVALID_PASSWORD_MESSAGE},
            status=HTTPStatus.UNAUTHORIZED,
            headers=CORS_HEADERS,
        )

    return web.json_response(
        data={
            "token": auth_service.issue_token(),
            "expires_in": TOKEN_TTL_SECONDS,
        },
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_session_check(request: web.Request) -> web.Response:
    return web.json_response(
        data={"authenticated": True},
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_cors_preflight(request: web.Request) -> web.Response:
    return web.Response(
        status=HTTPStatus.NO_CONTENT,
        headers=CORS_HEADERS,
    )


async def handle_get_transactions(request: web.Request) -> web.Response:
    raw_type = request.query.get("type")
    try:
        transaction_type = parse_transaction_filter(raw_type)
    except TransactionValidationError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        transactions: list[TransactionRecord] = await asyncio.to_thread(
            expense_service.list_transactions,
            transaction_type=transaction_type,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Transactions fetch failed",
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": DATABASE_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )

    payload: list[dict[str, int | float | str | None]] = [
        _serialize_transaction(transaction) for transaction in transactions
    ]
    return web.json_response(
        data=payload,
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_create_transaction(request: web.Request) -> web.Response:
    try:
        raw_payload: object = await request.json()
    except ValueError:
        return web.json_response(
            data={"detail": INVALID_JSON_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    try:
        transaction_input: CreateTransactionInput = parse_transaction_payload(
            raw_payload,
        )
    except TransactionValidationError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        created_transaction: TransactionRecord = await asyncio.to_thread(
            expense_service.create_transaction,
            transaction=transaction_input,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Transaction creation failed",
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": CREATE_TRANSACTION_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )

    return web.json_response(
        data=_serialize_transaction(created_transaction),
        status=HTTPStatus.CREATED,
        headers=CORS_HEADERS,
    )


async def handle_delete_transaction(request: web.Request) -> web.Response:
    raw_id = request.match_info.get("id")
    raw_type = request.query.get("type")
    try:
        transaction_id = parse_transaction_id(raw_id)
        transaction_type = parse_optional_transaction_type(raw_type)
    except TransactionValidationError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        deleted_transaction: DeletedTransaction = await asyncio.to_thread(
            expense_service.delete_transaction,
            transaction_id=transaction_id,
            transaction_type=transaction_type,
        )
    except TransactionNotFoundError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.NOT_FOUND,
            headers=CORS_HEADERS,
        )
    except TransactionConflictError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.CONFLICT,
            headers=CORS_HEADERS,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Transaction deletion failed",
            extra={
                "transaction_id": transaction_id,
                "error_type": type(error).__name__,
            },
        )
        return web.json_response(
            data={"detail": DELETE_TRANSACTION_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )

    return web.json_response(
        data={
            "deleted_id": deleted_transaction.id,
            "transaction_type": deleted_transaction.transaction_type,
        },
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


def _serialize_transaction(
    transaction: TransactionRecord,
) -> dict[str, int | float | str | None]:
    return {
        "id": transaction.id,
        "user_id": transaction.user_id,
        "telegram_id": transaction.telegram_id,
        "category_id": transaction.category_id,
        "category_name": transaction.category_name,
        "transaction_type": transaction.transaction_type,
        "amount": float(transaction.amount),
        "description": transaction.description,
        "created_at": transaction.created_at.isoformat(),
    }


async def handle_get_summary(request: web.Request) -> web.Response:
    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        summary: FinancialSummary = await asyncio.to_thread(
            expense_service.get_summary,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Summary fetch failed",
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": SUMMARY_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )

    return web.json_response(
        data=_serialize_summary(summary),
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


def _serialize_summary(summary: FinancialSummary) -> dict[str, float]:
    return {
        "total_income": float(summary.total_income),
        "total_expense": float(summary.total_expense),
        "balance": float(summary.balance),
    }


async def handle_analyze_transactions(request: web.Request) -> web.Response:
    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        transactions: list[TransactionRecord] = await asyncio.to_thread(
            expense_service.list_transactions,
        )
    except SQLAlchemyError as error:
        LOGGER.warning(
            "Transactions fetch for AI analysis failed",
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": DATABASE_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )

    analysis_service = request.app[ANALYSIS_SERVICE_KEY]
    try:
        analysis: TransactionAnalysisResult = await asyncio.to_thread(
            analysis_service.analyze_transactions,
            transactions=transactions,
        )
    except TransactionLimitExceededError as error:
        LOGGER.warning(
            "AI analysis skipped due to transaction limit",
            extra={"transaction_count": len(transactions)},
        )
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )
    except (
        GeminiConfigurationError,
        GeminiAnalysisError,
        PromptTemplateError,
    ) as error:
        return _ai_error_response(
            error=error,
            context_label="AI analysis",
        )

    return web.json_response(
        data=_serialize_transaction_analysis(analysis),
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_chat(request: web.Request) -> web.Response:
    """Handle POST /api/ai/chat with per-thread conversation history."""
    try:
        raw_payload: object = await request.json()
    except ValueError:
        return web.json_response(
            data={"detail": INVALID_JSON_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    try:
        chat_input: ChatTurnInput = parse_chat_payload(raw_payload)
    except ChatValidationError as error:
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    chat_service = request.app[CHAT_SERVICE_KEY]
    try:
        reply: ProjectChatReply = await asyncio.to_thread(
            chat_service.answer_message,
            chat_input=chat_input,
        )
    except (SQLAlchemyError, psycopg.Error) as error:
        LOGGER.warning(
            "AI chat DB or checkpointer operation failed",
            extra={
                "error_type": type(error).__name__,
                "thread_id": chat_input.thread_id,
            },
        )
        return web.json_response(
            data={"detail": CHAT_STORAGE_ERROR_MESSAGE},
            status=HTTPStatus.INTERNAL_SERVER_ERROR,
            headers=CORS_HEADERS,
        )
    except (
        GeminiConfigurationError,
        GeminiAnalysisError,
        PromptTemplateError,
    ) as error:
        return _ai_error_response(
            error=error,
            context_label="AI chat",
        )

    response_payload: dict[str, object] = {
        "answer": reply.answer,
        "thread_id": reply.thread_id,
    }
    if reply.pending_action is not None:
        response_payload["pending_action"] = reply.pending_action

    return web.json_response(
        data=response_payload,
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_confirm_action(request: web.Request) -> web.Response:
    """Validate and confirm a pending AI action, saving the resulting transaction."""
    action_id = request.match_info.get("action_id", "")
    try:
        raw_payload = await _read_optional_json_body(request)
    except ValueError:
        return web.json_response(
            data={"detail": INVALID_JSON_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    action_store: PendingActionStore = request.app[PENDING_ACTION_STORE_KEY]
    expense_service = request.app[EXPENSE_SERVICE_KEY]
    try:
        result: ActionResolutionResult = await asyncio.to_thread(
            action_store.confirm_action,
            action_id=action_id,
            expense_service=expense_service,
            payload_override=raw_payload,
        )
    except (
        PendingActionValidationError,
        PendingActionNotFoundError,
        PendingActionConflictError,
        SQLAlchemyError,
    ) as error:
        return _pending_action_error_response(
            error=error,
            action_id=action_id,
            action_label="confirm",
        )

    response_data: dict[str, object] = {
        "action_id": result.action.action_id,
        "thread_id": result.action.thread_id,
        "status": result.action.status,
        "action_type": result.action.action_type,
        "answer": build_action_confirmation_answer(action=result.action),
        "pending_action": serialize_pending_action(result.action),
    }
    if result.created_transaction is not None:
        response_data["transaction"] = _serialize_transaction(
            result.created_transaction,
        )

    return web.json_response(
        data=response_data,
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


async def handle_cancel_action(request: web.Request) -> web.Response:
    """Cancel a pending AI action without persisting any transaction."""
    action_id = request.match_info.get("action_id", "")
    try:
        await _read_optional_json_body(request)
    except ValueError:
        return web.json_response(
            data={"detail": INVALID_JSON_MESSAGE},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )

    action_store: PendingActionStore = request.app[PENDING_ACTION_STORE_KEY]
    try:
        cancelled_action: PendingActionRecord = await asyncio.to_thread(
            action_store.cancel_action,
            action_id=action_id,
        )
    except (
        PendingActionValidationError,
        PendingActionNotFoundError,
        PendingActionConflictError,
        SQLAlchemyError,
    ) as error:
        return _pending_action_error_response(
            error=error,
            action_id=action_id,
            action_label="cancel",
        )

    return web.json_response(
        data={
            "action_id": cancelled_action.action_id,
            "thread_id": cancelled_action.thread_id,
            "status": cancelled_action.status,
            "action_type": cancelled_action.action_type,
            "answer": build_action_cancellation_answer(action=cancelled_action),
            "pending_action": serialize_pending_action(cancelled_action),
        },
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


def _resolve_pending_action_store(
    *,
    expense_service: ExpenseService,
    chat_service: ProjectChatService | None,
    pending_action_store: PendingActionStore | None,
) -> PendingActionStore:
    if pending_action_store is not None:
        return pending_action_store
    if chat_service is not None:
        return chat_service.pending_action_store
    engine = getattr(expense_service, "engine", None)
    if engine is not None:
        return PostgresPendingActionStore(engine)
    return InMemoryPendingActionStore()


async def _read_optional_json_body(request: web.Request) -> object | None:
    raw_bytes = await request.read()
    if not raw_bytes.strip():
        return None
    return json.loads(raw_bytes.decode("utf-8"))


def _pending_action_error_response(
    *,
    error: Exception,
    action_id: str,
    action_label: str,
) -> web.Response:
    if isinstance(error, PendingActionValidationError):
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.BAD_REQUEST,
            headers=CORS_HEADERS,
        )
    if isinstance(error, PendingActionNotFoundError):
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.NOT_FOUND,
            headers=CORS_HEADERS,
        )
    if isinstance(error, PendingActionConflictError):
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.CONFLICT,
            headers=CORS_HEADERS,
        )

    LOGGER.warning(
        "AI pending action %s failed",
        action_label,
        extra={
            "error_type": type(error).__name__,
            "action_id": action_id,
        },
    )
    return web.json_response(
        data={"detail": ACTION_STORAGE_ERROR_MESSAGE},
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        headers=CORS_HEADERS,
    )


def _ai_error_response(
    *,
    error: Exception,
    context_label: str,
) -> web.Response:
    if isinstance(error, GeminiConfigurationError):
        LOGGER.warning(
            "%s failed due to Gemini configuration",
            context_label,
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": AI_CONFIG_ERROR_MESSAGE},
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            headers=CORS_HEADERS,
        )

    if isinstance(error, GeminiAnalysisError):
        LOGGER.warning(
            "%s failed across all fallback models",
            context_label,
            extra={"error_type": type(error).__name__},
        )
        return web.json_response(
            data={"detail": str(error)},
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            headers=CORS_HEADERS,
        )

    LOGGER.error(
        "%s prompt template loading failed",
        context_label,
        extra={"error_type": type(error).__name__},
    )
    return web.json_response(
        data={"detail": "Помилка конфігурації AI-промпта на сервері."},
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        headers=CORS_HEADERS,
    )


def _serialize_transaction_analysis(
    analysis: TransactionAnalysisResult,
) -> dict[str, str | list[str]]:
    return {
        "summary": analysis.summary,
        "top_expense_categories": analysis.top_expense_categories,
        "risks": analysis.risks,
        "advice": analysis.advice,
    }


async def handle_health(request: web.Request) -> web.Response:
    """Expose a lightweight unauthenticated liveness endpoint for Render health checks."""
    return web.json_response(
        data={"status": "ok"},
        status=HTTPStatus.OK,
        headers=CORS_HEADERS,
    )


def _resolve_frontend_dist_dir(*, frontend_dist_dir: Path | None) -> Path | None:
    if frontend_dist_dir is not None:
        candidate = frontend_dist_dir
    else:
        raw_env_dir = os.getenv(FRONTEND_DIST_VARIABLE, "").strip()
        candidate = Path(raw_env_dir) if raw_env_dir else DEFAULT_FRONTEND_DIST_DIR

    index_file = candidate / INDEX_HTML_FILENAME
    return candidate.resolve() if index_file.is_file() else None


def _resolve_static_file(
    *,
    root_dir: Path,
    raw_relative_path: str,
) -> Path | None:
    cleaned_path = raw_relative_path.lstrip("/")
    if not cleaned_path:
        return root_dir / INDEX_HTML_FILENAME

    path_parts = Path(cleaned_path).parts
    if ".." in path_parts:
        return None

    candidate = (root_dir / cleaned_path).resolve()
    if not candidate.is_relative_to(root_dir) or not candidate.is_file():
        return None
    return candidate


def _register_frontend_routes(
    *,
    app: web.Application,
    dist_dir: Path,
) -> None:
    async def handle_frontend_spa(request: web.Request) -> web.StreamResponse:
        if request.path == API_ROOT_PATH or request.path.startswith(API_PATH_PREFIX):
            return web.json_response(
                data={"detail": "Not found"},
                status=HTTPStatus.NOT_FOUND,
                headers=CORS_HEADERS,
            )

        raw_tail = request.match_info.get("tail", "")
        if ".." in raw_tail:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        resolved_asset = _resolve_static_file(
            root_dir=dist_dir,
            raw_relative_path=raw_tail,
        )
        if resolved_asset is not None:
            headers = (
                SPA_HTML_HEADERS if resolved_asset.name == INDEX_HTML_FILENAME else None
            )
            return web.FileResponse(path=resolved_asset, headers=headers)

        if raw_tail.lstrip("/").startswith(ASSETS_PATH_PREFIX):
            return web.Response(status=HTTPStatus.NOT_FOUND)

        return web.FileResponse(
            path=dist_dir / INDEX_HTML_FILENAME,
            headers=SPA_HTML_HEADERS,
        )

    app.router.add_get(ROOT_PATH, handle_frontend_spa)
    app.router.add_get(SPA_FALLBACK_PATH, handle_frontend_spa)


def resolve_api_address() -> tuple[str, int]:
    """Resolve bind host and port from API_PORT or Render's injected PORT."""
    host = os.getenv(API_HOST_VARIABLE, DEFAULT_API_HOST).strip() or DEFAULT_API_HOST
    raw_port = (
        os.getenv(API_PORT_VARIABLE, "").strip()
        or os.getenv(RENDER_PORT_VARIABLE, "").strip()
        or str(DEFAULT_API_PORT)
    )
    try:
        port = int(raw_port)
    except ValueError:
        raise ValueError(f"Invalid server port value: {raw_port!r}") from None

    is_port_in_range = MIN_TCP_PORT <= port <= MAX_TCP_PORT
    if not is_port_in_range:
        raise ValueError(
            f"Server port must be between {MIN_TCP_PORT} and {MAX_TCP_PORT}.",
        )
    return host, port
