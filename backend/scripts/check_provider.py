"""
Try a model provider on the latest statement of each account, within a spending cap.

The calls are paid. Each statement is extracted and checked against its printed
totals as the workflow does it, but nothing is saved: no database writes, no
uploads, and the temporary files are deleted. It prints amounts that differ,
never transaction descriptions or keys.

The provider must be connected under Settings -> Models (or by its key in .env).

Run from backend/ (in Docker: docker compose exec backend python ...):
    poetry run python scripts/check_provider.py --provider P [--model M]
        [--max-usd 2] [--max-calls 6] [--banks a,b] [--months 6]

A call is not started if the amount spent plus the largest cost seen so far
would pass --max-usd, so a call that costs more than any before it can still
pass the cap. Once a call reports no cost, it stops at --max-calls calls.

Accounts without a statement in those months are listed. Exit status is 0 only if
every statement found was tried and matched, and every account named with --banks
had one.
"""
import argparse
import asyncio
import math
import sys
import tempfile
from datetime import date
from pathlib import Path

# Run from backend/
sys.path.insert(0, str(Path(__file__).parent.parent))

# First: it sets the environment the src imports read.
from scripts.replay_reconciliation import (  # noqa: E402
    _STEM, _by_stem, _cloud_storage, _figures, _no_logging, month_folders,
)
from src.services.accounts.keys import PARSER_KEYS, parser_key_for_existing  # noqa: E402
from src.services.orchestrator.statement_extractor_helper import check_extraction  # noqa: E402
from src.services.orchestrator.transaction_standardizer import TransactionStandardizer  # noqa: E402
from src.services.statement_processor.empty_statement import is_empty_statement  # noqa: E402

TASK = "statement_extraction"


def _account_for(name: str, accounts: list[dict]) -> dict | None:
    """The account a statement's filename belongs to. Old names, such as "sbi", name a parser."""
    for account in accounts:
        if account["slug"] == name:
            return account
    parser_key = name if name in PARSER_KEYS else parser_key_for_existing(name)
    same = [a for a in accounts if a["parser_key"] == parser_key]
    return same[0] if parser_key and len(same) == 1 else None


def _latest_statements(storage, accounts: list[dict], months: int, today: date) -> dict[str, tuple]:
    """By account slug: the date, cloud path and account of its newest unlocked statement."""
    latest: dict[str, tuple] = {}
    for month in reversed(month_folders(months, today)):
        found: dict[str, tuple] = {}
        for stem, path in _by_stem(storage, f"{month}/unlocked_statements/", ".pdf").items():
            match = _STEM.fullmatch(stem)
            account = match and _account_for(match["slug"], accounts)
            if not account:
                continue
            slug, day = account["slug"], match["date"]
            if slug not in found or day > found[slug][0]:
                found[slug] = (day, path, account)
        for slug, statement in found.items():
            latest.setdefault(slug, statement)  # a newer month wins
    return dict(sorted(latest.items()))


async def _try_statement(storage, extractor, account: dict, cloud_path: str, workdir: Path):
    """
    Extract and check one statement. Returns (called, result, cost): whether the
    model was called, the text to print and the cost, None if not reported.
    """
    pdf = workdir / Path(cloud_path).name
    if not storage.download_file(cloud_path, pdf)["success"]:
        return False, "download failed", None
    if is_empty_statement(str(pdf), account["parser_key"]):
        return False, "no transactions, not sent", None

    extraction = extractor.extract_from_pdf(str(pdf), account["parser_key"], account["slug"])
    cost = extraction.get("cost_usd")
    if not extraction.get("success"):
        # Only an error with a kind is known to hold nothing from the statement.
        kind = extraction.get("error_kind")
        return True, f"failed ({kind})" if kind else "failed", cost
    check = await check_extraction(
        TransactionStandardizer(), extraction["saved_path"], str(pdf), account["slug"], account["parser_key"]
    )
    return True, f"{check.reason} rows={extraction['row_count']} {_figures(check)}", cost


async def run(
    storage, extractor, accounts: list[dict], *, max_usd: float, max_calls: int = 6,
    months: int = 6, banks: list[str] | None = None, today: date | None = None,
) -> int:
    accounts = [a for a in accounts if a.get("parser_key") in PARSER_KEYS]
    if banks:
        known = {a["slug"] for a in accounts} | {a["parser_key"] for a in accounts}
        if unknown := sorted(set(banks) - known):
            print(f"No account called {', '.join(unknown)}. Known: {', '.join(sorted(known))}")
            return 2

    try:
        statements = _latest_statements(storage, accounts, months, today or date.today())
    except Exception as e:  # an older statement must not be paid for in a newer one's place
        print(f"Could not list the statements ({type(e).__name__}: {e})")
        return 1
    if banks:
        accounts = [a for a in accounts if a["slug"] in banks or a["parser_key"] in banks]
    slugs = {a["slug"] for a in accounts}
    statements = {slug: found for slug, found in statements.items() if slug in slugs}
    missing = sorted(slugs - set(statements))
    for slug in missing:
        print(f"{slug} no statement in the last {months} month folders, not tested")
    if not statements:
        print(f"No statements found in the last {months} month folders.")
        return 1

    spent = largest = 0.0
    calls = tried = matched = 0
    unknown_cost = False
    previous_tempdir = tempfile.tempdir
    with tempfile.TemporaryDirectory(prefix="check-provider-") as workdir:
        tempfile.tempdir = workdir  # the extractor's own temporary files are deleted with it
        try:
            for slug, (day, cloud_path, account) in statements.items():
                if unknown_cost and calls >= max_calls:
                    print(f"Stopped after {calls} calls: not every cost is known.")
                    break
                if spent + largest > max_usd:
                    print(f"Stopped: another call could pass ${max_usd:.2f}.")
                    break
                try:
                    with _no_logging():  # the parsers log descriptions and amounts
                        called, result, cost = await _try_statement(
                            storage, extractor, account, cloud_path, Path(workdir)
                        )
                except Exception as e:  # its message could quote a row
                    called, result, cost = True, f"error:{type(e).__name__}", None
                tried += 1
                matched += result.startswith("matched ")
                if not called:
                    print(f"{slug} {day} {result}")
                    continue
                calls += 1
                if cost is None:
                    if not unknown_cost:
                        print(f"No cost was reported for a call, so at most {max_calls} calls are made.")
                    unknown_cost = True
                else:
                    spent += cost
                    largest = max(largest, cost)
                shown = "unknown" if cost is None else f"${cost:.4f}"
                total = f"${spent:.4f}" + (" plus unknown" if unknown_cost else "")
                print(f"{slug} {day} {result} cost={shown} total={total}")
        finally:
            tempfile.tempdir = previous_tempdir

    left = len(statements) - tried
    print(
        f"\n{matched}/{tried} matched"
        + (f", {left} not tried" if left else "")
        + (f", {len(missing)} without a statement" if missing else "")
    )
    return 0 if matched == len(statements) and not (banks and missing) else 1


async def _main(args: argparse.Namespace) -> int:
    from src.services.database_manager.connection import close_engine
    from src.services.database_manager.operations import AccountOperations
    from src.services.llm.settings_store import NoModelConfigured, resolve
    from src.services.statement_processor.document_extractor import get_document_extractor

    try:
        try:
            resolved = await resolve(TASK, provider=args.provider, model=args.model)
        except (NoModelConfigured, ValueError) as e:  # these repeat nothing the user typed
            print(e)
            return 2
        print(f"Using {resolved.provider}" + (f" {resolved.model}" if resolved.model else ""))
        return await run(
            _cloud_storage(), get_document_extractor(resolved), await AccountOperations.get_all_accounts(),
            max_usd=args.max_usd, max_calls=args.max_calls, months=args.months, banks=args.banks,
        )
    finally:
        await close_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", required=True, help="openai, anthropic, gemini, custom or landingai")
    parser.add_argument("--model", help="the model to try (default: the one chosen for the provider)")
    parser.add_argument("--max-usd", type=float, default=2.0, help="spending cap in US dollars (default 2)")
    parser.add_argument("--max-calls", type=int, default=6, help="calls made if a cost is not reported (default 6)")
    parser.add_argument("--banks", help="account names or parser keys, comma-separated (default: all)")
    parser.add_argument("--months", type=int, default=6, help="month folders searched (default 6)")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.max_usd) and args.max_usd > 0):
        parser.error("--max-usd must be more than 0")
    if args.max_calls < 1 or args.months < 1:
        parser.error("--max-calls and --months must be at least 1")
    args.banks = [name.strip() for name in args.banks.split(",") if name.strip()] if args.banks else None
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
