import { ApiResponse, Transaction, Budget, BudgetOverride, BudgetSummary, BudgetsSummaryResponse, Category, Tag, TransactionFilters, TransactionSort, PaginationParams, TransferSuggestion, RefundSuggestion, SplitBreakdown, EmailMetadata, EmailDetails, EmailSearchFilters, ExpenseAnalytics, ExpenseAnalyticsFilters, SplitwiseFriend, SplitwiseFriendExpense, SettlementSummary, SettlementDetail, ReviewQueueResponse, EmailIngestionRunResponse, ManagedAccount, AccountCreate, AccountUpdate, ParserKey, GmailSlot, GmailStatus, ConnectionProvider, ModelChoice, ModelConnectionInput, ModelSettings, ModelTask, ModelTestResult, HeldStatement } from "@/lib/types";
import type {
  WorkflowRunRequest,
  WorkflowRunResponse,
  WorkflowJobStatusResponse,
  WorkflowCancelResponse,
  WorkflowPeriodCheck,
} from "@/lib/api/types/workflow";

// Use relative /api path on localhost so requests go through the Next.js proxy,
// avoiding cross-origin cookie issues. On production, use the env var directly.
function getApiBaseUrl(): string {
  if (typeof window !== "undefined" && window.location.hostname === "localhost") {
    return "/api";
  }
  return process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api";
}

/** A failed API response. `message` is the server's own explanation when it sent one. */
export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "ApiError";
  }
}

/** The server's reason when it refused a request, else `fallback`. */
export function errorText(error: unknown, fallback: string): string {
  return error instanceof ApiError && error.status < 500 ? error.message : fallback;
}

/** A bulk update returns the updated rows, or this when some could not be changed. */
export type BulkUpdateResult =
  | Transaction[]
  | { updated_transactions: Transaction[]; failed_transaction_ids: string[] };

export function failedCount(result: BulkUpdateResult): number {
  return Array.isArray(result) ? 0 : result.failed_transaction_ids.length;
}

/**
 * `detail` is a string for a refused business rule and a list of
 * `{loc, msg}` objects when request validation fails.
 */
async function errorMessage(response: Response): Promise<string> {
  const body = await response.json().catch(() => null);
  const detail: unknown = body?.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    return detail
      .map((item: { loc?: (string | number)[]; msg?: string }) => {
        const field = (item.loc ?? []).filter((part) => part !== "body").join(".");
        const msg = (item.msg ?? "Invalid value").replace(/^Value error, /, "");
        return field ? `${field.replace(/_/g, " ")}: ${msg}` : msg;
      })
      .join("; ");
  }
  return `API Error: ${response.status} ${response.statusText}`;
}

class ApiClient {
  get baseUrl(): string {
    return getApiBaseUrl();
  }

  private async request<T>(
    endpoint: string,
    options: RequestInit = {}
  ): Promise<ApiResponse<T>> {
    const url = `${this.baseUrl}${endpoint}`;

    const config: RequestInit = {
      headers: {
        "Content-Type": "application/json",
        ...options.headers,
      },
      credentials: "include",
      ...options,
    };

    const response = await fetch(url, config);

    if (response.status === 401) {
      if (typeof window !== "undefined") {
        window.location.href = "/login";
      }
      throw new Error("Not authenticated");
    }

    if (!response.ok) {
      throw new ApiError(await errorMessage(response), response.status);
    }

    // Handle empty responses (like 204 No Content)
    const contentType = response.headers.get('content-type');
    if (response.status === 204 || !contentType?.includes('application/json')) {
      return {} as ApiResponse<T>;
    }

    return response.json();
  }

  /** For routes that return the data itself, not an ApiResponse envelope. */
  private rawRequest<T>(endpoint: string, options?: RequestInit): Promise<T> {
    return this.request<T>(endpoint, options) as unknown as Promise<T>;
  }

  // Gmail
  async getGmailStatus(): Promise<GmailStatus> {
    return this.rawRequest("/gmail/status");
  }

  async saveGmailClient(client_id: string, client_secret: string): Promise<void> {
    await this.rawRequest("/gmail/client", {
      method: "PUT",
      body: JSON.stringify({ client_id, client_secret }),
    });
  }

  async connectGmail(slot: GmailSlot): Promise<{ auth_url: string }> {
    return this.rawRequest("/gmail/connect", {
      method: "POST",
      body: JSON.stringify({ slot }),
    });
  }

  async exchangeGmailRedirect(redirect_url: string): Promise<{ email: string }> {
    return this.rawRequest("/gmail/exchange", {
      method: "POST",
      body: JSON.stringify({ redirect_url }),
    });
  }

  async saveGmailAppPassword(slot: GmailSlot, email: string, app_password: string): Promise<void> {
    await this.rawRequest(`/gmail/connections/${slot}/app-password`, {
      method: "PUT",
      body: JSON.stringify({ email, app_password }),
    });
  }

  async disconnectGmail(slot: GmailSlot): Promise<void> {
    await this.rawRequest(`/gmail/connections/${slot}`, { method: "DELETE" });
  }

  // Models
  async getModelSettings(): Promise<ModelSettings> {
    return this.rawRequest("/models");
  }

  async saveModelConnection(provider: ConnectionProvider, input: ModelConnectionInput): Promise<void> {
    await this.rawRequest(`/models/connections/${provider}`, {
      method: "PUT",
      body: JSON.stringify(input),
    });
  }

  async deleteModelConnection(provider: ConnectionProvider): Promise<void> {
    await this.rawRequest(`/models/connections/${provider}`, { method: "DELETE" });
  }

  /** Makes paid calls to the provider. */
  async testModelConnection(provider: ConnectionProvider, model?: string): Promise<ModelTestResult> {
    return this.rawRequest(`/models/connections/${provider}/test`, {
      method: "POST",
      body: JSON.stringify({ model }),
    });
  }

  async setDefaultModel(choice: ModelChoice | null): Promise<void> {
    await this.rawRequest("/models/default", {
      method: "PUT",
      body: JSON.stringify(choice ?? { provider: null }),
    });
  }

  async setTaskModel(task: ModelTask, choice: ModelChoice | null): Promise<void> {
    await this.rawRequest(`/models/tasks/${task}`, {
      method: "PUT",
      body: JSON.stringify(choice ?? { provider: null }),
    });
  }

  async getModelSuggestions(provider: ConnectionProvider): Promise<{ models: string[] }> {
    return this.rawRequest(`/models/suggestions/${provider}`);
  }

  // Held statements
  async getHeldStatements(): Promise<HeldStatement[]> {
    return this.rawRequest("/statements/held");
  }

  /** `updatedAt` is the version the user looked at; the server refuses any other. */
  async acceptHeldStatement(id: string, updatedAt: string): Promise<void> {
    await this.rawRequest(`/statements/held/${id}/accept`, {
      method: "POST",
      body: JSON.stringify({ updated_at: updatedAt }),
    });
  }

  /** Starts a paid extraction and returns at once. Null uses the model in Settings. */
  async reextractHeldStatement(id: string, choice: ModelChoice | null): Promise<void> {
    await this.rawRequest(`/statements/held/${id}/reextract`, {
      method: "POST",
      body: JSON.stringify(choice ?? {}),
    });
  }

  // Accounts
  async getManagedAccounts(includeInactive = false): Promise<ManagedAccount[]> {
    return this.rawRequest(`/accounts?include_inactive=${includeInactive}`);
  }

  async getParserKeys(): Promise<ParserKey[]> {
    return this.rawRequest("/accounts/parser-keys");
  }

  async createAccount(account: AccountCreate): Promise<ManagedAccount> {
    return this.rawRequest("/accounts", {
      method: "POST",
      body: JSON.stringify(account),
    });
  }

  async updateAccount(id: string, changes: AccountUpdate): Promise<ManagedAccount> {
    return this.rawRequest(`/accounts/${id}`, {
      method: "PATCH",
      body: JSON.stringify(changes),
    });
  }

  async deactivateAccount(id: string): Promise<void> {
    await this.rawRequest(`/accounts/${id}`, { method: "DELETE" });
  }

  // Transactions
  async getTransactions(
    filters?: TransactionFilters,
    sort?: TransactionSort,
    pagination?: PaginationParams
  ): Promise<ApiResponse<Transaction[]>> {
    const params = new URLSearchParams();

    if (filters) {
      // Map frontend filter structure to backend query parameters
      if (filters.date_range) {
        if (filters.date_range.start) {
          params.append("date_range_start", filters.date_range.start);
        }
        if (filters.date_range.end) {
          params.append("date_range_end", filters.date_range.end);
        }
      }
      if (filters.accounts && filters.accounts.length > 0) {
        params.append("accounts", filters.accounts.join(","));
      }
      if (filters.exclude_accounts && filters.exclude_accounts.length > 0) {
        params.append("exclude_accounts", filters.exclude_accounts.join(","));
      }
      if (filters.categories && filters.categories.length > 0) {
        params.append("categories", filters.categories.join(","));
      }
      if (filters.exclude_categories && filters.exclude_categories.length > 0) {
        params.append("exclude_categories", filters.exclude_categories.join(","));
      }
      if (filters.tags) {
        params.append("tags", filters.tags.join(","));
      }
      if (filters.participants && filters.participants.length > 0) {
        params.append("participants", filters.participants.join(","));
      }
      if (filters.exclude_participants && filters.exclude_participants.length > 0) {
        params.append("exclude_participants", filters.exclude_participants.join(","));
      }
      if (filters.amount_range) {
        if (filters.amount_range.min !== undefined && filters.amount_range.min !== null) {
          params.append("amount_min", String(filters.amount_range.min));
        }
        if (filters.amount_range.max !== undefined && filters.amount_range.max !== null) {
          params.append("amount_max", String(filters.amount_range.max));
        }
      }
      if (filters.direction) {
        params.append("direction", filters.direction);
      }
      if (filters.transaction_type) {
        params.append("transaction_type", filters.transaction_type);
      }
      if (filters.search) {
        params.append("search", filters.search);
      }
      if (filters.include_uncategorized) {
        params.append("include_uncategorized", "true");
      }
      if (filters.flagged !== undefined) {
        params.append("is_flagged", String(filters.flagged));
      }
      if (filters.is_shared !== undefined) {
        params.append("is_shared", String(filters.is_shared));
      }
      if (filters.is_split !== undefined) {
        params.append("is_split", String(filters.is_split));
      }
      if (filters.is_grouped_expense !== undefined) {
        params.append("is_grouped_expense", String(filters.is_grouped_expense));
      }
    }

    if (sort) {
      params.append("sort_field", sort.field);
      params.append("sort_direction", sort.direction);
    }

    if (pagination) {
      params.append("page", String(pagination.page + 1)); // Convert 0-based to 1-based
      params.append("limit", String(pagination.limit));
    }

    return this.request<Transaction[]>(`/transactions?${params.toString()}`);
  }

  async getTransaction(id: string): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(`/transactions/${id}`);
  }

  async getRelatedTransactions(id: string): Promise<ApiResponse<{
    transaction: Transaction;
    group: Transaction[];
    split: Transaction[];
  }>> {
    return this.request<{
      transaction: Transaction;
      group: Transaction[];
      split: Transaction[];
    }>(`/transactions/${id}/related`);
  }

  async getChildTransactions(id: string): Promise<ApiResponse<Transaction[]>> {
    return this.request<Transaction[]>(`/transactions/${id}/children`);
  }

  async getGroupTransactions(id: string): Promise<ApiResponse<Transaction[]>> {
    return this.request<Transaction[]>(`/transactions/${id}/group`);
  }

  async createTransaction(
    transaction: Omit<Transaction, "id" | "created_at" | "updated_at" | "status">
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>("/transactions", {
      method: "POST",
      body: JSON.stringify(transaction),
    });
  }

  async updateTransaction(
    id: string,
    updates: Partial<Transaction>
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(`/transactions/${id}`, {
      method: "PATCH",
      body: JSON.stringify(updates),
    });
  }

  async updateTransactionSplit(
    id: string,
    splitBreakdown: SplitBreakdown,
    myShareAmount: number
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(`/transactions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        split_breakdown: splitBreakdown,
        split_share_amount: myShareAmount,
        paid_by: splitBreakdown.paid_by,
        is_shared: true
      }),
    });
  }

  async clearTransactionSplit(id: string): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(`/transactions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        split_breakdown: null,
        split_share_amount: null,
        is_shared: false
      }),
    });
  }

  async groupTransfer(
    transactionIds: string[]
  ): Promise<ApiResponse<Transaction[]>> {
    return this.request<Transaction[]>("/transactions/group-transfer", {
      method: "POST",
      body: JSON.stringify({ transaction_ids: transactionIds }),
    });
  }

  async splitTransaction(
    transactionId: string,
    parts: Array<{
      description: string;
      amount: number;
      category?: string;
      subcategory?: string;
      tags?: string[];
      notes?: string;
    }>,
    deleteOriginal: boolean = false
  ): Promise<ApiResponse<{ split_group_id: string; transactions: Transaction[] }>> {
    return this.request<{ split_group_id: string; transactions: Transaction[] }>(
      "/transactions/split-transaction",
      {
        method: "POST",
        body: JSON.stringify({
          transaction_id: transactionId,
          parts,
          delete_original: deleteOriginal,
        }),
      }
    );
  }

  async ungroupSplit(
    splitId: string
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(
      "/transactions/ungroup-split",
      {
        method: "POST",
        body: JSON.stringify({ split_id: splitId }),
      }
    );
  }

  async groupExpense(
    transactionIds: string[],
    description: string,
    category?: string
  ): Promise<ApiResponse<{
    collapsed_transaction: Transaction;
    grouped_transactions: Transaction[];
    net_amount: number;
    group_id: string;
  }>> {
    return this.request<{
      collapsed_transaction: Transaction;
      grouped_transactions: Transaction[];
      net_amount: number;
      group_id: string;
    }>("/transactions/group-expense", {
      method: "POST",
      body: JSON.stringify({
        transaction_ids: transactionIds,
        description,
        category,
      }),
    });
  }

  async ungroupExpense(
    groupId: string
  ): Promise<ApiResponse<{
    restored_transactions: Transaction[];
    deleted_collapsed: boolean;
  }>> {
    return this.request<{
      restored_transactions: Transaction[];
      deleted_collapsed: boolean;
    }>("/transactions/ungroup-expense", {
      method: "POST",
      body: JSON.stringify({ group_id: groupId }),
    });
  }

  async bulkUpdateTransactions(
    transactionIds: string[],
    updates: Partial<Transaction>
  ): Promise<ApiResponse<BulkUpdateResult>> {
    return this.request<BulkUpdateResult>("/transactions/bulk-update", {
      method: "PATCH",
      body: JSON.stringify({
        transaction_ids: transactionIds,
        updates
      }),
    });
  }

  async deleteTransaction(id: string): Promise<ApiResponse<void>> {
    return this.request<void>(`/transactions/${id}`, {
      method: "DELETE",
    });
  }

  async searchTransactions(
    query: string,
    limit: number = 100,
    offset: number = 0
  ): Promise<ApiResponse<Transaction[]>> {
    const params = new URLSearchParams({
      query,
      limit: String(limit),
      offset: String(offset),
    });
    return this.request<Transaction[]>(`/transactions/search?${params.toString()}`);
  }

  async getFieldValues(
    fieldName: string,
    query?: string,
    limit: number = 20
  ): Promise<ApiResponse<string[]>> {
    const params = new URLSearchParams();
    if (query) {
      params.append("query", query);
    }
    params.append("limit", String(limit));
    return this.request<string[]>(`/transactions/field-values/${fieldName}?${params.toString()}`);
  }

  // Budgets
  async getBudgets(): Promise<ApiResponse<Budget[]>> {
    return this.request<Budget[]>("/budgets");
  }

  async getBudgetsSummary(period?: string): Promise<ApiResponse<BudgetsSummaryResponse>> {
    const params = period ? `?period=${period}` : "";
    return this.request<BudgetsSummaryResponse>(`/budgets/summary${params}`);
  }

  async getBudgetSummary(id: string, period?: string): Promise<ApiResponse<BudgetSummary>> {
    const params = period ? `?period=${period}` : "";
    return this.request<BudgetSummary>(`/budgets/${id}/summary${params}`);
  }

  async createBudget(budget: { category_id: string; monthly_limit: number; name?: string }): Promise<ApiResponse<Budget>> {
    return this.request<Budget>("/budgets", {
      method: "POST",
      body: JSON.stringify(budget),
    });
  }

  async updateBudget(id: string, updates: { monthly_limit?: number; name?: string }): Promise<ApiResponse<Budget>> {
    return this.request<Budget>(`/budgets/${id}`, {
      method: "PUT",
      body: JSON.stringify(updates),
    });
  }

  async deleteBudget(id: string): Promise<ApiResponse<void>> {
    return this.request<void>(`/budgets/${id}`, { method: "DELETE" });
  }

  async upsertBudgetOverride(budgetId: string, period: string, monthlyLimit: number): Promise<ApiResponse<BudgetOverride>> {
    return this.request<BudgetOverride>(`/budgets/${budgetId}/overrides?period=${period}`, {
      method: "POST",
      body: JSON.stringify({ monthly_limit: monthlyLimit }),
    });
  }

  async deleteBudgetOverride(budgetId: string, period: string): Promise<ApiResponse<void>> {
    return this.request<void>(`/budgets/${budgetId}/overrides/${period}`, { method: "DELETE" });
  }

  async setRecurring(
    transactionId: string,
    payload: { is_recurring: boolean; recurrence_period?: string | null; recurring_key?: string | null }
  ): Promise<ApiResponse<{ updated: boolean; recurring_key: string | null }>> {
    return this.request(`/transactions/${transactionId}/recurring`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  }

  async getRecurringCount(
    recurringKey: string
  ): Promise<{ data: { count: number } }> {
    return this.request(`/transactions/recurring/${encodeURIComponent(recurringKey)}/count`);
  }

  async cancelRecurring(
    recurringKey: string
  ): Promise<{ data: { updated_count: number } }> {
    return this.request(`/transactions/recurring/${encodeURIComponent(recurringKey)}/cancel`, {
      method: "PATCH",
    });
  }

  // Tags (now under transactions)
  async getTags(): Promise<ApiResponse<Tag[]>> {
    return this.request<Tag[]>("/transactions/tags");
  }

  async createTag(tag: Omit<Tag, "id" | "usage_count">): Promise<ApiResponse<Tag>> {
    return this.request<Tag>("/transactions/tags", {
      method: "POST",
      body: JSON.stringify(tag),
    });
  }

  async updateTag(
    id: string,
    updates: Partial<Tag>
  ): Promise<ApiResponse<Tag>> {
    return this.request<Tag>(`/transactions/tags/${id}`, {
      method: "PATCH",
      body: JSON.stringify(updates),
    });
  }

  async deleteTag(id: string): Promise<ApiResponse<void>> {
    return this.request<void>(`/transactions/tags/${id}`, {
      method: "DELETE",
    });
  }

  async searchTags(query: string, limit: number = 20): Promise<ApiResponse<Tag[]>> {
    return this.request<Tag[]>(`/transactions/tags/search?query=${encodeURIComponent(query)}&limit=${limit}`);
  }

  async getTag(tagId: string): Promise<ApiResponse<Tag>> {
    return this.request<Tag>(`/transactions/tags/${tagId}`);
  }

  async upsertTag(tag: Omit<Tag, "id" | "usage_count">): Promise<ApiResponse<{ id: string }>> {
    return this.request<{ id: string }>("/transactions/tags/upsert", {
      method: "POST",
      body: JSON.stringify(tag),
    });
  }

  // Categories
  async getCategories(transactionType?: "debit" | "credit"): Promise<ApiResponse<Category[]>> {
    const params = new URLSearchParams();
    if (transactionType) {
      params.append("transaction_type", transactionType);
    }
    const queryString = params.toString();
    const url = `/transactions/categories${queryString ? `?${queryString}` : ""}`;
    return this.request<Category[]>(url);
  }

  async searchCategories(
    query: string,
    limit: number = 20,
    transactionType?: "debit" | "credit"
  ): Promise<ApiResponse<Category[]>> {
    const params = new URLSearchParams();
    params.append("query", query);
    params.append("limit", limit.toString());
    if (transactionType) {
      params.append("transaction_type", transactionType);
    }
    return this.request<Category[]>(`/transactions/categories/search?${params.toString()}`);
  }

  async getCategory(categoryId: string): Promise<ApiResponse<Category>> {
    return this.request<Category>(`/transactions/categories/${categoryId}`);
  }

  async createCategory(categoryData: {
    name: string;
    color?: string;
    parent_id?: string;
    sort_order?: number;
    transaction_type?: "debit" | "credit" | null;
  }): Promise<ApiResponse<{ id: string }>> {
    return this.request<{ id: string }>("/transactions/categories", {
      method: "POST",
      body: JSON.stringify(categoryData),
    });
  }

  async updateCategory(
    categoryId: string,
    categoryData: {
      name?: string;
      color?: string;
      parent_id?: string;
      sort_order?: number;
      transaction_type?: "debit" | "credit" | null;
    }
  ): Promise<ApiResponse<Category>> {
    return this.request<Category>(`/transactions/categories/${categoryId}`, {
      method: "PUT",
      body: JSON.stringify(categoryData),
    });
  }

  async deleteCategory(categoryId: string): Promise<void> {
    await this.request<void>(`/transactions/categories/${categoryId}`, {
      method: "DELETE",
    });
  }

  async upsertCategory(categoryData: {
    name: string;
    color?: string;
    parent_id?: string;
    sort_order?: number;
    transaction_type?: "debit" | "credit" | null;
  }): Promise<ApiResponse<{ id: string }>> {
    return this.request<{ id: string }>("/transactions/categories/upsert", {
      method: "POST",
      body: JSON.stringify(categoryData),
    });
  }

  async predictCategory(description: string): Promise<ApiResponse<Category | null>> {
    const params = new URLSearchParams({ description });
    return this.request<Category | null>(`/transactions/predict-category?${params.toString()}`);
  }

  // Suggestions (now under transactions)
  async getTransferSuggestions(): Promise<ApiResponse<TransferSuggestion[]>> {
    return this.request<TransferSuggestion[]>("/transactions/suggestions/transfers");
  }

  async getRefundSuggestions(): Promise<ApiResponse<RefundSuggestion[]>> {
    return this.request<RefundSuggestion[]>("/transactions/suggestions/refunds");
  }

  async getSuggestionsSummary(): Promise<ApiResponse<Record<string, unknown>>> {
    return this.request<Record<string, unknown>>("/transactions/suggestions/summary");
  }

  // File upload
  async getUploadUrl(filename: string): Promise<ApiResponse<{ upload_url: string; file_id: string }>> {
    return this.request<{ upload_url: string; file_id: string }>("/upload/url", {
      method: "POST",
      body: JSON.stringify({ filename }),
    });
  }

  // Sync
  async syncGmail(): Promise<ApiResponse<{ message: string }>> {
    return this.request<{ message: string }>("/sync/gmail", {
      method: "POST",
    });
  }

  async syncSplitwise(): Promise<ApiResponse<{ message: string }>> {
    return this.request<{ message: string }>("/sync/splitwise", {
      method: "POST",
    });
  }

  // Settlements
  async getSettlementSummary(filters?: {
    date_range_start?: string;
    date_range_end?: string;
    min_amount?: number;
  }): Promise<ApiResponse<SettlementSummary>> {
    const params = new URLSearchParams();
    if (filters?.date_range_start) params.append('date_range_start', filters.date_range_start);
    if (filters?.date_range_end) params.append('date_range_end', filters.date_range_end);
    if (filters?.min_amount !== undefined) params.append('min_amount', filters.min_amount.toString());

    return this.request<SettlementSummary>(`/settlements/summary?${params.toString()}`);
  }

  async getSettlementDetail(
    participant: string,
    filters?: {
      date_range_start?: string;
      date_range_end?: string;
      min_amount?: number;
    }
  ): Promise<ApiResponse<SettlementDetail>> {
    const params = new URLSearchParams();
    if (filters?.date_range_start) params.append('date_range_start', filters.date_range_start);
    if (filters?.date_range_end) params.append('date_range_end', filters.date_range_end);
    if (filters?.min_amount !== undefined) params.append('min_amount', filters.min_amount.toString());

    return this.request<SettlementDetail>(`/settlements/participant/${encodeURIComponent(participant)}?${params.toString()}`);
  }

  async getSettlementParticipants(): Promise<ApiResponse<{ participants: string[] }>> {
    return this.request<{ participants: string[] }>('/settlements/participants');
  }

  async getSplitwiseFriends(): Promise<SplitwiseFriend[]> {
    // Backend returns a plain JSON array, not wrapped in ApiResponse
    return this.request<SplitwiseFriend[]>('/splitwise/friends') as unknown as Promise<SplitwiseFriend[]>;
  }

  async getSplitwiseFriendExpenses(splitwiseId: number): Promise<SplitwiseFriendExpense[]> {
    return this.request<SplitwiseFriendExpense[]>(`/splitwise/friend/${splitwiseId}/expenses`) as unknown as Promise<SplitwiseFriendExpense[]>;
  }

  // Email linking
  async searchTransactionEmails(
    transactionId: string,
    filters: EmailSearchFilters
  ): Promise<ApiResponse<EmailMetadata[]>> {
    const params = new URLSearchParams();

    if (filters.date_offset_days !== undefined) {
      params.append('date_offset_days', filters.date_offset_days.toString());
    }
    if (filters.include_amount_filter !== undefined) {
      params.append('include_amount_filter', filters.include_amount_filter.toString());
    }
    if (filters.start_date) {
      params.append('start_date', filters.start_date);
    }
    if (filters.end_date) {
      params.append('end_date', filters.end_date);
    }
    if (filters.custom_search_term) {
      params.append('custom_search_term', filters.custom_search_term);
    }
    if (filters.search_amount !== undefined) {
      params.append('search_amount', filters.search_amount.toString());
    }
    if (filters.also_search_amount_minus_one !== undefined) {
      params.append('also_search_amount_minus_one', filters.also_search_amount_minus_one.toString());
    }
    if (filters.amount_tolerance !== undefined) {
      params.append('amount_tolerance', filters.amount_tolerance.toString());
    }
    if (filters.verify_body_amount !== undefined) {
      params.append('verify_body_amount', filters.verify_body_amount.toString());
    }

    return this.request<EmailMetadata[]>(
      `/transactions/${transactionId}/emails/search?${params.toString()}`
    );
  }

  async getEmailDetails(
    transactionId: string,
    messageId: string
  ): Promise<ApiResponse<EmailDetails>> {
    return this.request<EmailDetails>(
      `/transactions/${transactionId}/emails/${messageId}`
    );
  }

  async linkEmailToTransaction(
    transactionId: string,
    messageId: string
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(
      `/transactions/${transactionId}/emails/link`,
      {
        method: 'POST',
        body: JSON.stringify({ message_id: messageId }),
      }
    );
  }

  async unlinkEmailFromTransaction(
    transactionId: string,
    messageId: string
  ): Promise<ApiResponse<Transaction>> {
    return this.request<Transaction>(
      `/transactions/${transactionId}/emails/${messageId}`,
      {
        method: 'DELETE',
      }
    );
  }

  async getTransactionSourcePdf(transactionId: string): Promise<Blob> {
    const url = `${this.baseUrl}/transactions/${transactionId}/source-pdf`;
    const response = await fetch(url);

    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`Failed to fetch PDF: ${response.status} ${response.statusText}. ${errorText}`);
    }

    return response.blob();
  }

  // Analytics
  async getExpenseAnalytics(
    filters?: ExpenseAnalyticsFilters
  ): Promise<ApiResponse<ExpenseAnalytics>> {
    const params = new URLSearchParams();

    if (filters) {
      if (filters.date_range) {
        if (filters.date_range.start) {
          params.append("date_range_start", filters.date_range.start);
        }
        if (filters.date_range.end) {
          params.append("date_range_end", filters.date_range.end);
        }
      }
      if (filters.accounts && filters.accounts.length > 0) {
        params.append("accounts", filters.accounts.join(","));
      }
      if (filters.exclude_accounts && filters.exclude_accounts.length > 0) {
        params.append("exclude_accounts", filters.exclude_accounts.join(","));
      }
      if (filters.categories && filters.categories.length > 0) {
        params.append("categories", filters.categories.join(","));
      }
      if (filters.exclude_categories && filters.exclude_categories.length > 0) {
        params.append("exclude_categories", filters.exclude_categories.join(","));
      }
      if (filters.tags && filters.tags.length > 0) {
        params.append("tags", filters.tags.join(","));
      }
      if (filters.exclude_tags && filters.exclude_tags.length > 0) {
        params.append("exclude_tags", filters.exclude_tags.join(","));
      }
      if (filters.direction) {
        params.append("direction", filters.direction);
      }
      if (filters.group_by) {
        params.append("group_by", filters.group_by);
      }
    }

    return this.request<ExpenseAnalytics>(`/transactions/analytics?${params.toString()}`);
  }

  // Workflow
  async startWorkflow(req: WorkflowRunRequest): Promise<WorkflowRunResponse> {
    const res = await this.request<unknown>("/workflow/run", {
      method: "POST",
      body: JSON.stringify(req),
    });
    return res as unknown as WorkflowRunResponse;
  }

  async cancelWorkflow(jobId: string): Promise<WorkflowCancelResponse> {
    const res = await this.request<unknown>(`/workflow/${jobId}/cancel`, {
      method: "POST",
    });
    return res as unknown as WorkflowCancelResponse;
  }

  async getWorkflowStatus(jobId: string): Promise<WorkflowJobStatusResponse> {
    const res = await this.request<unknown>(`/workflow/${jobId}/status`);
    return res as unknown as WorkflowJobStatusResponse;
  }

  streamWorkflowEvents(jobId: string): EventSource {
    return new EventSource(
      `${this.baseUrl}/workflow/${jobId}/stream`
    );
  }

  async getWorkflowPeriodCheck(month?: string): Promise<WorkflowPeriodCheck> {
    const params = month ? `?month=${month}` : "";
    const res = await this.request<unknown>(`/workflow/period-check${params}`);
    return res as unknown as WorkflowPeriodCheck;
  }

  // Email ingestion
  async runEmailIngestion(params?: { since_date?: string; account_ids?: string[] }): Promise<EmailIngestionRunResponse> {
    const res = await this.request<unknown>("/email-ingestion/run", {
      method: "POST",
      body: JSON.stringify(params ?? {}),
    });
    return res as unknown as EmailIngestionRunResponse;
  }

  // Review queue
  async getReviewQueue(review_type?: string): Promise<ReviewQueueResponse> {
    const qs = review_type ? `?review_type=${encodeURIComponent(review_type)}` : "";
    const res = await this.request<unknown>(`/review-queue${qs}`);
    return res as unknown as ReviewQueueResponse;
  }

  async confirmReviewItem(itemId: string, edits?: Record<string, unknown>): Promise<void> {
    await this.request<void>(`/review-queue/${itemId}/confirm`, {
      method: "POST",
      body: JSON.stringify({ edits: edits ?? null }),
    });
  }

  async linkReviewItem(itemId: string, transactionId: string): Promise<void> {
    await this.request<void>(`/review-queue/${itemId}/link`, {
      method: "POST",
      body: JSON.stringify({ transaction_id: transactionId }),
    });
  }

  async deleteReviewItem(itemId: string): Promise<void> {
    await this.request<void>(`/review-queue/${itemId}`, { method: "DELETE" });
  }

  async rejectReviewItem(itemId: string): Promise<void> {
    await this.request<void>(`/review-queue/${itemId}/reject`, { method: "POST" });
  }
}

export const apiClient = new ApiClient();
