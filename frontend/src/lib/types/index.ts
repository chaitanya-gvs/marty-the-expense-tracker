export interface Transaction {
  id: string;
  date: string;
  transaction_time?: string | null; // HH:MM:SS from backend, null when not captured
  account: string;
  description: string;
  original_description?: string; // Raw bank narration, before any user edits
  category: string;
  subcategory?: string;
  direction: "debit" | "credit";
  amount: number;
  net_amount?: number;
  split_share_amount: number;
  tags: string[];
  notes?: string;
  is_shared: boolean;
  is_refund: boolean;
  is_split: boolean;
  is_transfer: boolean;
  is_flagged?: boolean;
  is_grouped_expense?: boolean;
  is_recurring?: boolean;
  recurrence_period?: 'monthly' | 'quarterly' | 'yearly' | 'custom' | null;
  recurring_key?: string | null;
  split_breakdown?: SplitBreakdown;
  paid_by?: string;
  split_id?: string | null; // pieces of one row
  group_id?: string | null; // separate rows put together
  split_parent?: SplitParent | null; // group members that are split pieces only
  group_label?: string | null; // grouped members of a split only
  related_mails?: string[]; // Array of Gmail message IDs
  source_file?: string;
  raw_data?: unknown;
  created_at: string;
  updated_at: string;
  status: "reviewed" | "needs_review" | "uncertain";
  is_deleted?: boolean;
  deleted_at?: string | null;
  original_date?: string | null;
}

export interface SplitParent {
  id: string;
  description: string;
  amount: number;
}

export interface SplitEntry {
  participant: string;
  amount: number | null;
  paid_share?: number; // Amount this participant actually paid
  net_balance?: number; // Net balance for this participant
}

export interface SplitBreakdown {
  mode: "equal" | "custom";
  include_me: boolean;
  entries: SplitEntry[];
  paid_by?: string; // Who actually paid for this transaction
  total_participants?: number; // Total number of participants
  participants?: string[]; // Legacy flat participant list
  custom_amounts?: Record<string, number>; // Legacy custom amounts map
}

export interface RelatedMail {
  id: string;
  subject: string;
  date: string;
  gmail_link: string;
}

export interface Budget {
  id: string;
  category_id: string;
  category_name: string;
  monthly_limit: number;
  name?: string | null;
  created_at: string;
  updated_at: string;
}

export interface BudgetOverride {
  id: string;
  budget_id: string;
  period: string; // 'YYYY-MM'
  monthly_limit: number;
}

export interface CommittedItem {
  recurring_key?: string | null;
  description: string;
  amount: number;
  recurrence_period?: string | null;
  is_projected: boolean;
}

export interface BudgetSummary extends Budget {
  effective_limit: number;
  has_override: boolean;
  committed_spend: number;
  variable_spend: number;
  headroom: number;
  utilisation_pct: number; // 0-100+
  committed_items: CommittedItem[];
}

export interface RecurringGap {
  id: string;
  name: string;
  recurring_count: number;
  projected_amount: number;
}

export interface VariableGap {
  id: string;
  name: string;
  variable_spend: number;
  transaction_count: number;
}

export interface BudgetCoverageGaps {
  recurring_gaps: RecurringGap[];
  variable_gaps: VariableGap[];
}

export interface BudgetsSummaryResponse {
  budgets: BudgetSummary[];
  coverage_gaps: BudgetCoverageGaps;
  period: string;
}

export interface Category {
  id: string;
  name: string;
  slug: string;
  color?: string;
  parent_id?: string;
  sort_order: number;
  is_active: boolean;
  transaction_type?: "debit" | "credit" | null;
  created_at: string;
  updated_at: string;
}

export interface Tag {
  id: string;
  name: string;
  color: string;
  usage_count: number;
}

export interface SettlementEntry {
  participant: string;
  amount_owed_to_me: number;
  amount_i_owe: number;
  net_balance: number;
  transaction_count: number;
  payment_count?: number;
  splitwise_balance?: number;
  balance_synced_at?: string;
  has_discrepancy?: boolean;
}

export interface SettlementSummary {
  total_amount_owed_to_me: number;
  total_amount_i_owe: number;
  net_total_balance: number;
  participant_count: number;
  settlements: SettlementEntry[];
}

export interface SettlementTransaction {
  id: string;
  date: string;
  description: string;
  amount: number;
  my_share: number;
  participant_share: number;
  paid_by: string;
  split_breakdown: SplitBreakdown;
  group_name?: string;
}

export interface PaymentHistoryEntry {
  id: string;
  date: string;
  amount: number;
  description: string;
  paid_by?: string;
}

export interface SettlementDetail {
  participant: string;
  net_balance: number;
  transactions: SettlementTransaction[];
  total_shared_amount: number;
  payment_history: PaymentHistoryEntry[];
  splitwise_balance?: number;
  balance_synced_at?: string;
  has_discrepancy?: boolean;
}

export interface TransactionFilters {
  date_range?: {
    start?: string;
    end?: string;
  };
  accounts?: string[];
  /**
   * Accounts to explicitly exclude from results.
   * Only one of accounts or exclude_accounts should typically be set.
   */
  exclude_accounts?: string[];
  categories?: string[];
  /**
   * Categories to explicitly exclude from results.
   * Only one of categories or exclude_categories should typically be set.
   */
  exclude_categories?: string[];
  tags?: string[];
  participants?: string[];
  /**
   * Participants to explicitly exclude from results.
   * Only one of participants or exclude_participants should typically be set.
   */
  exclude_participants?: string[];
  amount_range?: {
    min: number;
    max: number;
  };
  direction?: "debit" | "credit";
  transaction_type?: "all" | "shared" | "refunds" | "transfers";
  search?: string;
  include_uncategorized?: boolean;
  /**
   * Filter by flagged status. When set to true, only flagged transactions are shown.
   * When set to false, only non-flagged transactions are shown.
   * When undefined, all transactions are shown.
   */
  flagged?: boolean;
  /**
   * Direct filter by shared status. When set to false, only personal (non-shared) expenses are returned.
   */
  is_shared?: boolean;
  /**
   * Filter by split status. When set to false, split transactions (is_split=true) are excluded.
   * When set to true, only split transactions are shown.
   * When undefined, all transactions are shown.
   */
  is_split?: boolean;
  /**
   * Filter by grouped expense status. When set to true, only grouped transactions are shown.
   * When undefined, all transactions are shown.
   */
  is_grouped_expense?: boolean;
}

export interface TransactionSort {
  field: keyof Transaction;
  direction: "asc" | "desc";
}

export interface PaginationParams {
  page: number;
  limit: number;
}

export interface ApiResponse<T> {
  data: T;
  pagination?: {
    page: number;
    limit: number;
    total: number;
    total_pages: number;
    total_debits?: number;
    total_credits?: number;
  };
  message?: string;
}

export interface TransferSuggestion {
  transactions: Transaction[];
  confidence: number;
  reason: string;
}

export interface RefundSuggestion {
  parent: Transaction;
  child: Transaction;
  confidence: number;
  reason: string;
}

export interface EmailMetadata {
  id: string;
  subject: string;
  sender: string;
  date: string;
  snippet: string;
  account?: string; // "primary" or "secondary"
}

export interface EmailAttachment {
  filename: string;
  mime_type: string;
  size: number;
  attachment_id?: string;
}

export interface UberTripInfo {
  amount?: string;
  date?: string;
  start_time?: string;
  end_time?: string;
  from_location?: string;
  to_location?: string;
  distance?: string;
  duration?: string;
  vehicle_type?: string;
}

export interface SwiggyOrderInfo {
  amount?: string;
  restaurant_name?: string;
  order_id?: string;
  delivery_address?: string;
  order_time?: string;
  order_date?: string;  // Full date (e.g., "Jan 26, 2026")
  order_type?: string;  // "Dineout" or "Food Delivery"
  items?: Array<{       // Order items (for food delivery)
    name: string;
    quantity?: number;
  }>;
  num_diners?: number;  // Number of diners (for Dineout)
  savings?: string;     // Discount/savings amount
}

export interface MerchantInfo {
  merchant_name: string;
  merchant_type: 'food_delivery' | 'ride_sharing' | 'ecommerce' | 'other';
  amount?: string;
  order_id?: string;
}

export interface EmailPayload {
  mimeType?: string;
  body?: { data?: string };
  parts?: EmailPayload[];
}

export interface RawEmailMessage {
  payload?: EmailPayload;
}

export interface EmailDetails extends EmailMetadata {
  body: string;
  attachments?: EmailAttachment[];
  raw_message?: RawEmailMessage;
  uber_trip_info?: UberTripInfo;
  swiggy_order_info?: SwiggyOrderInfo;
  merchant_info?: MerchantInfo;
}

export interface EmailSearchFilters {
  date_offset_days?: number;
  start_date?: string;
  end_date?: string;
  include_amount_filter: boolean;
  custom_search_term?: string;
  search_amount?: number; // Optional override for search amount (e.g., rounded amount for UPI)
  also_search_amount_minus_one?: boolean; // Also search for amount-1 (for UPI rounding scenarios)
  amount_tolerance?: number; // Search integer amounts in range [amount - tolerance, amount]
  verify_body_amount?: boolean; // Fetch each candidate email body and verify ceil(fare) window against bank debit
}

export interface ExpenseAnalyticsItem {
  group_key: string;
  color?: string | null;
  amount: number;
  count: number;
  category?: string;
  tag?: string;
  month?: string;
}

export interface ExpenseAnalytics {
  group_by: "category" | "tag" | "month" | "account" | "category_month" | "tag_month" | "tag_category";
  data: ExpenseAnalyticsItem[];
  summary: {
    total_amount: number;
    total_count: number;
    average_amount: number;
  };
}

export interface ExpenseAnalyticsFilters {
  date_range?: {
    start?: string;
    end?: string;
  };
  accounts?: string[];
  exclude_accounts?: string[];
  categories?: string[];
  exclude_categories?: string[];
  tags?: string[];
  exclude_tags?: string[];
  direction?: "debit" | "credit";
  group_by?: "category" | "tag" | "month" | "account" | "category_month" | "tag_month" | "tag_category";
}

export interface SplitwiseFriend {
  id: number;
  first_name: string;
  last_name: string | null;    // null when absent in Splitwise
  net_balance: number;          // positive = they owe you, negative = you owe them
}

export interface SplitwiseFriendExpense {
  id: number;
  description: string;
  cost: number;
  date: string;                 // ISO date string (YYYY-MM-DD)
  group_name: string | null;
  category: string | null;
  users: {
    name: string;               // first_name + " " + last_name, trimmed
    paid_share: number;
    owed_share: number;
  }[];
}

export interface ReviewQueueItem {
  id: string;
  review_type: "ambiguous";
  transaction_date: string;
  amount: number;
  description: string;
  account: string;
  direction: "debit" | "credit";
  transaction_type: string;
  reference_number?: string | null;
  ambiguous_candidate_ids?: string[] | null;
  created_at: string;
  resolved_at?: string | null;
  resolution?: string | null;
}

export interface ReviewQueueResponse {
  items: ReviewQueueItem[];
  total: number;
}

export interface EmailIngestionRunResponse {
  processed: number;
  inserted: number;
  skipped: number;
  errors: number;
  accounts: Array<{
    account: string | null;
    processed: number;
    inserted: number;
    skipped: number;
    errors: number;
  }>;
}

export type AccountType = "credit_card" | "savings" | "current" | "cash";

/** Mirrors the backend's AccountOut. The statement password is never returned. */
export interface ManagedAccount {
  id: string;
  slug: string;
  nickname: string | null;
  bank_name: string;
  account_type: AccountType;
  account_number: string;
  statement_sender: string;
  alert_sender: string | null;
  statement_match: string | null;
  parser_key: string | null;
  billing_cycle_start: number | null;
  is_active: boolean;
  has_password: boolean;
  last_statement_date: string | null;
}

export interface AccountCreate {
  nickname: string;
  bank_name: string;
  account_type: AccountType;
  account_number: string;
  statement_sender: string;
  statement_password: string;
  alert_sender?: string | null;
  statement_match?: string | null;
  parser_key?: string | null;
  billing_cycle_start?: number | null;
}

/** Only the fields sent are changed; null clears an optional one. */
export type AccountUpdate = Partial<AccountCreate> & { is_active?: boolean };

export interface ParserKey {
  key: string;
  has_alert_parser: boolean;
}

export type GmailSlot = "primary" | "secondary";

/** Mirrors the backend's GmailConnectionOut. No token is ever returned. */
export interface GmailConnection {
  slot: GmailSlot;
  connected: boolean;
  email: string | null;
  source: "app" | "env" | null;
  method: "oauth" | "app_password" | null;
  status: "connected" | "needs_reconnect" | null;
  error: string | null;
}

export interface GmailStatus {
  client_configured: boolean;
  redirect_uri: string;
  connections: GmailConnection[];
}

/** Providers that take an API key and a model name. */
export type ModelProvider = "openai" | "anthropic" | "gemini" | "custom";

/** LandingAI only extracts statements and has no model to choose. */
export type ConnectionProvider = ModelProvider | "landingai";

export type ModelTask = "statement_extraction";

/** Mirrors the backend's ConnectionOut. No key is ever returned. */
export interface ModelConnection {
  set: boolean;
  last4: string | null;
  source: "app" | "env" | null;
}

export interface CustomModelConnection extends ModelConnection {
  key_set: boolean;
  base_url: string | null;
  model: string | null;
}

export interface ModelChoice {
  provider: ConnectionProvider;
  model: string | null;
}

/** What a task would use now; `error` says why there is nothing. */
export interface ResolvedModel {
  configured: boolean;
  provider: ConnectionProvider | null;
  model: string | null;
  error: string | null;
}

export interface ModelSettings {
  connections: Record<Exclude<ConnectionProvider, "custom">, ModelConnection> & {
    custom: CustomModelConnection;
  };
  default: ModelChoice | null;
  tasks: Record<ModelTask, ModelChoice | null>;
  resolved: Record<ModelTask, ResolvedModel>;
}

export interface ModelConnectionInput {
  /** Left out, a custom endpoint keeps its key while its URL is unchanged; null clears it. */
  api_key?: string | null;
  base_url?: string;
  model?: string;
}

/** An extracted row. With a `skip_reason` it cannot be saved, and only `description` is set. */
export interface HeldRow {
  date: string | null;
  description: string;
  amount: number | null;
  direction: "debit" | "credit" | null;
  skip_reason: string | null;
}

/** A statement held because its rows do not add up. Amounts are decimal strings, null when unknown. */
export interface HeldStatement {
  id: string;
  /** False: it adds up or was accepted, but its rows are not saved yet. */
  held: boolean;
  account: string;
  month: string | null;
  reason: "matched" | "mismatch" | "no_totals" | "parse_failed" | null;
  printed_debits: string | null;
  printed_credits: string | null;
  printed_change: string | null;
  extracted_debits: string | null;
  extracted_credits: string | null;
  extracted_change: string | null;
  difference: string | null;
  provider: string | null;
  model: string | null;
  cost_usd: number | null;
  /** Null if they could not be read. */
  rows: HeldRow[] | null;
  saved_count: number;
  unsaved_count: number;
  can_accept: boolean;
  can_reextract: boolean;
  in_progress: "accept" | "reextract" | null;
  last_error: string | null;
  updated_at: string;
}

export interface ModelTestResult {
  provider: ConnectionProvider;
  model: string | null;
  /** False for LandingAI, which has nothing to check. */
  checked: boolean;
  answers: boolean | null;
  structured: boolean | null;
  reads_pdf: boolean | null;
  reads_images: boolean | null;
  error: string | null;
}
