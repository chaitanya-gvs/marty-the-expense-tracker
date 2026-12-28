# Pluggable extraction, mailbox-driven account onboarding, and drift protection

Status: draft for approval, 2026-12-28

## Intent and why

Marty is being released publicly so that anyone can clone it, self-host it on their own server and keep their expenses in their own hands. Two things block that today:

1. **Statement extraction needs a LandingAI key.** `DocumentExtractor` calls LandingAI `parse` then `extract`. A host with only an OpenAI, Anthropic or Gemini key cannot use the app.
2. **Adding an account is a developer task.** A new bank means a hand-written prompt in `statement_processor/schemas.py`, a `PageFilterConfig`, an entry in `BANK_STATEMENT_MODELS`, a regex parser class under `email_ingestion/parsers/` and a registration in `parsers/__init__.py`. Today that happens in a session with the maintainer, who supplies sample PDFs and mails.

The target user is someone who clones the repo, runs it on their own server, and sets up keys and accounts from the UI. The maintainer's own install must keep working throughout.

## Goals

- Statement extraction works with LandingAI, OpenAI, Anthropic or Gemini, chosen and keyed from the UI.
- Statement and CSV storage works on local disk (default) or GCS.
- A user onboards a new bank account from the UI, using only access to their mailbox, the statement PDF password and (optionally) a sample they upload. The app finds sample statements and alert emails, generates the extraction setup, shows the extracted rows for approval, and saves it.
- Format changes in statements or emails are detected, held back safely, and updated only with the user's approval.
- Secrets stored by the app (API keys, statement passwords) are encrypted at rest.
- Splitwise is optional and linked per user.
- Gmail is connected from inside the app. No pasting tokens into `.env`.
- Accounts can be created and edited from the app.

## Non-goals

- Multi-user or hosted SaaS. One install serves one person or household.
- Rewriting the six existing banks on day one. They keep their current parsers and schemas.
- Building a "supports every bank" claim. The engine covers common formats and says plainly when it cannot.
- Automatic updates of a spec without user approval.

## Anti-goals (a failure even if it works)

- Running code that an LLM wrote on a user's server.
- Silently ingesting rows from a statement that does not reconcile.
- Charging a user LLM costs per email without their knowing.
- Requiring a Google Cloud project just to try the app (only Gmail OAuth is unavoidable).

## Constraints

- Backend FastAPI + SQLAlchemy async + Postgres; frontend Next.js. Migrations apply on startup.
- Current API keys come from `configs/.env` through `src/utils/settings.py`. `.env` stays as a fallback so the maintainer's install is unchanged.
- `accounts.statement_password` is a plain string column today.
- Gmail OAuth requires each self-hoster to create their own Google OAuth client. This needs written setup instructions.
- No route or UI creates an account today.
- Gmail refresh tokens are read from `.env`. `email_ingestion/auth.py` builds the authorization URL and exchanges the code, but only `scripts/regenerate_both_accounts.py` uses it.
- Google requires HTTPS for OAuth redirect URIs and rejects raw IP hosts; localhost is exempt from both ([Manage OAuth Clients](https://support.google.com/cloud/answer/15549257)).
- A Google OAuth app left in "Testing" status issues refresh tokens that expire after 7 days ([production readiness](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview)).
- The account nickname selects the schema, page filter, standardizer and filenames, in places by substring.
- Looking up an account by statement sender returns the first match only.
- No check against statement totals exists today.
- The existing `ReviewQueue` holds parsed transactions waiting on dedup. It needs date, amount and direction, so it cannot store unparseable emails or held statements.

## Approaches considered (extraction setup for new accounts)

- **A. LLM-generated Python parser files.** Matches how the maintainer works today. Rejected: executing LLM-written code on other people's servers.
- **B. LLM reads every alert email at runtime.** No setup step. Rejected as the default: cost on every email, nondeterministic results, user pays without a say. Kept as an opt-in fallback.
- **C. LLM-generated declarative spec run by a generic engine. Chosen.** The spec is stored data: per-account templates with patterns and field mappings for emails, and the extraction prompt, page-filter keywords and column layout for PDFs. A generic engine runs it. Validated against real samples before saving. A bad spec can only mis-parse, not execute anything.

The engine is generic. The specs are per account, and an account usually has several email templates (card debit, UPI, refund, autopay). Spec coverage is bounded by what the spec language can express. The design is honest about that: unmatched mail is parked, never dropped.

## Decided behaviour

**Provider layer.** One extraction interface with providers for LandingAI, OpenAI, Anthropic and Gemini. Provider and key are set in Settings. Keys are stored encrypted in the database and shown masked. `.env` keys keep working.

**Gmail connection.** The user connects Gmail from Settings through Google's consent screen, using their own OAuth client. Tokens are stored encrypted. `.env` tokens keep working. The app shows when a connection has stopped working and offers to reconnect.

**Storage.** One storage interface with local-disk and GCS backends. Local is the default.

**Onboarding.**
- Primary input: the sender email addresses for statements and for alerts. The app searches the mailbox for statements and alerts from those senders.
- Convenience layer, built later: the user types a bank name and the app proposes the usual sender addresses, falling back to asking.
- The user supplies the PDF password (stored encrypted).
- The app generates the spec from the samples found, runs it on them, and shows the extracted rows and a reconciliation result. The user approves before it is saved.
- Specs are versioned, so a bad update can be rolled back.

**Drift protection.**
- Statements are checked after extraction against what the statement prints about itself (total purchases, payments, opening and closing balance) and against a format fingerprint saved at onboarding (column headers, anchor phrases).
- If the check fails, the whole statement is held and no rows are written. Banks that print no usable totals fall back to the fingerprint alone. The user accepted that some bad statements may pass there.
- Emails from a known sender that look like transactions (an amount plus debit or credit wording) but match no template are parked. Known non-transaction mail (OTP, feedback requests, statements notices) is filtered out first. A rising unmatched rate for an account raises a flag.
- The UI shows a banner ("HSBC statement format changed"). The user opens it, the app drafts a new spec from the new sample, runs it on the old samples to catch regressions, shows the rows it would extract, and applies it only on approval. Held statements and parked emails are then reprocessed.
- Unmatched emails wait in a review list by default. An optional setting lets the LLM parse them using the user's key.

## Proposed order of work (each is its own design pass and plan)

1. Accounts and connections: account create/edit in the UI, in-app Gmail connection, encrypted secret storage, dispatch by account ID instead of nickname.
2. Provider layer and keys in the UI, with statement reconciliation.
3. Storage backends (local, GCS).
4. Spec engine, onboarding flow and drift protection (the largest; likely split further into PDF specs, email specs, drift).
5. Release hardening: first-run setup, Gmail OAuth guide, optional Splitwise link, license, docs.

Projects 1 to 3 are prerequisites for 4.

## Left to the builder

- The exact spec schema and the engine's matching language.
- Which encryption scheme and where the master key lives (a generated key file in the data volume is the likely default).
- The data model for held statements, parked emails and spec versions.
- How samples are found in Gmail and how many are needed.
- How Gmail is connected on a server with no domain or HTTPS (a likely answer: redirect to localhost and paste the resulting URL back into the app).
- Per-provider differences in how PDFs are passed (native PDF input versus page images).
- Whether the six existing banks migrate to specs later.

## My calls (not yet agreed)

- One install serves one user or household.
- Existing banks are left alone for now.
- Email-alert specs and PDF specs share one account setup flow but are built and tested separately.
- Bank-name lookup comes after the sender-address flow.
- Local disk is the default storage.
- A held statement shows the difference and can be accepted anyway, since a bank's own totals can be off.
- Request only `gmail.readonly`. The token manager also asks for `gmail.modify`, and no write call was found.
- Each provider is tested against real statements from all six existing banks, because their standardizers expect exact column names.
- Two accounts that share a statement sender are told apart during onboarding.
- Setup says plainly that statements, and any LLM-parsed emails, are sent to the chosen provider.
- The release drops the maintainer's name from the `CURRENT_USER_NAMES` default and stops the production compose file requiring a GCS key.
- Parking unreadable alerts could ship early: today they are skipped while the last-processed time still moves forward.
