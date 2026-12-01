export const CHAT_STORAGE_KEY = "finance_ai_chat_state";
export const CHAT_ROLE_USER = "user";
export const CHAT_ROLE_ASSISTANT = "assistant";
export const CHAT_ALLOWED_ROLES = new Set([
  CHAT_ROLE_USER,
  CHAT_ROLE_ASSISTANT,
]);
export const CHAT_MAX_MESSAGE_LENGTH = 2000;  // Keep single user prompt bounded before backend limits exist.
export const CHAT_THREAD_PREFIX = "thread-";
export const HTTP_STATUS_UNAUTHORIZED = 401;
export const HTTP_STATUS_NOT_FOUND = 404;
export const EMPTY_MESSAGE_ERROR = "Введіть повідомлення перед відправкою.";
export const SENDING_IN_PROGRESS_ERROR =
  "Зачекайте на відповідь ШІ перед наступним повідомленням.";
export const INVALID_CHAT_RESPONSE_ERROR =
  "Сервер повернув некоректну або порожню відповідь чату.";
export const DEFAULT_CHAT_ERROR =
  "Не вдалося отримати відповідь від AI-асистента. Спробуйте ще раз.";
export const CHAT_ENDPOINT_UNAVAILABLE_ERROR =
  "Ендпоінт AI-чату ще не налаштований на сервері (HTTP 404).";
export const ACTION_ENDPOINT_UNAVAILABLE_ERROR =
  "Запропоновану дію не знайдено на сервері (HTTP 404).";
export const ACTION_TYPE_CREATE_TRANSACTION = "create_transaction";
export const ACTION_TYPE_UPDATE_CATEGORY = "update_category";
export const TRANSACTION_TYPE_EXPENSE = "expense";
export const TRANSACTION_TYPE_INCOME = "income";
export const ALLOWED_TRANSACTION_TYPES = new Set([
  TRANSACTION_TYPE_EXPENSE,
  TRANSACTION_TYPE_INCOME,
]);
export const ACTION_STATUS_PENDING = "pending";
export const ACTION_STATUS_CONFIRMED = "confirmed";
export const ACTION_STATUS_CANCELLED = "cancelled";
export const ALLOWED_ACTION_STATUSES = new Set([
  ACTION_STATUS_PENDING,
  ACTION_STATUS_CONFIRMED,
  ACTION_STATUS_CANCELLED,
]);
export const ACTION_DECISION_CONFIRM = "confirm";
export const ACTION_DECISION_CANCEL = "cancel";
export const ALLOWED_ACTION_DECISIONS = new Set([
  ACTION_DECISION_CONFIRM,
  ACTION_DECISION_CANCEL,
]);

/**
 * Generate a unique thread identifier on the frontend for preserving Gemini chat context.
 */
export function generateThreadId({ randomUuidFn = null } = {}) {
  const uuidGenerator =
    typeof randomUuidFn === "function"
      ? randomUuidFn
      : typeof globalThis.crypto?.randomUUID === "function"
        ? () => globalThis.crypto.randomUUID()
        : null;

  if (uuidGenerator) {
    const generatedUuid = String(uuidGenerator() || "").trim();
    if (generatedUuid) {
      return generatedUuid;
    }
  }

  const timestampPart = Date.now().toString(36);
  const randomPart = Math.random().toString(36).slice(2, 10);
  return `${CHAT_THREAD_PREFIX}${timestampPart}-${randomPart}`;
}

/**
 * Validate raw stored message records and discard malformed entries safely.
 */
function normalizeStoredMessages(rawMessages) {
  if (!Array.isArray(rawMessages)) {
    return [];
  }

  const normalizedMessages = [];
  for (const rawMessage of rawMessages) {
    if (!rawMessage || typeof rawMessage !== "object") {
      continue;
    }
    const hasValidRole = CHAT_ALLOWED_ROLES.has(rawMessage.role);
    const hasValidContent =
      typeof rawMessage.content === "string" &&
      rawMessage.content.trim().length > 0;
    if (!hasValidRole || !hasValidContent) {
      continue;
    }

    const messageId =
      typeof rawMessage.id === "string" && rawMessage.id.trim().length > 0
        ? rawMessage.id.trim()
        : generateThreadId();
    const createdAt =
      typeof rawMessage.createdAt === "string" &&
      rawMessage.createdAt.trim().length > 0
        ? rawMessage.createdAt
        : new Date().toISOString();

    const normalizedPendingAction = normalizePendingAction(
      rawMessage.pendingAction,
    );
    const normalizedMessage = {
      id: messageId,
      role: rawMessage.role,
      content: rawMessage.content,
      createdAt,
    };
    if (normalizedPendingAction) {
      normalizedMessage.pendingAction = normalizedPendingAction;
    }

    normalizedMessages.push(normalizedMessage);
  }

  return normalizedMessages;
}

/**
 * Load persisted chat thread_id and message history, always guaranteeing a valid thread_id.
 */
export function loadChatState({
  storage = null,
  storageKey = CHAT_STORAGE_KEY,
  generateIdFn = generateThreadId,
} = {}) {
  const targetStorage = storage ?? globalThis.localStorage ?? null;
  if (!targetStorage || typeof targetStorage.getItem !== "function") {
    return {
      threadId: generateIdFn(),
      messages: [],
    };
  }

  try {
    const rawState = targetStorage.getItem(storageKey);
    if (!rawState) {
      return {
        threadId: generateIdFn(),
        messages: [],
      };
    }

    const parsedState = JSON.parse(rawState);
    if (!parsedState || typeof parsedState !== "object") {
      return {
        threadId: generateIdFn(),
        messages: [],
      };
    }

    const rawThreadId =
      typeof parsedState.threadId === "string" ? parsedState.threadId.trim() : "";
    const threadId = rawThreadId || generateIdFn();
    const messages = normalizeStoredMessages(parsedState.messages);

    return {
      threadId,
      messages,
    };
  } catch {
    return {
      threadId: generateIdFn(),
      messages: [],
    };
  }
}

/**
 * Persist chat thread_id and message history in storage without breaking UI on storage errors.
 */
export function saveChatState({
  storage = null,
  storageKey = CHAT_STORAGE_KEY,
  state,
} = {}) {
  const targetStorage = storage ?? globalThis.localStorage ?? null;
  if (!targetStorage || typeof targetStorage.setItem !== "function" || !state) {
    return false;
  }

  try {
    const serialized = JSON.stringify({
      threadId: state.threadId,
      messages: state.messages,
    });
    targetStorage.setItem(storageKey, serialized);
    return true;
  } catch {
    return false;
  }
}

/**
 * Validate user draft and enforce loading-lock, non-empty, and length invariants.
 */
export function validateChatDraft({
  draftText,
  isSending,
  maxLength = CHAT_MAX_MESSAGE_LENGTH,
} = {}) {
  if (isSending) {
    return {
      isValid: false,
      normalizedMessage: "",
      error: SENDING_IN_PROGRESS_ERROR,
    };
  }

  const normalizedMessage =
    typeof draftText === "string" ? draftText.trim() : "";
  if (!normalizedMessage) {
    return {
      isValid: false,
      normalizedMessage: "",
      error: EMPTY_MESSAGE_ERROR,
    };
  }

  if (normalizedMessage.length > maxLength) {
    return {
      isValid: false,
      normalizedMessage: "",
      error: `Повідомлення занадто довге (максимум ${maxLength} символів).`,
    };
  }

  return {
    isValid: true,
    normalizedMessage,
    error: null,
  };
}

/**
 * Build request JSON body expected by the future Gemini chat backend endpoint.
 */
export function buildChatRequestPayload({
  threadId,
  messageText,
} = {}) {
  const normalizedThreadId =
    typeof threadId === "string" ? threadId.trim() : "";
  const normalizedMessage =
    typeof messageText === "string" ? messageText.trim() : "";

  if (!normalizedThreadId) {
    throw new Error("Відсутній thread_id для відправки повідомлення.");
  }
  if (!normalizedMessage) {
    throw new Error(EMPTY_MESSAGE_ERROR);
  }

  return {
    thread_id: normalizedThreadId,
    message: normalizedMessage,
  };
}

/**
 * Append a message immutably while preserving chronological order and a valid thread_id.
 */
export function appendChatMessage({
  state,
  role,
  content,
  pendingAction = null,
  nextThreadId = "",
  createIdFn = generateThreadId,
  nowIsoFn = () => new Date().toISOString(),
} = {}) {
  if (!CHAT_ALLOWED_ROLES.has(role)) {
    throw new Error(`Непідтримувана роль повідомлення: ${role}`);
  }
  const normalizedContent = typeof content === "string" ? content.trim() : "";
  if (!normalizedContent) {
    throw new Error("Повідомлення не може бути порожнім.");
  }

  const resolvedThreadId =
    (typeof nextThreadId === "string" && nextThreadId.trim()) ||
    (typeof state?.threadId === "string" && state.threadId.trim()) ||
    createIdFn();

  const existingMessages = Array.isArray(state?.messages) ? state.messages : [];
  const nextMessage = {
    id: createIdFn(),
    role,
    content: normalizedContent,
    createdAt: nowIsoFn(),
  };
  const normalizedPendingAction = normalizePendingAction(pendingAction);
  if (normalizedPendingAction) {
    nextMessage.pendingAction = normalizedPendingAction;
  }

  return {
    threadId: resolvedThreadId,
    messages: [...existingMessages, nextMessage],
  };
}

/**
 * Normalize and validate a pending transaction action draft from backend or storage.
 */
export function normalizePendingAction(rawAction) {
  if (!rawAction || typeof rawAction !== "object") {
    return null;
  }

  const rawActionId =
    typeof rawAction.action_id === "string"
      ? rawAction.action_id.trim()
      : typeof rawAction.actionId === "string"
        ? rawAction.actionId.trim()
        : typeof rawAction.id === "string"
          ? rawAction.id.trim()
          : "";
  const actionId = rawActionId || generateThreadId();

  const rawStatus =
    typeof rawAction.status === "string" ? rawAction.status.trim().toLowerCase() : "";
  const status = ALLOWED_ACTION_STATUSES.has(rawStatus)
    ? rawStatus
    : ACTION_STATUS_PENDING;

  const rawDate =
    typeof rawAction.date === "string"
      ? rawAction.date
      : typeof rawAction.transaction_date === "string"
        ? rawAction.transaction_date
        : typeof rawAction.created_at === "string"
          ? rawAction.created_at
          : "";
  const rawDescription =
    typeof rawAction.description === "string" ? rawAction.description.trim() : "";

  const rawKind =
    typeof rawAction.action_type === "string"
      ? rawAction.action_type.trim().toLowerCase()
      : typeof rawAction.actionType === "string"
        ? rawAction.actionType.trim().toLowerCase()
        : typeof rawAction.type === "string"
          ? rawAction.type.trim().toLowerCase()
          : "";

  if (rawKind === ACTION_TYPE_UPDATE_CATEGORY) {
    const rawTransactionId =
      rawAction.transaction_id ??
      rawAction.transactionId ??
      rawAction.target_transaction_id;
    const transactionId = Number(rawTransactionId);
    if (!Number.isInteger(transactionId) || transactionId <= 0) {
      return null;
    }

    const oldCategoryRaw =
      typeof rawAction.old_category === "string"
        ? rawAction.old_category
        : typeof rawAction.oldCategory === "string"
          ? rawAction.oldCategory
          : typeof rawAction.old_category_name === "string"
            ? rawAction.old_category_name
            : "";
    const oldCategory = oldCategoryRaw.trim();
    if (!oldCategory) {
      return null;
    }

    const newCategoryRaw =
      typeof rawAction.new_category === "string"
        ? rawAction.new_category
        : typeof rawAction.newCategory === "string"
          ? rawAction.newCategory
          : typeof rawAction.new_category_name === "string"
            ? rawAction.new_category_name
            : "";
    const newCategory = newCategoryRaw.trim();
    if (!newCategory) {
      return null;
    }

    const rawTxType =
      typeof rawAction.transaction_type === "string"
        ? rawAction.transaction_type.trim().toLowerCase()
        : typeof rawAction.transactionType === "string"
          ? rawAction.transactionType.trim().toLowerCase()
          : "";
    const transactionType = ALLOWED_TRANSACTION_TYPES.has(rawTxType)
      ? rawTxType
      : null;

    const numericOptionalAmount = Number(rawAction.amount);
    const amount =
      Number.isFinite(numericOptionalAmount) && numericOptionalAmount > 0
        ? Number(numericOptionalAmount.toFixed(2))
        : null;

    return {
      actionId,
      actionType: ACTION_TYPE_UPDATE_CATEGORY,
      transactionId,
      transactionType,
      oldCategory,
      newCategory,
      amount,
      date: rawDate.trim() || null,
      description: rawDescription || null,
      status,
    };
  }

  const rawTransactionType =
    typeof rawAction.transaction_type === "string"
      ? rawAction.transaction_type
      : typeof rawAction.transactionType === "string"
        ? rawAction.transactionType
        : typeof rawAction.type === "string"
          ? rawAction.type
          : "";
  let transactionType = rawTransactionType.trim().toLowerCase();
  if (!transactionType && typeof rawAction.action_type === "string") {
    if (rawAction.action_type === "create_income") {
      transactionType = TRANSACTION_TYPE_INCOME;
    } else if (rawAction.action_type === "create_expense") {
      transactionType = TRANSACTION_TYPE_EXPENSE;
    }
  }
  if (!ALLOWED_TRANSACTION_TYPES.has(transactionType)) {
    return null;
  }

  const numericAmount = Number(rawAction.amount);
  if (!Number.isFinite(numericAmount) || numericAmount <= 0) {
    return null;
  }

  const rawCategory =
    typeof rawAction.category_name === "string"
      ? rawAction.category_name
      : typeof rawAction.categoryName === "string"
        ? rawAction.categoryName
        : typeof rawAction.category === "string"
          ? rawAction.category
          : "";
  const categoryName = rawCategory.trim();
  if (!categoryName) {
    return null;
  }

  const dateText = rawDate.trim() || "сьогодні";

  return {
    actionId,
    actionType:
      typeof rawAction.action_type === "string" && rawAction.action_type.trim()
        ? rawAction.action_type.trim()
        : ACTION_TYPE_CREATE_TRANSACTION,
    transactionType,
    amount: Number(numericAmount.toFixed(2)),
    categoryName,
    date: dateText,
    description: rawDescription || null,
    status,
  };
}

/**
 * Extract optional normalized pending_action draft from POST /api/ai/chat response.
 */
export function extractPendingAction(responseBody) {
  if (!responseBody || typeof responseBody !== "object") {
    return null;
  }
  const candidate =
    responseBody.pending_action ?? responseBody.pendingAction ?? null;
  return normalizePendingAction(candidate);
}

/**
 * Build endpoint URL for confirming or cancelling a specific pending action.
 */
export function buildActionDecisionEndpoint({
  actionsBaseEndpoint,
  actionId,
  decision,
} = {}) {
  const normalizedBase =
    typeof actionsBaseEndpoint === "string"
      ? actionsBaseEndpoint.trim().replace(/\/+$/, "")
      : "";
  const normalizedActionId =
    typeof actionId === "string" ? actionId.trim() : "";
  const normalizedDecision =
    typeof decision === "string" ? decision.trim().toLowerCase() : "";

  if (!normalizedBase) {
    throw new Error("Відсутній базовий URL для підтвердження чи скасування дії.");
  }
  if (!normalizedActionId) {
    throw new Error("Відсутній ідентифікатор запропонованої дії.");
  }
  if (!ALLOWED_ACTION_DECISIONS.has(normalizedDecision)) {
    throw new Error("Неприпустиме рішення для запропонованої дії.");
  }

  return `${normalizedBase}/${encodeURIComponent(normalizedActionId)}/${normalizedDecision}`;
}

/**
 * Build confirmation or cancellation payload for pending action decision endpoint.
 */
export function buildActionDecisionPayload({
  threadId,
  actionId,
  decision,
  pendingAction = null,
} = {}) {
  const normalizedThreadId =
    typeof threadId === "string" ? threadId.trim() : "";
  const normalizedActionId =
    typeof actionId === "string" ? actionId.trim() : "";
  const normalizedDecision =
    typeof decision === "string" ? decision.trim().toLowerCase() : "";

  if (!normalizedThreadId) {
    throw new Error("Відсутній thread_id для підтвердження дії.");
  }
  if (!normalizedActionId) {
    throw new Error("Відсутній ідентифікатор запропонованої дії.");
  }
  if (!ALLOWED_ACTION_DECISIONS.has(normalizedDecision)) {
    throw new Error("Неприпустиме рішення для запропонованої дії.");
  }

  const basePayload = {
    thread_id: normalizedThreadId,
    action_id: normalizedActionId,
    decision: normalizedDecision,
  };
  if (
    normalizedDecision === ACTION_DECISION_CONFIRM &&
    pendingAction &&
    typeof pendingAction === "object"
  ) {
    if (pendingAction.actionType === ACTION_TYPE_UPDATE_CATEGORY) {
      const updatePayload = {
        ...basePayload,
        type: ACTION_TYPE_UPDATE_CATEGORY,
        action_type: ACTION_TYPE_UPDATE_CATEGORY,
        transaction_id: pendingAction.transactionId,
        old_category: pendingAction.oldCategory,
        new_category: pendingAction.newCategory,
      };
      if (pendingAction.transactionType) {
        updatePayload.transaction_type = pendingAction.transactionType;
      }
      return updatePayload;
    }

    return {
      ...basePayload,
      transaction_type: pendingAction.transactionType,
      amount: pendingAction.amount,
      category_name: pendingAction.categoryName,
      date: pendingAction.date,
      description: pendingAction.description ?? null,
    };
  }

  return basePayload;
}

/**
 * Transition a matching pending action card status strictly from pending to resolved.
 */
export function resolvePendingActionInState({
  state,
  actionId,
  nextStatus,
} = {}) {
  if (!ALLOWED_ACTION_STATUSES.has(nextStatus) || nextStatus === ACTION_STATUS_PENDING) {
    throw new Error("Некоректний фінальний статус для запропонованої дії.");
  }
  if (!state || !Array.isArray(state.messages)) {
    return state;
  }

  const nextMessages = state.messages.map((message) => {
    const action = message?.pendingAction;
    const isTargetPending =
      action &&
      action.actionId === actionId &&
      action.status === ACTION_STATUS_PENDING;
    if (!isTargetPending) {
      return message;
    }
    return {
      ...message,
      pendingAction: {
        ...action,
        status: nextStatus,
      },
    };
  });

  return {
    ...state,
    messages: nextMessages,
  };
}

/**
 * Extract and validate non-empty assistant reply text from backend response JSON.
 */
export function extractChatReplyText(responseBody) {
  if (!responseBody || typeof responseBody !== "object") {
    throw new Error(INVALID_CHAT_RESPONSE_ERROR);
  }

  const candidateFields = [
    responseBody.reply,
    responseBody.answer,
    responseBody.message,
  ];
  for (const candidate of candidateFields) {
    if (typeof candidate === "string" && candidate.trim().length > 0) {
      return candidate.trim();
    }
  }

  throw new Error(INVALID_CHAT_RESPONSE_ERROR);
}

/**
 * Convert HTTP error response status/body into a clear Ukrainian message for the user.
 */
export function extractChatErrorMessage({
  status,
  responseBody = null,
  notFoundMessage = CHAT_ENDPOINT_UNAVAILABLE_ERROR,
} = {}) {
  if (
    responseBody &&
    typeof responseBody === "object" &&
    typeof responseBody.detail === "string" &&
    responseBody.detail.trim().length > 0
  ) {
    return responseBody.detail.trim();
  }

  if (status === HTTP_STATUS_NOT_FOUND) {
    return notFoundMessage;
  }

  if (typeof status === "number" && status > 0) {
    return `Помилка чату (HTTP ${status}). Спробуйте ще раз.`;
  }

  return DEFAULT_CHAT_ERROR;
}

/**
 * Clear chat history and generate a fresh thread_id for starting a new conversation.
 */
export function resetChatThread({
  storage = null,
  storageKey = CHAT_STORAGE_KEY,
  generateIdFn = generateThreadId,
} = {}) {
  const nextState = {
    threadId: generateIdFn(),
    messages: [],
  };
  saveChatState({
    storage,
    storageKey,
    state: nextState,
  });
  return nextState;
}
