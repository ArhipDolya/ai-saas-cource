from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from sqlalchemy import Engine, select
from sqlalchemy.engine import Connection, Row

from app.expenses import (
    CreateTransactionInput,
    ExpenseService,
    TransactionConflictError,
    TransactionNotFoundError,
    TransactionRecord,
    TransactionValidationError,
    parse_strict_transaction_date,
    parse_transaction_amount,
    parse_transaction_category,
    parse_transaction_description,
    parse_transaction_id,
)
from app.models import (
    ACTION_ID_MAX_LENGTH,
    ACTION_STATUS_CANCELLED,
    ACTION_STATUS_CONFIRMED,
    ACTION_STATUS_PENDING,
    ACTION_TYPE_CREATE_TRANSACTION,
    ACTION_TYPE_UPDATE_CATEGORY,
    AI_PENDING_ACTIONS,
    ALLOWED_ACTION_TYPES,
    EXPENSE_TRANSACTION_TYPE,
    INCOME_TRANSACTION_TYPE,
    THREAD_ID_MAX_LENGTH,
)

PENDING_ACTION_ID_PREFIX = "act_"
SQLITE_DIALECT_NAME = "sqlite"
INVALID_ACTION_ID_MESSAGE = "Некоректний ідентифікатор дії (action_id)."
ACTION_NOT_FOUND_MESSAGE = "Запропоновану дію з таким action_id не знайдено."
ACTION_ALREADY_CONFIRMED_MESSAGE = "Цю дію вже підтверджено."
ACTION_ALREADY_CANCELLED_MESSAGE = "Цю дію вже скасовано."
ACTION_NOT_PENDING_MESSAGE = "Дія більше не перебуває у статусі очікування (pending)."
INVALID_ACTION_PAYLOAD_OBJECT_MESSAGE = "Очікується JSON-об'єкт з параметрами дії."
INVALID_ACTION_TYPE_MESSAGE = (
    "Неприпустимий тип операції. Дозволено лише: витрата (expense) або дохід (income)."
)
UNSUPPORTED_PENDING_ACTION_TYPE_MESSAGE = "Непідтримуваний тип запропонованої дії."
UNCHANGED_CATEGORY_MESSAGE = (
    "Нова категорія збігається з поточною категорією транзакції."
)
OLD_CATEGORY_MISMATCH_MESSAGE = (
    "Поточна категорія транзакції відрізняється від вказаної в чернетці."
)

TRANSACTION_TYPE_ALIASES: dict[str, str] = {
    EXPENSE_TRANSACTION_TYPE: EXPENSE_TRANSACTION_TYPE,
    INCOME_TRANSACTION_TYPE: INCOME_TRANSACTION_TYPE,
    "витрата": EXPENSE_TRANSACTION_TYPE,
    "дохід": INCOME_TRANSACTION_TYPE,
}

RELATIVE_TODAY_TOKENS: frozenset[str] = frozenset({"today", "сьогодні"})
RELATIVE_YESTERDAY_TOKENS: frozenset[str] = frozenset({"yesterday", "вчора"})


class PendingActionValidationError(TransactionValidationError):
    """Raised when an AI pending action identifier or payload fails validation."""


class PendingActionNotFoundError(Exception):
    """Raised when no AI pending action exists for the requested action_id."""


class PendingActionConflictError(Exception):
    """Raised when attempting to resolve a pending action whose status is not pending."""


@dataclass(frozen=True, kw_only=True)
class PendingActionPayload:
    """Validated payload for executing an AI pending action once confirmed."""

    transaction_type: str
    action_type: str = ACTION_TYPE_CREATE_TRANSACTION
    amount: Decimal | None = None
    category_name: str | None = None
    transaction_date: str | None = None
    created_at: datetime | None = None
    description: str | None = None
    target_transaction_id: int | None = None
    old_category_name: str | None = None
    new_category_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class PendingActionRecord:
    """Persisted draft action proposed by the AI assistant."""

    action_id: str
    thread_id: str
    action_type: str
    status: str
    transaction_type: str
    amount: Decimal | None
    category_name: str | None
    transaction_date: str | None
    description: str | None
    created_transaction_id: int | None
    created_at: datetime
    resolved_at: datetime | None
    target_transaction_id: int | None = None
    old_category_name: str | None = None
    new_category_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class ActionResolutionResult:
    """Outcome of confirming a pending action."""

    action: PendingActionRecord
    created_transaction: TransactionRecord | None = None


class PendingActionStore(Protocol):
    """Contract for creating, reading, confirming, and cancelling AI pending actions."""

    def create_pending_action(
        self,
        *,
        thread_id: str,
        payload: PendingActionPayload,
        action_id: str | None = None,
    ) -> PendingActionRecord:
        """Persist a newly proposed pending action with status 'pending'."""
        ...

    def get_action(self, *, action_id: str) -> PendingActionRecord | None:
        """Return a pending action record by id, or None if absent."""
        ...

    def confirm_action(
        self,
        *,
        action_id: str,
        expense_service: ExpenseService,
        payload_override: object | None = None,
    ) -> ActionResolutionResult:
        """Validate payload, atomically confirm pending action, and save transaction."""
        ...

    def cancel_action(self, *, action_id: str) -> PendingActionRecord:
        """Atomically mark a pending action as cancelled without writing transactions."""
        ...


def parse_action_id(raw_action_id: object) -> str:
    """Validate and normalize an action identifier."""
    if not isinstance(raw_action_id, str):
        raise PendingActionValidationError(INVALID_ACTION_ID_MESSAGE)

    normalized_action_id = raw_action_id.strip()
    has_whitespace = any(char.isspace() for char in normalized_action_id)
    is_invalid = (
        not normalized_action_id
        or has_whitespace
        or "/" in normalized_action_id
        or len(normalized_action_id) > ACTION_ID_MAX_LENGTH
    )
    if is_invalid:
        raise PendingActionValidationError(INVALID_ACTION_ID_MESSAGE)
    return normalized_action_id


def parse_action_transaction_type(raw_type: object) -> str:
    """Validate that transaction type is strictly expense (витрата) or income (дохід)."""
    if not isinstance(raw_type, str):
        raise PendingActionValidationError(INVALID_ACTION_TYPE_MESSAGE)

    normalized_key = raw_type.strip().lower()
    resolved_type = TRANSACTION_TYPE_ALIASES.get(normalized_key)
    if resolved_type is None:
        raise PendingActionValidationError(INVALID_ACTION_TYPE_MESSAGE)
    return resolved_type


def resolve_draft_date_input(
    raw_date: object,
    *,
    reference_now: datetime | None = None,
) -> str:
    """Resolve optional or relative draft dates into canonical YYYY-MM-DD strings."""
    current_date = (reference_now or datetime.now()).date()
    if raw_date is None:
        return current_date.isoformat()
    if not isinstance(raw_date, str):
        raise PendingActionValidationError(
            "Дата чернетки має бути рядком у форматі YYYY-MM-DD або 'сьогодні'.",
        )

    normalized_text = raw_date.strip()
    if not normalized_text or normalized_text.lower() in RELATIVE_TODAY_TOKENS:
        return current_date.isoformat()
    if normalized_text.lower() in RELATIVE_YESTERDAY_TOKENS:
        return (current_date - timedelta(days=1)).isoformat()

    try:
        parsed_datetime = parse_strict_transaction_date(normalized_text)
    except TransactionValidationError as error:
        raise PendingActionValidationError(str(error)) from None
    return parsed_datetime.date().isoformat()


def validate_pending_action_payload(
    *,
    raw_transaction_type: object,
    raw_amount: object,
    raw_category: object,
    raw_date: object,
    raw_description: object = None,
) -> PendingActionPayload:
    """Strictly validate action payload before confirmation or persistence."""
    try:
        transaction_type = parse_action_transaction_type(raw_transaction_type)
        amount = parse_transaction_amount(raw_amount)
        category_name = parse_transaction_category(raw_category)
        created_at = parse_strict_transaction_date(raw_date)
        description = parse_transaction_description(raw_description)
    except PendingActionValidationError:
        raise
    except TransactionValidationError as error:
        raise PendingActionValidationError(str(error)) from None

    return PendingActionPayload(
        transaction_type=transaction_type,
        amount=amount,
        category_name=category_name,
        transaction_date=created_at.date().isoformat(),
        created_at=created_at,
        description=description,
    )


def validate_update_category_action_payload(
    *,
    raw_transaction_id: object,
    raw_new_category: object,
    raw_transaction_type: object = None,
    raw_old_category: object = None,
    expense_service: ExpenseService,
    connection: Connection | None = None,
) -> PendingActionPayload:
    """Validate an update_category draft against the authoritative database record."""
    try:
        transaction_id = parse_transaction_id(raw_transaction_id)
        new_category = parse_transaction_category(raw_new_category)
        filter_type: str | None = None
        if raw_transaction_type is not None and (
            not isinstance(raw_transaction_type, str) or raw_transaction_type.strip()
        ):
            filter_type = parse_action_transaction_type(raw_transaction_type)
        current_tx = expense_service.get_transaction_by_id(
            transaction_id=transaction_id,
            transaction_type=filter_type,
            connection=connection,
        )
    except PendingActionValidationError:
        raise
    except TransactionValidationError as error:
        raise PendingActionValidationError(str(error)) from None
    except TransactionNotFoundError as error:
        raise PendingActionNotFoundError(str(error)) from None
    except TransactionConflictError as error:
        raise PendingActionConflictError(str(error)) from None

    if raw_old_category is not None:
        normalized_old = (
            " ".join(raw_old_category.split())
            if isinstance(raw_old_category, str)
            else ""
        )
        if not normalized_old:
            raise PendingActionValidationError(OLD_CATEGORY_MISMATCH_MESSAGE)
        if normalized_old != current_tx.category_name:
            raise PendingActionConflictError(OLD_CATEGORY_MISMATCH_MESSAGE)

    if new_category == current_tx.category_name:
        raise PendingActionValidationError(UNCHANGED_CATEGORY_MESSAGE)

    return PendingActionPayload(
        action_type=ACTION_TYPE_UPDATE_CATEGORY,
        transaction_type=current_tx.transaction_type,
        amount=current_tx.amount,
        category_name=new_category,
        transaction_date=current_tx.created_at.date().isoformat(),
        created_at=current_tx.created_at,
        description=current_tx.description,
        target_transaction_id=current_tx.id,
        old_category_name=current_tx.category_name,
        new_category_name=new_category,
    )


def merge_and_validate_confirm_payload(
    *,
    stored_action: PendingActionRecord,
    raw_request_body: object | None,
) -> PendingActionPayload:
    """Merge optional create_transaction payload overrides and validate strictly."""
    override_mapping = _extract_override_mapping(raw_request_body=raw_request_body)
    _validate_override_action_type(
        override_mapping=override_mapping,
        expected_action_type=stored_action.action_type,
    )

    has_type, provided_type = _pick_present_field(
        mapping=override_mapping,
        keys=("transaction_type", "type"),
    )
    has_amount, provided_amount = _pick_present_field(
        mapping=override_mapping,
        keys=("amount",),
    )
    has_category, provided_category = _pick_present_field(
        mapping=override_mapping,
        keys=("category_name", "category"),
    )
    has_date, provided_date = _pick_present_field(
        mapping=override_mapping,
        keys=("date", "transaction_date"),
    )
    has_description, provided_description = _pick_present_field(
        mapping=override_mapping,
        keys=("description",),
    )

    return validate_pending_action_payload(
        raw_transaction_type=(
            provided_type if has_type else stored_action.transaction_type
        ),
        raw_amount=provided_amount if has_amount else stored_action.amount,
        raw_category=(
            provided_category if has_category else stored_action.category_name
        ),
        raw_date=provided_date if has_date else stored_action.transaction_date,
        raw_description=(
            provided_description if has_description else stored_action.description
        ),
    )


def merge_and_validate_update_category_confirm_payload(
    *,
    stored_action: PendingActionRecord,
    raw_request_body: object | None,
    expense_service: ExpenseService,
    connection: Connection | None = None,
) -> PendingActionPayload:
    """Merge optional update_category confirm overrides and verify DB state."""
    override_mapping = _extract_override_mapping(raw_request_body=raw_request_body)
    _validate_override_action_type(
        override_mapping=override_mapping,
        expected_action_type=ACTION_TYPE_UPDATE_CATEGORY,
    )

    has_tx_id, provided_tx_id = _pick_present_field(
        mapping=override_mapping,
        keys=("transaction_id", "target_transaction_id"),
    )
    has_tx_type, provided_tx_type = _pick_present_field(
        mapping=override_mapping,
        keys=("transaction_type",),
    )
    has_old_cat, provided_old_cat = _pick_present_field(
        mapping=override_mapping,
        keys=("old_category", "old_category_name"),
    )
    has_new_cat, provided_new_cat = _pick_present_field(
        mapping=override_mapping,
        keys=("new_category", "new_category_name", "category_name", "category"),
    )

    return validate_update_category_action_payload(
        raw_transaction_id=(
            provided_tx_id if has_tx_id else stored_action.target_transaction_id
        ),
        raw_new_category=(
            provided_new_cat if has_new_cat else stored_action.new_category_name
        ),
        raw_transaction_type=(
            provided_tx_type if has_tx_type else stored_action.transaction_type
        ),
        raw_old_category=(
            provided_old_cat if has_old_cat else stored_action.old_category_name
        ),
        expense_service=expense_service,
        connection=connection,
    )


def build_action_confirmation_answer(*, action: PendingActionRecord) -> str:
    """Build a concise Ukrainian confirmation message for the confirmed action."""
    if action.action_type == ACTION_TYPE_UPDATE_CATEGORY:
        return (
            f"Підтверджено! Категорію операції #{action.target_transaction_id} "
            f"змінено з «{action.old_category_name}» на «{action.new_category_name}»."
        )

    operation_label = (
        "дохід" if action.transaction_type == INCOME_TRANSACTION_TYPE else "витрату"
    )
    return (
        f"Підтверджено! Додано {operation_label} "
        f"{action.amount:.2f} грн ({action.category_name}, {action.transaction_date})."
    )


def build_action_cancellation_answer(*, action: PendingActionRecord) -> str:
    """Build a concise Ukrainian cancellation message for the cancelled action."""
    if action.action_type == ACTION_TYPE_UPDATE_CATEGORY:
        return (
            f"Дію скасовано. Категорію операції #{action.target_transaction_id} "
            f"залишено без змін («{action.old_category_name}»)."
        )

    operation_label = (
        "доходу" if action.transaction_type == INCOME_TRANSACTION_TYPE else "витрати"
    )
    return (
        f"Дію скасовано. Чернетку {operation_label} "
        f"{action.amount:.2f} грн ({action.category_name}) не збережено в базу."
    )


def serialize_pending_action(action: PendingActionRecord) -> dict[str, object]:
    """Serialize a pending action record to the JSON API contract."""
    if action.action_type == ACTION_TYPE_UPDATE_CATEGORY:
        return {
            "action_id": action.action_id,
            "thread_id": action.thread_id,
            "type": ACTION_TYPE_UPDATE_CATEGORY,
            "action_type": ACTION_TYPE_UPDATE_CATEGORY,
            "status": action.status,
            "transaction_id": action.target_transaction_id,
            "transaction_type": action.transaction_type,
            "old_category": action.old_category_name,
            "new_category": action.new_category_name,
            "amount": float(action.amount) if action.amount is not None else None,
            "date": action.transaction_date,
            "description": action.description,
        }

    return {
        "action_id": action.action_id,
        "thread_id": action.thread_id,
        "action_type": action.action_type,
        "status": action.status,
        "transaction_type": action.transaction_type,
        "amount": float(action.amount) if action.amount is not None else None,
        "category_name": action.category_name,
        "date": action.transaction_date,
        "description": action.description,
        "created_transaction_id": action.created_transaction_id,
    }


def _validate_override_action_type(
    *,
    override_mapping: dict[str, object],
    expected_action_type: str,
) -> None:
    raw_action_type = override_mapping.get("action_type")
    if raw_action_type is None and expected_action_type == ACTION_TYPE_UPDATE_CATEGORY:
        raw_action_type = override_mapping.get("type")
    if raw_action_type is None:
        return
    is_matching_action_type = (
        isinstance(raw_action_type, str)
        and raw_action_type.strip() == expected_action_type
    )
    if not is_matching_action_type:
        raise PendingActionValidationError(UNSUPPORTED_PENDING_ACTION_TYPE_MESSAGE)


def _validate_stored_action_for_confirm(
    *,
    stored_action: PendingActionRecord,
    raw_request_body: object | None,
    expense_service: ExpenseService,
    connection: Connection | None = None,
) -> PendingActionPayload:
    if stored_action.action_type == ACTION_TYPE_CREATE_TRANSACTION:
        return merge_and_validate_confirm_payload(
            stored_action=stored_action,
            raw_request_body=raw_request_body,
        )
    if stored_action.action_type == ACTION_TYPE_UPDATE_CATEGORY:
        return merge_and_validate_update_category_confirm_payload(
            stored_action=stored_action,
            raw_request_body=raw_request_body,
            expense_service=expense_service,
            connection=connection,
        )
    raise PendingActionValidationError(UNSUPPORTED_PENDING_ACTION_TYPE_MESSAGE)


def _execute_confirmed_action(
    *,
    stored_action: PendingActionRecord,
    validated_payload: PendingActionPayload,
    expense_service: ExpenseService,
    connection: Connection | None = None,
) -> TransactionRecord:
    if validated_payload.action_type == ACTION_TYPE_UPDATE_CATEGORY:
        assert validated_payload.target_transaction_id is not None
        assert validated_payload.new_category_name is not None
        try:
            return expense_service.update_transaction_category(
                transaction_id=validated_payload.target_transaction_id,
                new_category_name=validated_payload.new_category_name,
                transaction_type=validated_payload.transaction_type,
                expected_old_category=stored_action.old_category_name,
                connection=connection,
            )
        except TransactionValidationError as error:
            raise PendingActionValidationError(str(error)) from None
        except TransactionNotFoundError as error:
            raise PendingActionNotFoundError(str(error)) from None
        except TransactionConflictError as error:
            raise PendingActionConflictError(str(error)) from None

    assert validated_payload.amount is not None
    assert validated_payload.category_name is not None
    assert validated_payload.created_at is not None
    return expense_service.create_transaction(
        transaction=CreateTransactionInput(
            transaction_type=validated_payload.transaction_type,
            amount=validated_payload.amount,
            category_name=validated_payload.category_name,
            created_at=validated_payload.created_at,
            description=validated_payload.description,
        ),
        connection=connection,
    )


def _extract_override_mapping(
    *,
    raw_request_body: object | None,
) -> dict[str, object]:
    if raw_request_body is None:
        return {}
    if not isinstance(raw_request_body, dict):
        raise PendingActionValidationError(INVALID_ACTION_PAYLOAD_OBJECT_MESSAGE)

    if "payload" in raw_request_body:
        nested_payload = raw_request_body["payload"]
        if not isinstance(nested_payload, dict):
            raise PendingActionValidationError(
                "Поле payload має бути JSON-об'єктом з даними дії.",
            )
        return dict(nested_payload)

    return dict(raw_request_body)


def _pick_present_field(
    *,
    mapping: dict[str, object],
    keys: tuple[str, ...],
) -> tuple[bool, object]:
    for key in keys:
        if key in mapping:
            return True, mapping[key]
    return False, None


def _raise_conflict_for_status(status: str) -> None:
    if status == ACTION_STATUS_CONFIRMED:
        raise PendingActionConflictError(ACTION_ALREADY_CONFIRMED_MESSAGE)
    if status == ACTION_STATUS_CANCELLED:
        raise PendingActionConflictError(ACTION_ALREADY_CANCELLED_MESSAGE)
    raise PendingActionConflictError(ACTION_NOT_PENDING_MESSAGE)


def _normalize_thread_id(thread_id: str) -> str:
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise PendingActionValidationError("Поле thread_id є обов'язковим.")
    normalized_thread_id = thread_id.strip()
    if len(normalized_thread_id) > THREAD_ID_MAX_LENGTH:
        raise PendingActionValidationError(
            f"thread_id занадто довгий (максимум {THREAD_ID_MAX_LENGTH} символів).",
        )
    return normalized_thread_id


def _row_to_pending_action(row: Row) -> PendingActionRecord:
    return PendingActionRecord(
        action_id=str(row.action_id),
        thread_id=str(row.thread_id),
        action_type=str(row.action_type),
        status=str(row.status),
        transaction_type=str(row.transaction_type),
        amount=Decimal(row.amount) if row.amount is not None else None,
        category_name=str(row.category_name) if row.category_name is not None else None,
        transaction_date=(
            str(row.transaction_date) if row.transaction_date is not None else None
        ),
        description=str(row.description) if row.description is not None else None,
        created_transaction_id=(
            int(row.created_transaction_id)
            if row.created_transaction_id is not None
            else None
        ),
        created_at=row.created_at,
        resolved_at=row.resolved_at,
        target_transaction_id=(
            int(row.target_transaction_id)
            if row.target_transaction_id is not None
            else None
        ),
        old_category_name=(
            str(row.old_category_name) if row.old_category_name is not None else None
        ),
        new_category_name=(
            str(row.new_category_name) if row.new_category_name is not None else None
        ),
    )


class PostgresPendingActionStore:
    """SQLAlchemy-backed store enforcing durable existence, state, and payload invariants."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create_pending_action(
        self,
        *,
        thread_id: str,
        payload: PendingActionPayload,
        action_id: str | None = None,
    ) -> PendingActionRecord:
        normalized_thread_id = _normalize_thread_id(thread_id)
        normalized_action_id = (
            parse_action_id(action_id)
            if action_id is not None
            else f"{PENDING_ACTION_ID_PREFIX}{uuid4().hex}"
        )
        created_at = datetime.now().replace(microsecond=0)
        if payload.action_type not in ALLOWED_ACTION_TYPES:
            raise PendingActionValidationError(UNSUPPORTED_PENDING_ACTION_TYPE_MESSAGE)

        with self._engine.begin() as connection:
            inserted_row = connection.execute(
                AI_PENDING_ACTIONS.insert()
                .values(
                    action_id=normalized_action_id,
                    thread_id=normalized_thread_id,
                    action_type=payload.action_type,
                    status=ACTION_STATUS_PENDING,
                    transaction_type=payload.transaction_type,
                    amount=payload.amount,
                    category_name=payload.category_name,
                    target_transaction_id=payload.target_transaction_id,
                    old_category_name=payload.old_category_name,
                    new_category_name=payload.new_category_name,
                    description=payload.description,
                    transaction_date=payload.transaction_date,
                    created_transaction_id=None,
                    created_at=created_at,
                    resolved_at=None,
                )
                .returning(AI_PENDING_ACTIONS),
            ).one()

        return _row_to_pending_action(inserted_row)

    def get_action(self, *, action_id: str) -> PendingActionRecord | None:
        normalized_action_id = parse_action_id(action_id)
        with self._engine.connect() as connection:
            row = connection.execute(
                select(AI_PENDING_ACTIONS).where(
                    AI_PENDING_ACTIONS.c.action_id == normalized_action_id,
                ),
            ).first()
        return _row_to_pending_action(row) if row is not None else None

    def confirm_action(
        self,
        *,
        action_id: str,
        expense_service: ExpenseService,
        payload_override: object | None = None,
    ) -> ActionResolutionResult:
        normalized_action_id = parse_action_id(action_id)

        with self._engine.begin() as connection:
            query = select(AI_PENDING_ACTIONS).where(
                AI_PENDING_ACTIONS.c.action_id == normalized_action_id,
            )
            if connection.dialect.name != SQLITE_DIALECT_NAME:
                query = query.with_for_update()

            existing_row = connection.execute(query).first()
            if existing_row is None:
                raise PendingActionNotFoundError(ACTION_NOT_FOUND_MESSAGE)

            stored_action = _row_to_pending_action(existing_row)
            if stored_action.status != ACTION_STATUS_PENDING:
                _raise_conflict_for_status(stored_action.status)

            validated_payload = _validate_stored_action_for_confirm(
                stored_action=stored_action,
                raw_request_body=payload_override,
                expense_service=expense_service,
                connection=connection,
            )

            resolved_at = datetime.now().replace(microsecond=0)
            transition_result = connection.execute(
                AI_PENDING_ACTIONS.update()
                .where(
                    AI_PENDING_ACTIONS.c.action_id == normalized_action_id,
                    AI_PENDING_ACTIONS.c.status == ACTION_STATUS_PENDING,
                )
                .values(
                    status=ACTION_STATUS_CONFIRMED,
                    transaction_type=validated_payload.transaction_type,
                    amount=validated_payload.amount,
                    category_name=validated_payload.category_name,
                    target_transaction_id=validated_payload.target_transaction_id,
                    old_category_name=validated_payload.old_category_name,
                    new_category_name=validated_payload.new_category_name,
                    description=validated_payload.description,
                    transaction_date=validated_payload.transaction_date,
                    resolved_at=resolved_at,
                ),
            )
            if transition_result.rowcount != 1:
                raise PendingActionConflictError(ACTION_NOT_PENDING_MESSAGE)

            executed_transaction = _execute_confirmed_action(
                stored_action=stored_action,
                validated_payload=validated_payload,
                expense_service=expense_service,
                connection=connection,
            )
            created_tx_id = (
                executed_transaction.id
                if validated_payload.action_type == ACTION_TYPE_CREATE_TRANSACTION
                else None
            )
            updated_row = connection.execute(
                AI_PENDING_ACTIONS.update()
                .where(AI_PENDING_ACTIONS.c.action_id == normalized_action_id)
                .values(created_transaction_id=created_tx_id)
                .returning(AI_PENDING_ACTIONS),
            ).one()

        return ActionResolutionResult(
            action=_row_to_pending_action(updated_row),
            created_transaction=executed_transaction,
        )

    def cancel_action(self, *, action_id: str) -> PendingActionRecord:
        normalized_action_id = parse_action_id(action_id)

        with self._engine.begin() as connection:
            query = select(AI_PENDING_ACTIONS).where(
                AI_PENDING_ACTIONS.c.action_id == normalized_action_id,
            )
            if connection.dialect.name != SQLITE_DIALECT_NAME:
                query = query.with_for_update()

            existing_row = connection.execute(query).first()
            if existing_row is None:
                raise PendingActionNotFoundError(ACTION_NOT_FOUND_MESSAGE)

            stored_action = _row_to_pending_action(existing_row)
            if stored_action.status != ACTION_STATUS_PENDING:
                _raise_conflict_for_status(stored_action.status)

            resolved_at = datetime.now().replace(microsecond=0)
            updated_row = connection.execute(
                AI_PENDING_ACTIONS.update()
                .where(
                    AI_PENDING_ACTIONS.c.action_id == normalized_action_id,
                    AI_PENDING_ACTIONS.c.status == ACTION_STATUS_PENDING,
                )
                .values(
                    status=ACTION_STATUS_CANCELLED,
                    resolved_at=resolved_at,
                )
                .returning(AI_PENDING_ACTIONS),
            ).first()
            if updated_row is None:
                raise PendingActionConflictError(ACTION_NOT_PENDING_MESSAGE)

        return _row_to_pending_action(updated_row)


class InMemoryPendingActionStore:
    """Thread-safe in-memory store for unit tests that do not mount SQL engines."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._actions: dict[str, PendingActionRecord] = {}

    def create_pending_action(
        self,
        *,
        thread_id: str,
        payload: PendingActionPayload,
        action_id: str | None = None,
    ) -> PendingActionRecord:
        normalized_thread_id = _normalize_thread_id(thread_id)
        normalized_action_id = (
            parse_action_id(action_id)
            if action_id is not None
            else f"{PENDING_ACTION_ID_PREFIX}{uuid4().hex}"
        )
        if payload.action_type not in ALLOWED_ACTION_TYPES:
            raise PendingActionValidationError(UNSUPPORTED_PENDING_ACTION_TYPE_MESSAGE)
        record = PendingActionRecord(
            action_id=normalized_action_id,
            thread_id=normalized_thread_id,
            action_type=payload.action_type,
            status=ACTION_STATUS_PENDING,
            transaction_type=payload.transaction_type,
            amount=payload.amount,
            category_name=payload.category_name,
            transaction_date=payload.transaction_date,
            description=payload.description,
            created_transaction_id=None,
            created_at=datetime.now().replace(microsecond=0),
            resolved_at=None,
            target_transaction_id=payload.target_transaction_id,
            old_category_name=payload.old_category_name,
            new_category_name=payload.new_category_name,
        )
        with self._lock:
            self._actions[normalized_action_id] = record
        return record

    def get_action(self, *, action_id: str) -> PendingActionRecord | None:
        normalized_action_id = parse_action_id(action_id)
        with self._lock:
            return self._actions.get(normalized_action_id)

    def confirm_action(
        self,
        *,
        action_id: str,
        expense_service: ExpenseService,
        payload_override: object | None = None,
    ) -> ActionResolutionResult:
        normalized_action_id = parse_action_id(action_id)
        with self._lock:
            existing_action = self._actions.get(normalized_action_id)
            if existing_action is None:
                raise PendingActionNotFoundError(ACTION_NOT_FOUND_MESSAGE)
            if existing_action.status != ACTION_STATUS_PENDING:
                _raise_conflict_for_status(existing_action.status)

            validated_payload = _validate_stored_action_for_confirm(
                stored_action=existing_action,
                raw_request_body=payload_override,
                expense_service=expense_service,
            )
            executed_transaction = _execute_confirmed_action(
                stored_action=existing_action,
                validated_payload=validated_payload,
                expense_service=expense_service,
            )
            created_tx_id = (
                executed_transaction.id
                if validated_payload.action_type == ACTION_TYPE_CREATE_TRANSACTION
                else None
            )
            updated_action = replace(
                existing_action,
                status=ACTION_STATUS_CONFIRMED,
                transaction_type=validated_payload.transaction_type,
                amount=validated_payload.amount,
                category_name=validated_payload.category_name,
                transaction_date=validated_payload.transaction_date,
                description=validated_payload.description,
                created_transaction_id=created_tx_id,
                resolved_at=datetime.now().replace(microsecond=0),
                target_transaction_id=validated_payload.target_transaction_id,
                old_category_name=validated_payload.old_category_name,
                new_category_name=validated_payload.new_category_name,
            )
            self._actions[normalized_action_id] = updated_action

        return ActionResolutionResult(
            action=updated_action,
            created_transaction=executed_transaction,
        )

    def cancel_action(self, *, action_id: str) -> PendingActionRecord:
        normalized_action_id = parse_action_id(action_id)
        with self._lock:
            existing_action = self._actions.get(normalized_action_id)
            if existing_action is None:
                raise PendingActionNotFoundError(ACTION_NOT_FOUND_MESSAGE)
            if existing_action.status != ACTION_STATUS_PENDING:
                _raise_conflict_for_status(existing_action.status)

            updated_action = replace(
                existing_action,
                status=ACTION_STATUS_CANCELLED,
                created_transaction_id=None,
                resolved_at=datetime.now().replace(microsecond=0),
            )
            self._actions[normalized_action_id] = updated_action

        return updated_action
