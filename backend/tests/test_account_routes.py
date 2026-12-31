"""The /api/accounts routes."""
import json
import logging
from datetime import date

import httpx
import pytest
from sqlalchemy import text

from main import app
from src.services.accounts.keys import ALERT_PARSER_KEYS, PARSER_KEYS
from src.services.database_manager.connection import get_session_factory
from src.utils import secret_box
from src.utils.auth_deps import get_current_user
from src.utils.settings import get_settings

PASSWORD = "hunter2-very-secret"


@pytest.fixture
def key_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MARTY_SECRET_KEY", raising=False)
    get_settings.cache_clear()


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(scratch_db, key_dir, monkeypatch):
    # setitem restores whatever override other test modules installed globally.
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: "tester")
    async with _client() as http:
        yield http


def _payload(nickname="Axis Atlas Credit Card", **fields):
    return {
        "nickname": nickname, "bank_name": "Axis", "account_type": "credit_card",
        "account_number": "1234", "statement_sender": f"{nickname.replace(' ', '').lower()}@bank.in",
        "statement_password": PASSWORD, **fields,
    }


async def _create(client, nickname="Axis Atlas Credit Card", **fields):
    response = await client.post("/api/accounts", json=_payload(nickname, **fields))
    assert response.status_code == 201, response.text
    return response.json()


async def _sql(statement, **params):
    async with get_session_factory()() as session:
        result = await session.execute(text(statement), params)
        rows = result.fetchall() if result.returns_rows else []
        await session.commit()
        return rows


async def _stored_password(account_id):
    rows = await _sql("SELECT statement_password FROM accounts WHERE id = :id", id=account_id)
    return rows[0][0]


async def test_routes_need_authentication(scratch_db, monkeypatch):
    # scratch_db: should auth ever regress, the POST must not reach a real database.
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    async with _client() as http:
        assert (await http.get("/api/accounts")).status_code == 401
        assert (await http.post("/api/accounts", json=_payload())).status_code == 401


async def test_create_returns_no_password(client):
    body = await _create(client, parser_key="axis_atlas", billing_cycle_start=5)

    assert "statement_password" not in body
    assert PASSWORD not in json.dumps(body)
    assert body["has_password"] is True
    assert body["slug"] == "axis_atlas"
    assert body["is_active"] is True
    assert body["last_statement_date"] is None
    assert (body["parser_key"], body["billing_cycle_start"]) == ("axis_atlas", 5)
    stored = await _stored_password(body["id"])
    assert stored.startswith("enc:v1:")
    assert secret_box.decrypt(stored) == PASSWORD
    listed = await client.get("/api/accounts")
    assert PASSWORD not in listed.text and "enc:v1:" not in listed.text


@pytest.mark.parametrize("change", [
    {"nickname": ""},                                     # another field is invalid
    {"billing_cycle_start": 40},
    {"nickname": None},
    {"account_type": "loan"},
    {"statement_password": [PASSWORD]},                   # the password itself is invalid
])
async def test_validation_errors_do_not_echo_the_password(client, caplog, change):
    caplog.set_level(logging.DEBUG)
    response = await client.post("/api/accounts", json={**_payload(), **change})

    assert response.status_code == 422
    assert PASSWORD not in response.text
    assert PASSWORD not in caplog.text


async def test_missing_field_and_non_object_body_do_not_echo_the_password(client):
    missing = {k: v for k, v in _payload().items() if k != "bank_name"}
    for response in (
        await client.post("/api/accounts", json=missing),
        await client.post("/api/accounts", json=[PASSWORD]),
    ):
        assert response.status_code == 422
        assert PASSWORD not in response.text


@pytest.mark.parametrize("field", [
    "nickname", "bank_name", "account_number", "statement_sender", "statement_password",
])
async def test_required_fields_cannot_be_empty(client, field):
    response = await client.post("/api/accounts", json=_payload(**{field: ""}) if field != "nickname" else _payload(""))
    assert response.status_code == 422


@pytest.mark.parametrize("day", [0, 32])
async def test_billing_cycle_start_is_a_day_of_the_month(client, day):
    response = await client.post("/api/accounts", json=_payload(billing_cycle_start=day))
    assert response.status_code == 422


async def test_blank_optional_fields_are_stored_as_null(client):
    body = await _create(client, alert_sender="", statement_match="  ", parser_key="")
    assert (body["alert_sender"], body["statement_match"], body["parser_key"]) == (None, None, None)


async def test_nickname_unique_case_insensitively(client):
    await _create(client, "Neo Card")
    response = await client.post("/api/accounts", json=_payload("  neo CARD ", statement_sender="o@bank.in"))
    assert response.status_code == 409
    assert isinstance(response.json()["detail"], str)

    other = await _create(client, "Other Card")
    renamed = await client.patch(f"/api/accounts/{other['id']}", json={"nickname": "NEO card"})
    assert renamed.status_code == 409


async def test_nickname_may_change_case_only(client):
    body = await _create(client, "Neo Card")
    response = await client.patch(f"/api/accounts/{body['id']}", json={"nickname": "NEO Card"})
    assert response.status_code == 200 and response.json()["nickname"] == "NEO Card"


async def test_nickname_splitwise_reserved(client):
    response = await client.post("/api/accounts", json=_payload("SplitWise"))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)

    body = await _create(client, "Neo Card")
    renamed = await client.patch(f"/api/accounts/{body['id']}", json={"nickname": "splitwise"})
    assert renamed.status_code == 422


async def test_slugs_are_unique_and_never_splitwise(client):
    first = await _create(client, "Neo Credit Card")
    second = await _create(client, "Neo Account")
    third = await _create(client, "Splitwise Account")
    assert (first["slug"], second["slug"], third["slug"]) == ("neo", "neo_2", "splitwise_2")


async def test_shared_sender_requires_distinct_statement_match(client):
    first = await _create(client, "Card A", statement_sender="old@bank.in, CC@bank.in")
    second = _payload("Card B", statement_sender="cc@BANK.in")

    async def post(**fields):
        return await client.post("/api/accounts", json={**second, **fields})

    async def patch_first(**fields):
        return await client.patch(f"/api/accounts/{first['id']}", json=fields)

    assert (await post()).status_code == 409
    assert (await post(statement_match="Neo")).status_code == 409  # first has none

    assert (await patch_first(statement_match="1234")).status_code == 200
    assert (await post()).status_code == 409
    assert (await post(statement_match="1234")).status_code == 409
    created = await post(statement_match="Neo")
    assert created.status_code == 201

    # An edit cannot undo what the two accounts rely on.
    assert (await patch_first(statement_match="neo")).status_code == 409
    assert (await patch_first(statement_match=None)).status_code == 409


async def test_shared_sender_rule_applies_when_the_sender_is_changed(client):
    await _create(client, "Card A", statement_sender="cc@bank.in")
    other = await _create(client, "Card B", statement_sender="other@bank.in")
    response = await client.patch(
        f"/api/accounts/{other['id']}", json={"statement_sender": "other@bank.in,cc@bank.in"},
    )
    assert response.status_code == 409


async def test_partial_address_is_not_a_shared_sender(client):
    await _create(client, "Card A", statement_sender="cc.statements@bank.in")
    await _create(client, "Card B", statement_sender="statements@bank.in")


async def test_inactive_account_does_not_block_its_sender(client):
    old = await _create(client, "Card A", statement_sender="cc@bank.in")
    await client.delete(f"/api/accounts/{old['id']}")
    await _create(client, "Card B", statement_sender="cc@bank.in")


async def test_accounts_already_sharing_a_sender_can_be_fixed_one_at_a_time(client):
    """Rows from before this rule must stay editable."""
    a = await _create(client, "Card A", statement_sender="a@bank.in")
    b = await _create(client, "Card B", statement_sender="b@bank.in")
    await _sql("UPDATE accounts SET statement_sender = 'cc@bank.in'")

    async def patch(account, **fields):
        return (await client.patch(f"/api/accounts/{account['id']}", json=fields)).status_code

    assert await patch(a, bank_name="Axis Bank", statement_sender="cc@bank.in") == 200
    assert await patch(a, statement_match="1234") == 200
    assert await patch(b, statement_match="1234") == 409
    assert await patch(b, statement_match="Neo") == 200


@pytest.mark.parametrize("first, second", [("neo", "Axis NEO"), ("Axis NEO", "neo")])
async def test_statement_match_cannot_contain_another(client, first, second):
    await _create(client, "Card A", statement_sender="cc@bank.in", statement_match=first)
    response = await client.post(
        "/api/accounts",
        json=_payload("Card B", statement_sender="cc@bank.in", statement_match=second),
    )
    assert response.status_code == 409


async def _set_active(client, account, **fields):
    return await client.patch(f"/api/accounts/{account['id']}", json={"is_active": True, **fields})


async def test_patch_reactivates_a_deactivated_account(client):
    body = await _create(client)
    await client.delete(f"/api/accounts/{body['id']}")

    response = await _set_active(client, body)

    assert response.status_code == 200 and response.json()["is_active"] is True
    assert [a["id"] for a in (await client.get("/api/accounts")).json()] == [body["id"]]


async def test_reactivation_refused_when_the_sender_has_been_taken(client):
    old = await _create(client, "Card A", statement_sender="cc@bank.in")
    await client.delete(f"/api/accounts/{old['id']}")
    new = await _create(client, "Card B", statement_sender="cc@bank.in")

    assert (await _set_active(client, old)).status_code == 409
    assert [a["id"] for a in (await client.get("/api/accounts")).json()] == [new["id"]]

    # A match on only one of them is not enough; a distinct one on each is.
    assert (await _set_active(client, old, statement_match="1234")).status_code == 409
    patched = await client.patch(f"/api/accounts/{new['id']}", json={"statement_match": "Neo"})
    assert patched.status_code == 200
    assert (await _set_active(client, old, statement_match="1234")).status_code == 200


async def test_reactivation_refused_when_the_nickname_is_taken(client):
    old = await _create(client, "Card A")
    other = await _create(client, "Card B")
    await client.delete(f"/api/accounts/{old['id']}")
    # The API never allows this; rows from before the rule can.
    await _sql("UPDATE accounts SET nickname = 'card a' WHERE id = :id", id=other["id"])

    assert (await _set_active(client, old)).status_code == 409


async def test_unknown_parser_key_rejected(client):
    response = await client.post("/api/accounts", json=_payload(parser_key="nope"))
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)

    body = await _create(client)
    patched = await client.patch(f"/api/accounts/{body['id']}", json={"parser_key": "nope"})
    assert patched.status_code == 422


async def test_parser_keys_list(client):
    response = await client.get("/api/accounts/parser-keys")
    assert response.status_code == 200
    assert response.json() == [
        {"key": key, "has_alert_parser": key in ALERT_PARSER_KEYS} for key in sorted(PARSER_KEYS)
    ]


async def _add_history(account_id, name):
    await _sql(
        """INSERT INTO transactions (transaction_date, description, amount, direction,
               transaction_type, account)
           VALUES (:day, 'Coffee', 10, 'debit', 'debit', :name)""",
        day=date(2026, 12, 1), name=name,
    )
    await _sql(
        """INSERT INTO review_queue (review_type, transaction_date, amount, description, account,
               direction, transaction_type, raw_data)
           VALUES ('ambiguous', :day, 10, 'Coffee', :name, 'debit', 'debit',
               jsonb_build_object('account', CAST(:name AS text), 'amount', 10))""",
        day=date(2026, 12, 1), name=name,
    )
    await _sql(
        """INSERT INTO statement_processing_log (normalized_filename, account_id, account_nickname)
           VALUES (:filename, :id, :name)""",
        filename=f"{name}_20261201.pdf", id=account_id, name=name,
    )
    # Log rows from before account_id was recorded.
    await _sql(
        "INSERT INTO statement_processing_log (normalized_filename, account_nickname) VALUES (:f, :name)",
        f=f"{name}_20261101.pdf", name=name,
    )


async def _history_names():
    return {
        "transactions": [r[0] for r in await _sql("SELECT account FROM transactions ORDER BY account")],
        "review_queue": [r[0] for r in await _sql("SELECT account FROM review_queue ORDER BY account")],
        "raw_data": [r[0] for r in await _sql("SELECT raw_data->>'account' FROM review_queue ORDER BY 1")],
        "log": [r[0] for r in await _sql(
            "SELECT account_nickname FROM statement_processing_log ORDER BY 1")],
    }


async def test_rename_keeps_history(client):
    body = await _create(client, "Old Card")
    other = await _create(client, "Other Card")
    await _add_history(body["id"], "Old Card")
    await _add_history(other["id"], "Other Card")

    response = await client.patch(f"/api/accounts/{body['id']}", json={"nickname": "New Card"})

    assert response.status_code == 200
    assert response.json()["nickname"] == "New Card"
    assert response.json()["slug"] == body["slug"] == "old_card"
    assert await _history_names() == {
        "transactions": ["New Card", "Other Card"],
        "review_queue": ["New Card", "Other Card"],
        "raw_data": ["New Card", "Other Card"],
        "log": ["New Card", "New Card", "Other Card", "Other Card"],
    }


async def test_failed_rename_changes_nothing(client):
    body = await _create(client, "Old Card")
    await _add_history(body["id"], "Old Card")
    # An unresolved review item already under the new name collides with the renamed one.
    await _sql(
        """INSERT INTO review_queue (review_type, transaction_date, amount, description, account,
               direction, transaction_type)
           VALUES ('ambiguous', :day, 10, 'Coffee', 'New Card', 'debit', 'debit')""",
        day=date(2026, 12, 1),
    )
    await _sql(
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_review_queue_unresolved_item ON review_queue (
               review_type, account, transaction_date, amount, direction,
               COALESCE(transaction_time, '00:00:00'::time),
               regexp_replace(description, '\\s+', '', 'g')) WHERE resolved_at IS NULL"""
    )

    response = await client.patch(f"/api/accounts/{body['id']}", json={"nickname": "New Card"})

    assert response.status_code == 409
    assert (await client.get("/api/accounts")).json()[0]["nickname"] == "Old Card"
    assert (await _history_names())["transactions"] == ["Old Card"]


async def test_patch_without_password_keeps_it(client):
    body = await _create(client)
    before = await _stored_password(body["id"])

    response = await client.patch(f"/api/accounts/{body['id']}", json={"bank_name": "Axis Bank"})

    assert response.status_code == 200 and response.json()["bank_name"] == "Axis Bank"
    assert await _stored_password(body["id"]) == before


async def test_patch_with_password_replaces_it_encrypted(client):
    body = await _create(client)
    response = await client.patch(f"/api/accounts/{body['id']}", json={"statement_password": " new pw "})
    assert response.status_code == 200 and "new pw" not in response.text
    stored = await _stored_password(body["id"])
    assert stored.startswith("enc:v1:") and secret_box.decrypt(stored) == " new pw "


@pytest.mark.parametrize("change", [
    {"statement_password": ""}, {"statement_password": None}, {"nickname": None}, {"is_active": None},
])
async def test_patch_cannot_clear_a_required_field(client, change):
    body = await _create(client)
    response = await client.patch(f"/api/accounts/{body['id']}", json={**change, "bank_name": "X"})
    assert response.status_code == 422


async def test_patch_clears_an_optional_field(client):
    body = await _create(client, alert_sender="alerts@bank.in", parser_key="axis_atlas")
    response = await client.patch(
        f"/api/accounts/{body['id']}", json={"alert_sender": "", "parser_key": None},
    )
    assert (response.json()["alert_sender"], response.json()["parser_key"]) == (None, None)


async def test_delete_deactivates(client):
    body = await _create(client)

    assert (await client.delete(f"/api/accounts/{body['id']}")).status_code == 204

    rows = await _sql("SELECT is_active FROM accounts WHERE id = :id", id=body["id"])
    assert rows == [(False,)]
    assert (await client.get("/api/accounts")).json() == []
    everything = (await client.get("/api/accounts?include_inactive=true")).json()
    assert [a["is_active"] for a in everything] == [False]


async def test_unknown_account_is_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert (await client.patch(f"/api/accounts/{missing}", json={"bank_name": "X"})).status_code == 404
    assert (await client.delete(f"/api/accounts/{missing}")).status_code == 404


# --- Cash accounts: no bank, no statements, no password ---------------------------------

async def test_cash_account_needs_only_a_nickname(client):
    response = await client.post(
        "/api/accounts", json={"nickname": "Cash", "account_type": "cash"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["nickname"], body["account_type"], body["slug"]) == ("Cash", "cash", "cash")
    assert body["has_password"] is False
    assert body["statement_sender"] == ""
    assert body["parser_key"] is None
    rows = await _sql(
        "SELECT statement_sender, statement_password, account_number FROM accounts WHERE id = :id",
        id=body["id"],
    )
    assert rows == [("", "", "cash")]


async def test_cash_account_keeps_bank_name_and_number_when_given(client):
    body = await _create(
        client, "Wallet", account_type="cash", bank_name="Wallet", account_number="w1",
        statement_sender="", statement_password="",
    )
    assert (body["bank_name"], body["account_number"], body["has_password"]) == ("Wallet", "w1", False)


@pytest.mark.parametrize("field", ["statement_sender", "statement_password"])
async def test_other_account_types_still_require_statement_details(client, field):
    payload = _payload("Savings One", account_type="savings")
    del payload[field]
    assert (await client.post("/api/accounts", json=payload)).status_code == 422


async def test_cash_account_is_never_picked_up_by_statement_processing(client):
    from src.services.database_manager.operations import AccountOperations

    await _create(client, "Axis Atlas Credit Card", parser_key="axis_atlas")
    created = await client.post("/api/accounts", json={"nickname": "Cash", "account_type": "cash"})
    assert created.status_code == 201, created.text

    assert await AccountOperations.get_all_statement_senders() == ["axisatlascreditcard@bank.in"]
    assert (await AccountOperations.get_statement_account_date_stats())["account_count"] == 1
    assert await AccountOperations.get_account_by_statement_sender("") is None
    assert [a["nickname"] for a in await AccountOperations.get_bank_accounts()] == []
    assert [a["nickname"] for a in await AccountOperations.get_credit_cards()] == ["Axis Atlas Credit Card"]


async def test_cash_nickname_is_unique_like_any_other(client):
    first = await client.post("/api/accounts", json={"nickname": "Cash", "account_type": "cash"})
    assert first.status_code == 201
    again = await client.post("/api/accounts", json={"nickname": "cash", "account_type": "cash"})
    assert again.status_code == 409


async def test_two_cash_accounts_do_not_clash_on_the_empty_sender(client):
    for name in ("Cash", "Wallet"):
        response = await client.post("/api/accounts", json={"nickname": name, "account_type": "cash"})
        assert response.status_code == 201, response.text
