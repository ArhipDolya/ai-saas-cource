import {
  ACTION_STATUS_CANCELLED,
  ACTION_STATUS_CONFIRMED,
  ACTION_STATUS_PENDING,
  ACTION_TYPE_UPDATE_CATEGORY,
  TRANSACTION_TYPE_INCOME,
} from "../utils/aiChatState.js";

function formatPendingActionType(transactionType) {
  if (transactionType === TRANSACTION_TYPE_INCOME) {
    return "створити дохід";
  }
  return "створити витрату";
}

function formatPendingAmount(amount) {
  const numericAmount = Number(amount);
  if (!Number.isFinite(numericAmount)) {
    return "-";
  }
  return `${numericAmount.toFixed(2)} грн`;
}

function formatPendingDate(dateValue) {
  if (!dateValue) {
    return "сьогодні";
  }
  return dateValue;
}

function getStatusBadgeLabel(status) {
  if (status === ACTION_STATUS_CONFIRMED) {
    return "Підтверджено";
  }
  if (status === ACTION_STATUS_CANCELLED) {
    return "Скасовано";
  }
  return "Очікує підтвердження";
}

export default function PendingActionCard({
  pendingAction,
  isBusy,
  resolvingDecision,
  onConfirm,
  onCancel,
}) {
  if (!pendingAction) {
    return null;
  }

  const isPending = pendingAction.status === ACTION_STATUS_PENDING;
  const isConfirming = isBusy && resolvingDecision === "confirm";
  const isCancelling = isBusy && resolvingDecision === "cancel";
  const isUpdateCategory =
    pendingAction.actionType === ACTION_TYPE_UPDATE_CATEGORY;
  const isIncome = pendingAction.transactionType === TRANSACTION_TYPE_INCOME;

  return (
    <div
      className={`ai-pending-action-block ai-pending-status-${pendingAction.status}`}
      role="region"
      aria-label="Запропонована дія"
    >
      <div className="ai-pending-action-card">
        <div className="ai-pending-action-header">
          <span className="ai-pending-action-title">Запропонована дія</span>
          <span
            className={`ai-pending-status-pill ai-pending-pill-${pendingAction.status}`}
          >
            {getStatusBadgeLabel(pendingAction.status)}
          </span>
        </div>

        {isUpdateCategory ? (
          <dl className="ai-pending-action-rows">
            <div className="ai-pending-action-row">
              <dt>Тип:</dt>
              <dd className="ai-pending-type-update">оновити категорію</dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Транзакція ID:</dt>
              <dd className="ai-pending-amount">#{pendingAction.transactionId}</dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Стара категорія:</dt>
              <dd>
                <span className="ai-pending-category-pill">
                  {pendingAction.oldCategory}
                </span>
              </dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Нова категорія:</dt>
              <dd>
                <span className="ai-pending-category-pill ai-pending-category-pill-new">
                  {pendingAction.newCategory}
                </span>
              </dd>
            </div>

            {(pendingAction.amount !== null || pendingAction.date) && (
              <div className="ai-pending-action-row">
                <dt>Деталі:</dt>
                <dd>
                  {[
                    pendingAction.amount !== null
                      ? formatPendingAmount(pendingAction.amount)
                      : "",
                    pendingAction.date || "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </dd>
              </div>
            )}

            {pendingAction.description && (
              <div className="ai-pending-action-row">
                <dt>Опис:</dt>
                <dd>{pendingAction.description}</dd>
              </div>
            )}
          </dl>
        ) : (
          <dl className="ai-pending-action-rows">
            <div className="ai-pending-action-row">
              <dt>Тип:</dt>
              <dd
                className={
                  isIncome ? "ai-pending-type-income" : "ai-pending-type-expense"
                }
              >
                {formatPendingActionType(pendingAction.transactionType)}
              </dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Сума:</dt>
              <dd className="ai-pending-amount">
                {formatPendingAmount(pendingAction.amount)}
              </dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Категорія:</dt>
              <dd>
                <span className="ai-pending-category-pill">
                  {pendingAction.categoryName}
                </span>
              </dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Дата:</dt>
              <dd>{formatPendingDate(pendingAction.date)}</dd>
            </div>

            <div className="ai-pending-action-row">
              <dt>Опис:</dt>
              <dd>{pendingAction.description || "Без опису"}</dd>
            </div>
          </dl>
        )}
      </div>

      {isPending && (
        <div className="ai-pending-action-buttons">
          <button
            type="button"
            className="ai-action-confirm-button"
            disabled={isBusy}
            onClick={() => onConfirm(pendingAction)}
          >
            {isConfirming && (
              <span className="button-spinner" aria-hidden="true" />
            )}
            <span>{isConfirming ? "Підтвердження..." : "Підтвердити"}</span>
          </button>

          <button
            type="button"
            className="ai-action-cancel-button"
            disabled={isBusy}
            onClick={() => onCancel(pendingAction)}
          >
            {isCancelling ? "Скасування..." : "Скасувати"}
          </button>
        </div>
      )}
    </div>
  );
}
