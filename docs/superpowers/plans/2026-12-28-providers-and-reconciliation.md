# Model providers and statement reconciliation: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Statement extraction works with OpenAI, Anthropic, Gemini, an OpenAI-compatible endpoint or LandingAI, chosen in Settings, and no statement that fails to reconcile is ever saved.

**Architecture:** LiteLLM sits behind one gateway module. Both extractors (LandingAI, model) return the same table result and upload nothing. The workflow standardizes the rows, reconciles them against totals read from the PDF's text, and only then uploads the CSV and stores rows. Failures are held for the user.

**Tech Stack:** FastAPI, SQLAlchemy async, Alembic, LiteLLM 1.112.3, PyMuPDF, Next.js 15, TanStack Query.

**Spec:** `docs/superpowers/specs/2026-12-28-providers-and-reconciliation-design.md`

## Global Constraints

- Work in a git worktree on a branch from local `main`, never in the live checkout.
- Never run tests or migrations against the live database. Use a throwaway Postgres:
  `DB_HOST=localhost DB_PORT=55432 DB_NAME=marty_test DB_USER=postgres DB_PASSWORD=test`.
  Also set `GOOGLE_REFRESH_TOKEN=dummy GOOGLE_CLIENT_ID=dummy GOOGLE_CLIENT_SECRET=dummy`.
- Record the failing tests before the first change (about 27). Add none.
- Do not touch `marty-*` containers, and do not merge, push or deploy without the user.
- `litellm = "1.112.3"` exactly. Only `src/services/llm/gateway.py` imports it. No proxy extras.
- Keys are stored with `secret_box`, passed per call, never exported to the environment, never returned by an API, never logged, and never left in an exception message.
- No model name is fixed in code.
- One uvicorn worker.
- The repository is public: no real statement text, account numbers, names or amounts in code, fixtures or commit messages.
- No paid model call in tests. Real calls happen only in Task 9, with the user's keys, capped at $2 per provider, Gemini first.
- Reconciliation tolerance: `Decimal("1.00")`.

## Review Focus

1. A held statement's CSV must not reach `{month}/extracted_data/`: the month-wide standardization step would ingest it. (Task 7)
2. A model refusing, returning prose or a truncated table: held or errored with a reason, never marked done. (Tasks 6, 7)
3. Provider error messages often echo part of the key: nothing of it may reach logs or responses. (Task 1)
4. The next run must not pay to extract a held statement again. (Task 7)
5. "Accept anyway" clicked twice must not duplicate rows. (Task 8)

---

### Task 1: LiteLLM gateway

**Files:** Modify `backend/pyproject.toml`, `backend/poetry.lock`. Create `backend/src/services/llm/{__init__,gateway}.py`. Test `backend/tests/test_llm_gateway.py`.

**Produces:**

```python
Provider = Literal["openai", "anthropic", "gemini", "custom"]

@dataclass(frozen=True)
class Connection:
    provider: Provider
    api_key: str | None = field(repr=False)
    base_url: str | None = None          # "custom" only

@dataclass(frozen=True)
class Completion:
    data: BaseModel
    cost_usd: float | None
    model: str

@dataclass(frozen=True)
class Capabilities:
    answers: bool; structured: bool; reads_pdf: bool; reads_images: bool; error: str | None

class LLMError(Exception):
    kind: Literal["auth", "not_found", "unsupported", "rate_limit", "connection", "bad_response"]

def complete_structured(connection, model: str, *, instructions: str, schema: type[BaseModel],
                        pdf: bytes | None = None, text: str | None = None,
                        images: list[bytes] | None = None) -> Completion
def check_capabilities(connection, model: str) -> Capabilities
def suggested_models(provider: Provider) -> list[str]
```

- [ ] Set `python = ">=3.11,<3.16"`, `openai = "^2.20"`, `litellm = "1.112.3"`; `poetry lock`; `poetry install`. (A trial resolve on 2026-12-28 succeeded: openai 2.54.0, pydantic 2.14.4.)
- [ ] Write failing tests with `litellm.completion` monkeypatched:
  - `test_key_and_base_url_are_passed_per_call`: they appear in the call kwargs; `os.environ` is unchanged.
  - `test_custom_endpoint_uses_openai_format`: provider `custom` routes as OpenAI-compatible with `base_url`.
  - `test_errors_are_classified_and_scrubbed`: an auth error whose message contains `sk-test-SECRET123` raises `LLMError(kind="auth")`; the secret is absent from `str(e)`, `repr(e)`, `e.__cause__`, `e.__context__` and `caplog`.
  - `test_unparseable_reply_is_bad_response`: prose, and JSON missing a field, both raise `bad_response`.
  - `test_importing_gateway_disables_telemetry`.
  - `test_only_gateway_imports_litellm`: scan `src/` for `litellm` imports.
- [ ] Implement. Raise `LLMError` with `from None` and a message built from the error class and status only. A model without native JSON schema support gets the schema in the prompt, then pydantic validation.
- [ ] Run the tests, then the full suite against the baseline. Commit.

### Task 2: Connections and task assignment

**Files:** Create migration `r3s4t5u6v7w8_add_llm_connections.py` (down `q2r3s4t5u6v7`), `database_manager/models/llm_connection.py`, `services/llm/settings_store.py`, `apis/routes/model_routes.py`, `apis/schemas/models.py`. Modify `models/__init__.py`, `email_ingestion/credential_store.py` (`encrypted_samples`), `utils/settings.py`, `main.py`, both compose files, `.env.example`. Test `tests/test_model_settings.py`, `tests/test_model_routes.py`.

**Produces:** table `llm_connections(provider PK, api_key TEXT encrypted NULL, base_url TEXT NULL, updated_at)`; settings keys `llm.default` and `llm.task.statement_extraction` in `app_settings` as JSON `{"provider","model"}`.

```python
TASKS = ("statement_extraction",)

@dataclass(frozen=True)
class Resolved:
    provider: Provider | Literal["landingai"]
    model: str | None
    connection: Connection | None

async def resolve(task: str) -> Resolved      # raises NoModelConfigured
```

Resolution order: task override, then default, then `landingai` if a LandingAI key exists. A key saved in the app wins over `.env` (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `VISION_AGENT_API_KEY`).

Routes under `/api/models`, behind auth, using the no-echo 422 route class as `gmail_routes` does:
`GET ""`, `PUT|DELETE /connections/{provider}`, `POST /connections/{provider}/test`, `PUT /default`, `PUT /tasks/{task}`, `GET /suggestions/{provider}`. `landingai` is a valid provider for connections and for `statement_extraction`, never for the default.

- [ ] Failing tests: `test_env_landingai_only_resolves_to_landingai`; `test_task_override_beats_default`; `test_app_key_beats_env_key`; `test_nothing_configured_raises`; `test_get_never_returns_key` (only `{"set": true, "last4": "1234", "source": "app"}`); `test_key_is_encrypted_at_rest`; `test_startup_key_check_covers_llm_connections`; `test_removing_connection_in_use_returns_409`; `test_landingai_cannot_be_default`; `test_custom_requires_http_url_and_model`.
- [ ] Implement; upgrade and downgrade the migration on the scratch database; run; commit.

### Task 3: Models tab in Settings

**Files:** Create `frontend/src/components/settings/model-settings.tsx`, `frontend/src/hooks/use-model-settings.ts`. Modify `app/settings/page.tsx` (tab `models`), `lib/api/client.ts`, `lib/types/index.ts`.

Layout is the spec's sketch. The task row is under a collapsed "Choose per task". Model field: suggestions plus free text. LandingAI is offered only in the task row. Under the selectors, exactly:
"Statements are sent to the provider you choose. A Gemini key without billing lets Google use what you send to improve its products."
When a default is set and LandingAI would no longer be used, say which model extraction will use.

- [ ] Implement; `npm run type-check`, `npm run lint` (0 errors), `npm run build`; commit.

### Task 4: Totals readers and the check

**Files:** Create `services/statement_processor/totals.py`, `services/statement_processor/reconciliation.py`. Test `tests/test_reconciliation.py`.

**Produces:**

```python
@dataclass(frozen=True)
class Totals:
    kind: Literal["card", "savings"]
    opening: Decimal          # card: previous balance
    closing: Decimal          # card: total amount due

def read_totals(pdf_path, parser_key: str) -> Totals | None   # None: not readable

@dataclass(frozen=True)
class Reconciliation:
    ok: bool
    reason: Literal["matched", "mismatch", "no_totals"]
    printed_change: Decimal | None     # closing - opening
    extracted_change: Decimal | None   # card: debits - credits; savings: credits - debits
    difference: Decimal | None

def reconcile(rows: list[dict], totals: Totals | None) -> Reconciliation
```

`rows` are standardized records (`amount`, `transaction_type`, `_skip_reason`); rows with a skip reason do not count.

All seven parser keys get a reader, reading the PDF's text by code (no model). Use word positions where labels and values are in separate columns (Cashback SBI, HDFC). Printed lines that make up each card summary: Axis Atlas "Previous Balance - Payments - Credits + Purchase + Cash Advance + Other = Total Payment Due"; SBI "Previous Balance / Total Outstanding"; HDFC "Previous Statement Dues / Total Amount Due"; ICICI "Previous Balance / Total Amount Due". A credit balance is negative.

- [ ] Failing tests: `test_card_match`, `test_card_missing_row_is_mismatch` (difference equals the row), `test_one_rupee_tolerance` (1.00 ok, 1.01 not), `test_savings_direction` (a debit read as a credit is a mismatch), `test_skipped_rows_ignored`, `test_no_totals`, and per parser `test_reads_totals[parser]` on a synthetic PDF built with PyMuPDF that mimics the layout, plus `test_unrecognised_layout_returns_none[parser]`.
- [ ] Implement; run; commit.

### Task 5: Replay over processed statements (gate)

**Files:** Create `backend/scripts/replay_reconciliation.py`. Test `tests/test_replay_reconciliation.py` (fake storage).

For each `{month}/unlocked_statements/{slug}_{date}.pdf` with a matching `extracted_data/{slug}_{date}.csv`: standardize the CSV with that parser, `read_totals`, `reconcile`. Print one line per statement (slug, date, reason, difference) and a per-bank count. Read-only: no database, no uploads, no model calls. Flag `--months N` (default 6).

- [ ] Test, implement.
- [ ] Run it on the real statements (GCS credentials mounted read-only). Fix readers until every failure is explained. Report each remaining failure to the user with its cause.
- [ ] **Stop and ask the user before Task 7** if any bank's correct statements still fail. Commit.

### Task 6: One extractor interface

**Files:** Modify `services/statement_processor/document_extractor.py`, `schemas.py`, `pdf_page_filter.py` (only if it needs a client). Create `services/statement_processor/model_extractor.py`. Test `tests/test_model_extractor.py`, update `tests/test_cashback_sbi_schema.py` if needed.

**Produces:** both extractors expose
`extract_from_pdf(pdf_path, parser_key, account_slug, save_results=True, email_date=None) -> dict` with today's keys (`success`, `saved_path`, `csv_intended_cloud_path`, `row_count`, `kept_pages`, `error`) plus `provider`, `model`, `cost_usd`, and **no upload**. `get_document_extractor(resolved: Resolved)` returns the right one.

The model extractor runs the existing page filter, then sends: the filtered PDF if the model reads PDFs; else page text; else (no text) page images; else fails with "this model cannot read scanned statements". Instructions are the existing `BANK_STATEMENT_MODELS[parser_key]` field description, so column names are unchanged.

- [ ] Failing tests: `test_pdf_model_gets_pdf`, `test_text_only_model_gets_text`, `test_scanned_without_vision_fails_with_reason`, `test_table_becomes_csv`, `test_bad_response_is_failure_not_empty`, `test_extractor_does_not_upload` (both extractors).
- [ ] Implement; run; commit.

### Task 7: Reconcile, hold, record

**Files:** Migration `s4t5u6v7w8x9_add_statement_checks.py`; modify the log model, `statement_log_operations.py`, `statement_extractor_helper.py`, `statement_workflow.py`, `pending_csv.py`. Test `tests/test_statement_holding.py`.

**Produces:** log columns `extraction_provider`, `extraction_model`, `extraction_cost` (numeric), `reconciliation` (JSONB), `held_csv_path`. Status `held`, placed after `pdf_stored` and before `csv_extracted` in both status-order arrays. Held CSVs live at `{month}/held/{slug}_{date}.csv`.

Order per statement: unlock, empty check, extract, standardize in memory, `reconcile`, then either upload to `extracted_data/` and continue as today, or upload to `held/`, set `held`, emit `statement_held` with printed, extracted and difference, and return `{"held": True}`. A held statement counts as unfinished for `last_statement_date`. Run extraction in `asyncio.to_thread`. The model is resolved once per run; `NoModelConfigured` fails the statement step with a message pointing to Settings, and alerts and Splitwise still run.

- [ ] Failing tests: `test_match_uploads_and_stores`; `test_mismatch_holds_and_writes_nothing` (no `extracted_data/` object, no transactions, including after `_standardize_and_combine_all_data`); `test_no_totals_holds`; `test_held_is_not_extracted_again`; `test_override_does_extract_held_again`; `test_held_does_not_advance_last_statement_date`; `test_failed_extraction_is_not_held_or_done`; `test_held_upload_failure_keeps_csv_and_never_ingests`.
- [ ] Implement; upgrade and downgrade on scratch; run; commit.

### Task 8: Held statements on the Review page

**Files:** Create `apis/routes/held_statement_routes.py`, `services/statement_processor/held.py`, `frontend/src/components/review/held-statements.tsx`, `frontend/src/hooks/use-held-statements.ts`. Modify `main.py`, `components/review/review-queue.tsx`, `lib/api/client.ts`, types, workflow progress labels for `statement_held`. Test `tests/test_held_statements.py`.

Routes: `GET /api/statements/held`; `POST /api/statements/held/{id}/accept`; `POST /api/statements/held/{id}/reextract` with optional `{provider, model}`.

Accept claims the row first (`UPDATE ... WHERE status='held' RETURNING`), then moves the CSV to `extracted_data/`, stores rows through the same path as the workflow and sets `db_inserted`. A failure puts it back to `held`. Re-extract reads the unlocked PDF from storage and runs Task 7's check again.

- [ ] Failing tests: `test_list_shows_totals_difference_and_rows`; `test_accept_stores_rows_once`; `test_second_accept_is_409`; `test_accept_failure_stays_held`; `test_reextract_that_matches_is_stored`; `test_reextract_that_fails_stays_held`; `test_routes_require_auth`.
- [ ] Implement backend and UI (printed totals, extracted totals, difference, rows, the two actions with a confirmation on Accept). Run tests, type-check, lint, build; commit.

### Task 9: Provider check and docs

**Files:** Create `backend/scripts/check_provider.py`, `docs/models-setup.md`. Modify `README.md`.

`check_provider.py --provider P --model M --max-usd 2 [--banks a,b]`: uses the stored connection, extracts the latest statement per bank, reconciles, prints bank, result, rows, difference, cost and running total; stops before the cap would be passed; writes nothing to the database or storage.

- [ ] Tests with a fake extractor: `test_stops_at_cap`, `test_writes_nothing`. Implement; commit.
- [ ] Document setup per provider, the own-endpoint option, held statements, and which providers are untested.

## Going live (with the user)

1. Back up the database and keep a rollback image of backend and frontend.
2. Merge, rebuild, recreate. Extraction stays on LandingAI.
3. Run one workflow; confirm nothing is wrongly held.
4. The user adds a Gemini key (billing on) in Settings; run `check_provider.py`; then OpenAI, then Anthropic, as keys are available. Endpoint path: test against a hosted OpenAI-compatible service.

Rollback note: the old code does not know `held`, and would extract those statements again and save them unchecked. Resolve held statements before rolling back.
