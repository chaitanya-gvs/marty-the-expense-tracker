"""
Read the same recent mail through the Gmail API and over IMAP, and report where
the two differ. Run it before relying on app passwords, against an account that
already uses Google sign-in.

    python scripts/compare_mail_readers.py --slot primary --days 60

It asks for the address and a temporary app password, saves neither, and writes
nothing to the database or the mailbox. It prints counts, message ids and field
names only, never mail.

It reads the database with plain SELECTs on columns that existed before app
passwords, so it works against a database that has not been upgraded.
"""
from __future__ import annotations

import argparse
import asyncio
import difflib
import getpass
import hashlib
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from src.services.database_manager.connection import close_engine, get_session_factory  # noqa: E402
from src.services.email_ingestion import credential_store as credentials  # noqa: E402
from src.services.email_ingestion.client import EmailClient  # noqa: E402
from src.services.email_ingestion.imap_client import ImapEmailClient  # noqa: E402
from src.services.email_ingestion.imap_session import ImapSession  # noqa: E402
from src.services.email_ingestion.parsers import parser_registry  # noqa: E402
from src.utils.secret_box import decrypt  # noqa: E402

FIELDS = ("subject", "sender", "date", "body", "uber_trip_info", "swiggy_order_info", "merchant_info")


def differing_fields(api: dict, imap: dict) -> list[str]:
    return sorted(key for key in api.keys() | imap.keys() if api.get(key) != imap.get(key))


def _masked(chunk: str) -> str:
    """What kind of characters these are, never which letters or digits."""
    shown = []
    for char in chunk[:12]:
        if char.isalpha():
            shown.append("a")
        elif char.isdigit():
            shown.append("9")
        elif char in "\r\n\t":
            shown.append(repr(char)[1:-1])
        elif char == " " or (char.isascii() and char.isprintable()):
            shown.append(char)
        else:
            shown.append(f"U+{ord(char):04X}")
    return "".join(shown) + ("..." if len(chunk) > 12 else "")


def describe_body(api: str, imap: str) -> str:
    sizes = f"({len(api)} by API, {len(imap)} by IMAP)"
    if "".join(api.split()) == "".join(imap.split()):
        return f"only spacing or line breaks {sizes}"
    changes = [
        f"[{_masked(api[a1:a2])}] -> [{_masked(imap[b1:b2])}]"
        for tag, a1, a2, b1, b2 in difflib.SequenceMatcher(None, api, imap, autojunk=False).get_opcodes()
        if tag != "equal"
    ]
    return f"{len(changes)} change(s) {sizes}: {'; '.join(changes[:4])}"


def describe_attachments(api: list, imap: list) -> str:
    """Attachments are (file name, type, size, digest); names are masked."""
    report = [f"{len(api)} by API, {len(imap)} by IMAP"]
    for number, (a, b) in enumerate(zip(api, imap), 1):
        changes = []
        if a[0] != b[0]:
            changes.append(f"name: {describe_body(a[0], b[0])}")
        if a[1] != b[1]:
            changes.append(f"{a[1]} -> {b[1]}")
        if a[2] != b[2]:
            changes.append(f"size {a[2]} -> {b[2]}")
        if a[3] != b[3]:
            changes.append("content differs")
        if changes:
            report.append(f"#{number} {', '.join(changes)}")
    for label, extra in (("API", api[len(imap):]), ("IMAP", imap[len(api):])):
        report += [f"only by {label}: {kind}, {size} bytes" for _, kind, size, _ in extra]
    return "; ".join(report)


def comparable(client, message_id: str, parser) -> dict[str, Any]:
    content = client.get_email_content(message_id)
    result = {key: content.get(key) for key in FIELDS}
    result["attachments"] = [
        (
            a["filename"], a["mime_type"], a["size"],
            hashlib.sha256(client.download_attachment(message_id, a["attachment_id"])).hexdigest(),
        )
        for a in content["attachments"]
    ]
    if parser is not None:
        parsed = parser.parse(content)
        result["parsed"] = parsed and {k: v for k, v in parsed.items() if k != "raw_data"}
    return result


async def _load(slot: str) -> tuple[Optional[tuple[str, str]], Optional[str], list]:
    """(saved OAuth client, saved refresh token, accounts), read only."""
    try:
        async with get_session_factory()() as session:
            saved = dict((await session.execute(text("SELECT key, value FROM app_settings"))).all())
            token = await session.scalar(
                text("SELECT refresh_token FROM gmail_connections WHERE slot = :slot"), {"slot": slot}
            )
            accounts = (await session.execute(text(
                "SELECT statement_sender, alert_sender, parser_key FROM accounts WHERE is_active"
            ))).all()
    finally:
        await close_engine()
    client = None
    if saved.get(credentials.CLIENT_ID_KEY) and saved.get(credentials.CLIENT_SECRET_KEY):
        client = (saved[credentials.CLIENT_ID_KEY], decrypt(saved[credentials.CLIENT_SECRET_KEY]))
    return client, token and decrypt(token), accounts


def _google_client(slot: str) -> EmailClient:
    """The Gmail API reader, on whatever the running app uses for this slot."""
    client, token, accounts = asyncio.run(_load(slot))
    store = credentials.credential_store
    # Put in place by hand: load() reads columns an older database does not have.
    store._client = client
    if token:
        store._connections[slot] = credentials._AppConnection(
            email=None, method=credentials.OAUTH, secret=token, stored_secret="",
            status=credentials.CONNECTED, last_error=None,
        )
    reader = EmailClient(account_id=slot)
    reader.accounts = accounts
    return reader


def _searches(accounts) -> list[tuple[str, str, Any]]:
    """(kind, sender, parser) for every sender the app reads."""
    found = {}
    for statement_sender, alert_sender, parser_key in accounts:
        for sender in filter(None, map(str.strip, (alert_sender or "").split(","))):
            found[("alert", sender)] = parser_registry.get_parser(parser_key)
        for sender in filter(None, map(str.strip, (statement_sender or "").split(","))):
            found.setdefault(("statement", sender), None)
    return [(kind, sender, parser) for (kind, sender), parser in sorted(found.items())]


def _ids(client, kind: str, sender: str, since: datetime) -> set[str]:
    if kind == "alert":
        found = client.list_recent_alert_emails(max_results=500, alert_senders=[sender], since=since)
    else:
        found = client.search_emails_by_date_range(
            since.strftime("%Y/%m/%d"), datetime.now().strftime("%Y/%m/%d"), f"from:{sender}"
        )
    return {message["id"] for message in found}


def main() -> int:
    arguments = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    arguments.add_argument("--slot", choices=("primary", "secondary"), default="primary")
    arguments.add_argument("--days", type=int, default=60)
    arguments.add_argument("--limit", type=int, help="compare only this many messages per sender")
    options = arguments.parse_args()
    logging.disable(logging.CRITICAL)  # the readers log queries; keep the report clean

    google = _google_client(options.slot)
    email = input(f"Gmail address of the {options.slot} account: ").strip()
    password = "".join(getpass.getpass("Temporary app password (hidden): ").split())
    imap = ImapEmailClient(options.slot, ImapSession(email, password))
    if not imap.ensure_ready():
        print("IMAP sign-in failed. Check the address and the app password.")
        return 2

    since = datetime.now() - timedelta(days=options.days)
    compared, problems = 0, 0
    for kind, sender, parser in _searches(google.accounts):
        api_ids, imap_ids = _ids(google, kind, sender, since), _ids(imap, kind, sender, since)
        print(f"{kind} mail from {sender}: {len(api_ids)} by API, {len(imap_ids)} by IMAP")
        for label, missing in (("IMAP", api_ids - imap_ids), ("the API", imap_ids - api_ids)):
            if missing:
                problems += len(missing)
                print(f"  not found by {label}: {', '.join(sorted(missing))}")
        described = 0
        for message_id in sorted(api_ids & imap_ids)[: options.limit]:
            compared += 1
            try:
                api, other = comparable(google, message_id, parser), comparable(imap, message_id, parser)
                differences = differing_fields(api, other)
            except Exception as error:  # the type only: a message could quote mail
                differences = [f"could not compare ({type(error).__name__})"]
            if differences:
                problems += 1
                print(f"  {message_id} differs: {', '.join(differences)}")
                shown = [name for name in ("subject", "sender", "body", "attachments") if name in differences]
                if shown and described < 3:
                    described += 1
                    for name in shown:
                        describe = describe_attachments if name == "attachments" else describe_body
                        empty = [] if name == "attachments" else ""
                        print(f"    {name}: {describe(api[name] or empty, other[name] or empty)}")
    imap.session.close()
    print(f"{compared} messages compared, {problems} problem(s).")
    return 1 if problems or not compared else 0


if __name__ == "__main__":
    sys.exit(main())
