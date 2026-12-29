# Step 2: model providers and statement reconciliation

Status: approved 2026-12-28; totals reading changed during planning (see Reconciliation). Extends step 2 of
`2026-12-28-pluggable-extraction-and-onboarding-design.md`.

## Intent and why

Someone self-hosting Marty should be able to paste one API key, or point at their
own model server, and have statement extraction work. Later features (account
setup in step 4, a chat interface) use the same configuration. Because a model can
misread a table, every extraction is checked against what the statement says about
itself before any row is saved.

## Goals

- OpenAI, Anthropic, Gemini, or any OpenAI-compatible endpoint, set up in Settings.
- LandingAI stays available for statement extraction.
- **Simple setup:** one connection and one default model, used for everything.
- **Per-task setup:** any task can use a different connection and model.
- No rows from a statement that does not reconcile.
- The maintainer's install keeps working without any new configuration.

## Non-goals

- The chat interface, and account setup itself. Only the configuration they will use.
- Gmail app passwords (a separate step after this one).
- A local model we have tested. There is no GPU machine to test on.
- Automatic fallback from one provider to another.

## Anti-goals

- Silently saving rows that do not add up.
- Spending on a model without the user having chosen it.
- A key appearing in an API response, a log or an error message.
- Fixes needed in our code every time a provider releases a model.

## Constraints

- One backend worker; migrations run on startup.
- Secrets use the existing encrypted storage (`secret_box`).
- Extraction today is LandingAI only. `OPENAI_API_KEY` is defined but unused.
- All seven current accounts print totals that can be checked, and all seven
  statements have a text layer (checked on the latest statement of each).
- The server has no GPU and about 5 GB of free memory.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| Our own adapters on each official SDK | Fewest third parties, full control; we maintain every adapter and, for chat, streaming and tool calls | Not chosen |
| **LiteLLM** | One interface for all providers; a large dependency that handles every key, with a compromised release in March 2026 | **Chosen** |
| LangChain | Well known; more layers than needed | Not chosen |

### LiteLLM rules

- Pin `litellm==1.112.3` exactly (released 2026-12-07, no advisories in OSV on
  2026-12-28). File hashes stay in `poetry.lock`.
- Library only. No proxy server.
- Upgrade on purpose, never automatically: only to a release at least three weeks
  old with no open advisory, followed by a test run on real statements.
- Only one module imports it. The rest of the app uses our own interface.
- Keys are passed on each call, not exported to the environment. Telemetry and
  request logging are off.
- If it gets one provider wrong, that case may call the official SDK behind the
  same interface.

## Settings

```
Connections
  OpenAI     key ••••1234                    [Test] [Remove]
  Anthropic  [add key]
  Gemini     [add key]
  LandingAI  key from .env                   [Test]
  Own endpoint   URL, model name, optional key

Default model        [connection ▾] [model ▾ or type a name]

Choose per task
  Statement extraction   [Use default ▾]     (LandingAI is offered here)
```

- One connection per provider, and one own endpoint.
- Model names are chosen or typed by the user. None are fixed in code.
- A task appears only when its feature exists. Step 2 has one; account setup and
  chat add their rows later, with no change to how connections are stored.
- `.env` keys keep working. A key saved in the app wins.
- **Upgrade behaviour:** with a LandingAI key in `.env` and nothing chosen,
  extraction keeps using LandingAI.
- **Test** says whether the model answers, returns structured data, and reads PDFs
  or images. It costs a fraction of a cent and runs only when pressed.
- The screen states that statements are sent to the chosen provider, and that a
  Gemini key without billing lets Google use what is sent.

## Extraction

- The existing page filter runs first, unchanged.
- A model that reads PDFs gets the filtered PDF. Otherwise it gets the page text.
  A scanned statement with no text needs a model that reads images; if it cannot,
  the statement is held with that reason.
- The model returns the rows only, using the existing per-bank column layouts.
- Each extraction records the provider, model and, where known, the cost.

## Reconciliation

Applies to every extractor, LandingAI included.

| Statement | Check |
|---|---|
| Credit card | previous balance + debits − credits = total due |
| Savings | opening balance + deposits − withdrawals = closing balance |

- Debits and credits are the sums of the extracted rows.
- Tolerance is ₹1, since some card totals are rounded.
- **Printed totals are read from the PDF's text by code, never by a model**, so an
  invented total cannot make a bad extraction pass, the check costs nothing and it
  works the same for LandingAI. Changed while planning; it replaces totals
  returned by the model. New banks (step 4) will need their own answer.
- **Matches:** ingest as today.
- **Does not match, or totals cannot be read:** hold the statement. No rows are
  saved, and it is not extracted again unless the user asks.
- A held statement appears on the Review page with the printed totals, the
  extracted totals, the difference and the rows. Actions: **Accept anyway**, or
  **Extract again** (optionally with another model).
- A held month counts as unfinished for `last_statement_date`.

### Before it is switched on

Run the check over statements already processed, using their stored CSVs and PDFs.
This needs no model calls. Any bank whose correct statements fail (EMI lines, fees
left out of rows, rounding) is fixed before the check can hold anything.

- **Money out and money in are each checked, not only the net change.** Changed
  during the build: on some real statements the closing balance equals the
  opening one, so a net-only check passed with no rows at all. Where the statement
  prints totals (or, for SBI savings, where they can be summed from its own
  table), extracted debits and credits must each match within ₹1.

## Testing providers

- One provider at a time: Gemini, then OpenAI, then Anthropic.
- Each against the latest statement of all six banks, capped at $2 per provider.
- A provider with no key available ships labelled "untested".
- The own-endpoint path is tested by pointing it at a hosted OpenAI-compatible
  service.

## My calls (please check)

1. Totals that cannot be read hold the statement, instead of saving it unchecked.
2. The ₹1 tolerance.
3. Held statements live on the Review page.
4. No automatic fallback between providers.
5. One connection per provider and one own endpoint.
6. Providers without a key ship as "untested". The earlier design required all
   four to be tested.
7. Task rows appear only when their feature exists.

## Left to the builder

- Tables for connections, task assignments and held statements.
- The interface around LiteLLM, and how LandingAI sits behind it.
- How each bank's totals are located in the text.
- Where the reconciliation check sits in the workflow.
