from collections.abc import Callable
from datetime import datetime

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from app.actions import (
    PendingActionRecord,
    PendingActionStore,
    resolve_draft_date_input,
    serialize_pending_action,
    validate_pending_action_payload,
    validate_update_category_action_payload,
)
from app.expenses import (
    DEFAULT_FIND_TRANSACTIONS_LIMIT,
    DEFAULT_TOP_EXPENSES_LIMIT,
    MAX_TOP_EXPENSES_LIMIT,
    MIN_TOP_EXPENSES_LIMIT,
    PERIOD_ALL,
    PERIOD_TODAY,
    ExpenseService,
)
from app.models import EXPENSE_TRANSACTION_TYPE, INCOME_TRANSACTION_TYPE

FINANCE_CURRENCY = "UAH"
FIND_TRANSACTIONS_TOOL_NAME = "find_transactions"
PROPOSE_CREATE_TRANSACTION_TOOL_NAME = "propose_create_transaction"
PROPOSE_UPDATE_CATEGORY_TOOL_NAME = "propose_update_category"
PERIOD_FIELD_DESCRIPTION = (
    "Time period filter: 'all', 'today', 'week', '7d', 'month', '30d', 'year', "
    "'YYYY-MM' (e.g. '2026-11'), or 'YYYY-MM-DD:YYYY-MM-DD'."
)


class PeriodToolArgs(BaseModel):
    period: str = Field(
        default=PERIOD_ALL,
        description=PERIOD_FIELD_DESCRIPTION,
    )


class TopExpensesToolArgs(BaseModel):
    period: str = Field(
        default=PERIOD_ALL,
        description=PERIOD_FIELD_DESCRIPTION,
    )
    limit: int = Field(
        default=DEFAULT_TOP_EXPENSES_LIMIT,
        ge=MIN_TOP_EXPENSES_LIMIT,
        le=MAX_TOP_EXPENSES_LIMIT,
        description=(
            f"Maximum number of top expense records to return "
            f"({MIN_TOP_EXPENSES_LIMIT}..{MAX_TOP_EXPENSES_LIMIT})."
        ),
    )


class ProposeTransactionToolArgs(BaseModel):
    transaction_type: str = Field(
        description=(
            "Transaction type: strictly 'expense' (витрата) or 'income' (дохід)."
        ),
    )
    amount: float = Field(
        description="Positive transaction amount in UAH (must be greater than 0).",
    )
    category_name: str = Field(
        description=(
            "Non-empty transaction category name (e.g. 'Транспорт', 'Продукти', 'Зарплата')."
        ),
    )
    date: str = Field(
        default=PERIOD_TODAY,
        description=(
            "Transaction date in 'YYYY-MM-DD' format or 'today' / 'сьогодні' / 'yesterday' / 'вчора'."
        ),
    )
    description: str = Field(
        default="",
        description="Optional short description (for example: 'таксі'). Pass empty string if omitted.",
    )


class FindTransactionsToolArgs(BaseModel):
    period: str = Field(
        default=PERIOD_ALL,
        description=PERIOD_FIELD_DESCRIPTION,
    )
    transaction_type: str = Field(
        default="",
        description="Optional type filter: 'expense', 'income', or empty string '' for both.",
    )
    category_name: str = Field(
        default="",
        description="Optional exact category filter (or empty string '' for all categories).",
    )
    search_text: str = Field(
        default="",
        description="Optional substring to match description or category (or empty string '').",
    )
    limit: int = Field(
        default=DEFAULT_FIND_TRANSACTIONS_LIMIT,
        ge=MIN_TOP_EXPENSES_LIMIT,
        le=MAX_TOP_EXPENSES_LIMIT,
        description=(
            f"Maximum number of matching transactions to return "
            f"({MIN_TOP_EXPENSES_LIMIT}..{MAX_TOP_EXPENSES_LIMIT})."
        ),
    )


class ProposeUpdateCategoryToolArgs(BaseModel):
    transaction_id: int = Field(
        description=(
            "Numeric transaction id from the database. Never guess it: find it first "
            "via find_transactions or chat context."
        ),
    )
    new_category: str = Field(
        description="Non-empty new category name to assign after user confirmation.",
    )
    transaction_type: str = Field(
        default="",
        description=(
            "Optional operation type to disambiguate matching ids: 'expense', 'income', "
            "or empty string '' if id is unique."
        ),
    )


def build_readonly_finance_tools(
    *,
    expense_service: ExpenseService,
) -> list[BaseTool]:
    """Build strictly read-only LangChain financial tools backed by PostgreSQL."""

    @tool("get_transactions_summary", args_schema=PeriodToolArgs)
    def get_transactions_summary(period: str = PERIOD_ALL) -> dict[str, object]:
        """Get read-only total income, total expenses, balance, and counts for a period."""
        summary = expense_service.get_transactions_summary_for_period(period=period)
        return {
            "period": summary.period,
            "start_date": _format_optional_datetime(summary.start_at),
            "end_date": _format_optional_datetime(summary.end_at),
            "total_income": float(summary.total_income),
            "total_expense": float(summary.total_expense),
            "balance": float(summary.balance),
            "income_count": summary.income_count,
            "expense_count": summary.expense_count,
            "total_count": summary.total_count,
            "currency": FINANCE_CURRENCY,
        }

    @tool("get_category_totals", args_schema=PeriodToolArgs)
    def get_category_totals(period: str = PERIOD_ALL) -> dict[str, object]:
        """Get read-only spending and income totals grouped by category for a period."""
        category_rows = expense_service.get_category_totals_for_period(period=period)
        expense_categories = [
            {
                "category": row.category_name,
                "total_amount": float(row.total_amount),
                "transactions_count": row.transactions_count,
            }
            for row in category_rows
            if row.transaction_type == EXPENSE_TRANSACTION_TYPE
        ]
        income_categories = [
            {
                "category": row.category_name,
                "total_amount": float(row.total_amount),
                "transactions_count": row.transactions_count,
            }
            for row in category_rows
            if row.transaction_type == INCOME_TRANSACTION_TYPE
        ]
        return {
            "period": period.strip().lower() if period else PERIOD_ALL,
            "expense_categories": expense_categories,
            "income_categories": income_categories,
            "currency": FINANCE_CURRENCY,
        }

    @tool("get_top_expenses", args_schema=TopExpensesToolArgs)
    def get_top_expenses(
        period: str = PERIOD_ALL,
        limit: int = DEFAULT_TOP_EXPENSES_LIMIT,
    ) -> dict[str, object]:
        """Get read-only largest individual expense operations for a period."""
        top_expenses = expense_service.get_top_expenses_for_period(
            period=period,
            limit=limit,
        )
        return {
            "period": period.strip().lower() if period else PERIOD_ALL,
            "limit": limit,
            "expenses": [
                {
                    "id": item.id,
                    "amount": float(item.amount),
                    "category_name": item.category_name,
                    "description": item.description,
                    "created_at": item.created_at.isoformat(),
                }
                for item in top_expenses
            ],
            "currency": FINANCE_CURRENCY,
        }

    return [
        get_transactions_summary,
        get_category_totals,
        get_top_expenses,
    ]


def build_transaction_lookup_tools(
    *,
    expense_service: ExpenseService,
) -> list[BaseTool]:
    """Build read-only transaction lookup tools for identifying existing operations."""

    @tool(FIND_TRANSACTIONS_TOOL_NAME, args_schema=FindTransactionsToolArgs)
    def find_transactions(
        period: str = PERIOD_ALL,
        transaction_type: str = "",
        category_name: str = "",
        search_text: str = "",
        limit: int = DEFAULT_FIND_TRANSACTIONS_LIMIT,
    ) -> dict[str, object]:
        """Search existing expenses and incomes by period, type, category, or description."""
        matches = expense_service.find_transactions(
            period=period,
            transaction_type=transaction_type or None,
            category_name=category_name or None,
            search_text=search_text or None,
            limit=limit,
        )
        return {
            "period": period.strip().lower() if period else PERIOD_ALL,
            "count": len(matches),
            "transactions": [
                {
                    "transaction_id": item.id,
                    "transaction_type": item.transaction_type,
                    "amount": float(item.amount),
                    "category_name": item.category_name,
                    "description": item.description,
                    "date": item.created_at.date().isoformat(),
                    "created_at": item.created_at.isoformat(),
                }
                for item in matches
            ],
            "currency": FINANCE_CURRENCY,
        }

    return [find_transactions]


def build_pending_action_tools(
    *,
    expense_service: ExpenseService,
    pending_action_store: PendingActionStore,
    thread_id: str,
    on_action_created: Callable[[PendingActionRecord], None] | None = None,
) -> list[BaseTool]:
    """Build draft-only AI action tools that persist pending confirmation cards."""

    @tool(
        PROPOSE_CREATE_TRANSACTION_TOOL_NAME,
        args_schema=ProposeTransactionToolArgs,
    )
    def propose_create_transaction(
        transaction_type: str,
        amount: float,
        category_name: str,
        date: str = PERIOD_TODAY,
        description: str = "",
    ) -> dict[str, object]:
        """Create a pending transaction draft (never writes to transactions/incomes directly)."""
        resolved_date = resolve_draft_date_input(date)
        validated_payload = validate_pending_action_payload(
            raw_transaction_type=transaction_type,
            raw_amount=amount,
            raw_category=category_name,
            raw_date=resolved_date,
            raw_description=description if description.strip() else None,
        )
        created_action = pending_action_store.create_pending_action(
            thread_id=thread_id,
            payload=validated_payload,
        )
        if on_action_created is not None:
            on_action_created(created_action)

        serialized = serialize_pending_action(created_action)
        return {
            **serialized,
            "currency": FINANCE_CURRENCY,
            "requires_confirmation": True,
            "note": (
                "Draft saved with status='pending'. No transaction has been added yet. "
                "Ask the user to confirm or cancel using the action buttons."
            ),
        }

    @tool(
        PROPOSE_UPDATE_CATEGORY_TOOL_NAME,
        args_schema=ProposeUpdateCategoryToolArgs,
    )
    def propose_update_category(
        transaction_id: int,
        new_category: str,
        transaction_type: str = "",
    ) -> dict[str, object]:
        """Create a pending update_category draft (never mutates transactions directly)."""
        validated_payload = validate_update_category_action_payload(
            raw_transaction_id=transaction_id,
            raw_new_category=new_category,
            raw_transaction_type=transaction_type or None,
            expense_service=expense_service,
        )
        created_action = pending_action_store.create_pending_action(
            thread_id=thread_id,
            payload=validated_payload,
        )
        if on_action_created is not None:
            on_action_created(created_action)

        serialized = serialize_pending_action(created_action)
        return {
            **serialized,
            "currency": FINANCE_CURRENCY,
            "requires_confirmation": True,
            "note": (
                "Draft saved with status='pending'. Category is NOT updated in database yet. "
                "Ask the user to confirm or cancel using the action buttons."
            ),
        }

    return [propose_create_transaction, propose_update_category]


def build_project_chat_tools(
    *,
    expense_service: ExpenseService,
    pending_action_store: PendingActionStore,
    thread_id: str,
    on_action_created: Callable[[PendingActionRecord], None] | None = None,
) -> list[BaseTool]:
    """Combine read-only analytics/lookup tools with draft-only action tools."""
    readonly_tools = build_readonly_finance_tools(expense_service=expense_service)
    lookup_tools = build_transaction_lookup_tools(expense_service=expense_service)
    action_tools = build_pending_action_tools(
        expense_service=expense_service,
        pending_action_store=pending_action_store,
        thread_id=thread_id,
        on_action_created=on_action_created,
    )
    return [*readonly_tools, *lookup_tools, *action_tools]


def langchain_tools_to_gemini_declarations(
    tools: list[BaseTool],
) -> list[dict[str, object]]:
    """Convert LangChain BaseTool objects into Gemini REST functionDeclarations."""
    declarations: list[dict[str, object]] = []
    for current_tool in tools:
        raw_schema = current_tool.get_input_schema().model_json_schema()
        parameters = _sanitize_gemini_schema_node(raw_schema)
        declarations.append(
            {
                "name": current_tool.name,
                "description": current_tool.description,
                "parameters": parameters,
            },
        )
    return declarations


def _sanitize_gemini_schema_node(node: object) -> dict[str, object]:
    if not isinstance(node, dict):
        return {}

    cleaned: dict[str, object] = {}
    schema_type = node.get("type")
    if isinstance(schema_type, str):
        cleaned["type"] = schema_type

    description = node.get("description")
    if isinstance(description, str) and description:
        cleaned["description"] = description

    enum_values = node.get("enum")
    if isinstance(enum_values, list):
        cleaned["enum"] = enum_values

    properties = node.get("properties")
    if isinstance(properties, dict):
        cleaned["properties"] = {
            str(key): _sanitize_gemini_schema_node(value)
            for key, value in properties.items()
        }

    required = node.get("required")
    if isinstance(required, list):
        cleaned["required"] = required

    return cleaned


def _format_optional_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
