# Choosing a model for statement extraction

Statements are read by LandingAI (the default) or by a language model from
OpenAI, Anthropic, Gemini or your own OpenAI-compatible endpoint.

Only LandingAI has been used on real statements so far. **OpenAI, Anthropic,
Gemini and own endpoints are untested against real providers.** Try one with the
[provider check](#try-a-provider-first) before you rely on it.

## Privacy

Your statements are sent to the provider you choose. A Gemini key without
billing lets Google use what is sent to improve its products, so turn billing on
before you add the key. Check the data terms of any other provider you use.

## Setup

Open **Settings → Models**. A key saved there is used instead of one in `.env`,
and is stored encrypted (see [the encryption key](gmail-setup.md#encryption-key)).

| Provider | Key from | `.env` variable |
|----------|----------|-----------------|
| LandingAI | your LandingAI account | `VISION_AGENT_API_KEY` |
| OpenAI | platform.openai.com | `OPENAI_API_KEY` |
| Anthropic | console.anthropic.com | `ANTHROPIC_API_KEY` |
| Gemini | aistudio.google.com, with billing on | `GEMINI_API_KEY` |

For OpenAI, Anthropic or Gemini:

1. Under **Connections**, press **Add key** (or **Replace key**) and save it.
2. Type a model to test (or pick a suggestion) and press **Test**. It makes a few
   small paid calls and shows whether the model answers, returns structured
   data, and reads PDFs and images. A model that reads neither can only take the
   text of a PDF, so it cannot read scanned statements.
3. Under **Models**, choose the provider and model as **Default model**, or for
   statements only under **Choose per task → Statement extraction**.

With nothing chosen, LandingAI is used if it has a key. It has no model to
choose and cannot be the default; to go back to it, pick it under
**Statement extraction**.

## Your own endpoint

Any server with an OpenAI-compatible API, hosted or on your own machine.

1. Under **Own endpoint**, press **Add endpoint**.
2. Enter the base URL (usually ending in `/v1`), the model name, and an API key
   if the server needs one.
3. Press **Test**, then choose it under **Models**.

The backend calls the URL, so it must be reachable from there: inside Docker,
`localhost` is the backend's own container, not your computer. The URL may not
contain a password or query string. Use HTTPS for anything that is not on your
own machine or network. No cost is reported for an own endpoint.

## Try a provider first

The check extracts the latest statement of each account with the provider you
name, compares the rows with the totals printed on the statement, and saves
nothing. It needs a connected provider and statements in
[storage](storage-setup.md), and **the calls are paid**.

```bash
# from backend/
poetry run python scripts/check_provider.py --provider PROVIDER --model MODEL --max-usd 2
```

With Docker (add `-f docker-compose.yml -f docker-compose.prod.yml` after
`docker compose` in production):

```bash
docker compose exec backend python scripts/check_provider.py --provider PROVIDER --model MODEL --max-usd 2
```

`PROVIDER` is `openai`, `anthropic`, `gemini`, `custom` or `landingai`. Leave
`--model` out for LandingAI. `--banks a,b` limits the accounts, and `--months`
sets how far back to look (6).

An account without a statement in those months is listed as not tested. Each other
line shows the account, statement date, result, rows, printed minus
extracted totals, cost and running total. `matched` is what you want.

The cap: a call is not started if the amount spent plus the largest cost seen so
far would pass `--max-usd`, so a call that costs more than any before it can
still pass it. If a call reports no cost (always so for LandingAI and own
endpoints), the check stops at `--max-calls` calls (6). Costs are estimates from
a bundled price list; your provider's bill is what counts.

## Held statements

After extraction, the rows are compared with the totals the bank printed on the
statement. If they do not add up, or the totals cannot be read, the statement is
**held**: its rows are not saved, and it appears under **Held statements** on the
**Review** page with both sets of totals and the extracted rows. It is not
extracted again by itself.

- **Extract again** sends it to a model once more, the same one or another. The
  provider charges for this. If the new rows add up, they are saved.
- **Accept anyway** saves the rows as they are. Rows missing a date, description
  or amount are not saved. It is not offered when no row can be used.

A reply that was paid for but holds no usable rows (cut off, or not a table) is
held too, so that it is not paid for again on every run. It can only be extracted
again. If the provider could not be reached or refused the request, nothing is
held and the next run tries again.

A statement that an older version extracted but had not saved yet is checked the
same way on the next run, without a new extraction. That needs its stored PDF. If
the PDF cannot be downloaded, the statement is not saved and the run says why.

## Rolling back to an older version

The older version cannot start against the upgraded database, so the database is
downgraded first, with the **new** version's code. Run everything from the
repository root. With the development setup, leave out
`-f docker-compose.yml -f docker-compose.prod.yml`.

The downgrade **deletes the model keys and endpoint saved in the app** (keys in
`.env` stay) **and every recorded check**: the totals compared, the provider,
model and cost, and which statements were held.

1. Resolve every held statement on the **Review** page. Older code does not know
   `held`: it would extract those statements again and save them without the check.
2. Back up the database, for example with `make backup` in production.
3. Stop the backend:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml stop backend
   ```

4. Still on the new version, downgrade the database. Do not check out or build the
   older one before this:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm backend alembic downgrade q2r3s4t5u6v7
   ```

5. Check out the older version, then build and start it:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
   ```

Do not start the new version's backend between steps 4 and 5: it upgrades the
database again when it starts.
