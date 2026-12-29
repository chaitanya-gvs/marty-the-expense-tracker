"""
Both statement extractors: what is sent, what comes back, and that nothing is uploaded.
Run from backend/ with: poetry run pytest tests/test_model_extractor.py -v
No model is called: the gateway and the LandingAI client are fakes.
"""
import logging
import os
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import fitz
import httpx
import landingai_ade
import pandas as pd
import pytest

from src.services.llm.gateway import Completion, Connection, LLMError
from src.services.llm.settings_store import Resolved
from src.services.statement_processor import document_extractor, model_extractor
from src.services.statement_processor.document_extractor import DocumentExtractor, get_document_extractor
from src.services.statement_processor.model_extractor import ModelExtractor
from src.services.statement_processor.schemas import AxisBankSavingsAccount
from src.services.statement_processor.totals import Totals
from tests.test_empty_statement import _helper, _statement

KEY = "sk-very-private-1234"
PARSER = "axis_bank_savings"
HEADER = "| Date | Transaction Details | Chq No | Withdrawal | Deposits |"
RULE = "|---|---|---|---|---|"
TABLE = "\n".join([
    HEADER, RULE,
    "| 01/11/2026 | UPI shop |  | 100.00 |  |",
    r"| 02/11/2026 | Salary \| Nov |  |  | 900.00 |",
])


def _write_pdf(path, *, scanned=False):
    """A cover page and a page of transactions; ``scanned`` makes both pictures."""
    source = fitz.open()
    source.new_page().insert_text((40, 50), "Welcome to your bank")
    page = source.new_page()
    for y, row in (
        (50, ("Date", "Transaction Details", "Chq No", "Withdrawal", "Deposits")),
        (64, ("01/11/2026", "UPI shop", "", "100.00", "")),
        (78, ("02/11/2026", "Salary", "", "", "900.00")),
    ):
        for x, cell in zip((40, 120, 250, 330, 430), row):
            page.insert_text((x, y), cell)
    document = source
    if scanned:
        document = fitz.open()
        for original in source:
            copy = document.new_page()
            copy.insert_image(copy.rect, pixmap=original.get_pixmap(dpi=72))
            copy.insert_text((40, 800), "Page 1 of 2")
    document.save(str(path))
    return path


@pytest.fixture
def pdf(tmp_path):
    return _write_pdf(tmp_path / "axis_20261214.pdf")


@pytest.fixture
def scanned_pdf(tmp_path):
    return _write_pdf(tmp_path / "scan_20261214.pdf", scanned=True)


@pytest.fixture
def model(monkeypatch):
    """A model that accepts ``model.accepts`` and refuses other attachments."""
    fake = MagicMock(accepts={"pdf", "text", "images"}, error=None, table=TABLE, sent=[])

    def complete(connection, name, *, instructions, schema, **attachment):
        (kind, value), = attachment.items()
        fake.sent.append((kind, value))
        fake.connection, fake.name, fake.instructions = connection, name, instructions
        if fake.error:
            raise fake.error
        if kind not in fake.accepts:
            raise LLMError("unsupported", f"Model call failed: no {kind} (status 400)")
        return Completion(schema(table=fake.table), 0.01, name)

    monkeypatch.setattr(model_extractor, "complete_structured", complete)
    return fake


@pytest.fixture
def landingai(monkeypatch):
    client = MagicMock()
    client.parse.return_value = MagicMock(markdown="m", chunks=[])
    client.extract.return_value = MagicMock(extraction={"table": TABLE})
    client.build = MagicMock(return_value=client)
    monkeypatch.setattr(document_extractor, "LandingAIADE", client.build)
    return client


def _model_extractor():
    return get_document_extractor(Resolved("openai", "model-a", Connection("openai", KEY)))


def _landingai_extractor():
    return get_document_extractor(Resolved("landingai", None, Connection("landingai", KEY)))


def _kinds(model):
    return [kind for kind, _ in model.sent]


def test_pdf_model_gets_pdf(model, pdf):
    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert result["success"] and _kinds(model) == ["pdf"]
    with fitz.open(stream=model.sent[0][1]) as sent:
        assert len(sent) == 1 and "UPI shop" in sent[0].get_text()
    assert model.instructions == AxisBankSavingsAccount.model_fields["table"].description
    assert (model.connection.api_key, model.name) == (KEY, "model-a")
    assert (result["provider"], result["model"], result["cost_usd"]) == ("openai", "model-a", 0.01)
    assert result["kept_pages"] == [1]
    assert not pdf.with_name("axis_20261214_filtered.pdf").exists()


def test_text_only_model_gets_text(model, pdf):
    model.accepts = {"text"}

    assert _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")["success"]
    assert _kinds(model) == ["pdf", "text"]
    header, withdrawal, deposit = model.sent[1][1].strip().splitlines()
    # The columns stay apart, or a deposit would read as a withdrawal.
    assert withdrawal.index("100.00") < header.index("Deposits") - 5 < deposit.index("900.00")


def test_scanned_statement_goes_as_images_never_as_empty_text(model, scanned_pdf):
    model.accepts = {"images"}

    assert _model_extractor().extract_from_pdf(str(scanned_pdf), PARSER, "axis")["success"]
    assert _kinds(model) == ["pdf", "images"]
    images = model.sent[1][1]
    assert len(images) == 2 and all(i.startswith(b"\xff\xd8") for i in images)


def test_scanned_without_vision_fails_with_reason(model, scanned_pdf):
    model.accepts = {"text"}

    result = _model_extractor().extract_from_pdf(str(scanned_pdf), PARSER, "axis")

    assert result["success"] is False
    assert "cannot read scanned statements" in result["error"]
    assert _kinds(model) == ["pdf", "images"]


def test_every_input_refused_stops_after_three_and_reports_the_last(model, pdf):
    model.accepts = set()

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert _kinds(model) == ["pdf", "text", "images"]
    assert (result["success"], result["error_kind"]) == (False, "unsupported")
    assert "no images" in result["error"]
    assert not pdf.with_name("axis_20261214_filtered.pdf").exists()


def test_unusable_reply_keeps_its_cost(monkeypatch, pdf):
    error = LLMError("bad_response", "The model's reply was cut off", cost_usd=0.02)
    monkeypatch.setattr(model_extractor, "complete_structured", MagicMock(side_effect=error))
    assert _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")["cost_usd"] == 0.02


@pytest.mark.parametrize("kind", ["auth", "not_found", "rate_limit", "connection", "bad_response"])
def test_other_errors_do_not_try_another_input(model, pdf, kind):
    model.error = LLMError(kind, "Model call failed")

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert _kinds(model) == ["pdf"]
    assert (result["success"], result["error_kind"]) == (False, kind)


def test_locked_pdf_or_unknown_parser_is_never_sent(model, pdf, tmp_path):
    locked = tmp_path / "locked.pdf"
    with fitz.open(pdf) as document:
        document.save(str(locked), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="a", owner_pw="b")

    assert "locked" in _model_extractor().extract_from_pdf(str(locked), PARSER, "axis")["error"]
    assert _model_extractor().extract_from_pdf(str(pdf), "nope", "axis")["success"] is False
    assert model.sent == []


def test_table_becomes_csv(model, pdf):
    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis", email_date="2026-12-14")

    assert result["row_count"] == 2
    assert result["csv_intended_cloud_path"] == "2026-11/extracted_data/axis_20261214.csv"
    rows = pd.read_csv(result["saved_path"], dtype=str, keep_default_na=False).to_dict("records")
    # An empty cell keeps its place, so amounts stay under their own heading.
    assert rows == [
        {"Date": "01/11/2026", "Transaction Details": "UPI shop", "Chq No": "",
         "Withdrawal": "100.00", "Deposits": ""},
        {"Date": "02/11/2026", "Transaction Details": "Salary | Nov", "Chq No": "",
         "Withdrawal": "", "Deposits": "900.00"},
    ]


def test_header_repeated_for_each_page_is_not_a_row(model, pdf):
    model.table = f"{TABLE}\n\n{HEADER}\n{RULE}\n| 03/11/2026 | Rent |  | 5.00 |  |"

    assert _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")["row_count"] == 3


@pytest.mark.parametrize(
    "table",
    ["", "I could not find any transactions.", f"{HEADER}\n{RULE}", f"{TABLE}\n| 03/11/2026 | a | b | | 5.00 | |"],
    ids=["empty", "prose", "no-rows", "extra-cell"],
)
def test_bad_response_is_failure_not_empty(model, pdf, table):
    model.table = table

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert (result["success"], result["error_kind"]) == (False, "bad_response")
    assert result["error"] and "saved_path" not in result
    assert result["cost_usd"] == 0.01  # it was still paid for


def _html(*rows, attributes=""):
    cells = "".join(f"<tr>{''.join(f'<td{attributes}>{c}</td>' for c in row)}</tr>" for row in rows)
    header = "".join(f"<th>{h}</th>" for h in ("Date", "Transaction Details", "Chq No", "Withdrawal", "Deposits"))
    return f"<table><thead><tr>{header}</tr></thead><tbody>{cells}</tbody></table>"


def test_html_table_keeps_its_columns(model, pdf):
    model.table = _html(
        ("01/11/2026", "UPI<br>shop", "", "1,100.00", ""), ("02/11/2026", "Salary &amp; bonus", "", "", "900.00")
    )

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    rows = pd.read_csv(result["saved_path"], dtype=str, keep_default_na=False).values.tolist()
    assert rows == [["01/11/2026", "UPI shop", "", "1,100.00", ""], ["02/11/2026", "Salary & bonus", "", "", "900.00"]]


@pytest.mark.parametrize(
    "table",
    [
        _html(("01/11/2026", "UPI shop", "", "100.00", ""), ("02/11/2026", "Salary", "900.00")),
        _html(("01/11/2026", "UPI shop", "", "100.00", "", "5.00")),
        _html(("01/11/2026", "UPI shop", "", "100.00", ""), attributes=' colspan="2"'),
        _html(),
    ],
    ids=["missing-cells", "extra-cell", "merged-cells", "no-rows"],
)
def test_misshapen_html_table_is_a_bad_response(model, pdf, table):
    model.table = table

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert (result["success"], result["error_kind"]) == (False, "bad_response")
    assert "saved_path" not in result


@pytest.mark.parametrize("build", [_model_extractor, _landingai_extractor])
def test_extractor_does_not_upload(model, landingai, pdf, monkeypatch, build):
    from src.services.cloud_storage.gcs_service import GoogleCloudStorageService

    storage = MagicMock()
    monkeypatch.setattr(GoogleCloudStorageService, "__init__", storage)
    monkeypatch.setattr(GoogleCloudStorageService, "upload_file", storage)

    result = build().extract_from_pdf(str(pdf), PARSER, "axis", email_date="2026-12-14")

    storage.assert_not_called()
    assert result["success"] and "csv_cloud_path" not in result
    assert result["csv_intended_cloud_path"] == "2026-11/extracted_data/axis_20261214.csv"
    assert os.path.exists(result["saved_path"])


def test_landingai_uses_the_connection_key_only(landingai, pdf, monkeypatch):
    monkeypatch.setenv("VISION_AGENT_API_KEY", "sk-from-env")

    extractor = _landingai_extractor()
    result = extractor.extract_from_pdf(str(pdf), PARSER, "axis")

    assert isinstance(extractor, DocumentExtractor)
    landingai.build.assert_called_once_with(apikey=KEY, max_retries=0)
    assert os.environ["VISION_AGENT_API_KEY"] == "sk-from-env"
    assert (result["provider"], result["model"], result["cost_usd"]) == ("landingai", None, None)
    with pytest.raises(ValueError):  # the client would fall back to the environment
        DocumentExtractor(Connection("landingai", None))


def _set(landingai, *, markdown="m", extraction=None):
    landingai.parse.return_value = MagicMock(markdown=markdown, chunks=[])
    landingai.extract.return_value = MagicMock(extraction=extraction)


@pytest.mark.parametrize("reply", [
    {"markdown": ""}, {"extraction": None}, {"extraction": {"table": ""}}, {"extraction": {"table": "no table here"}},
], ids=["no-markdown", "no-extraction", "no-table", "unparseable"])
def test_unusable_landingai_reply_is_a_bad_response(landingai, pdf, reply):
    _set(landingai, **reply)

    result = _landingai_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert (result["success"], result["error_kind"], result["provider"]) == (False, "bad_response", "landingai")
    assert result["error"]


def test_landingai_that_cannot_be_reached_is_not_a_bad_response(landingai, pdf):
    landingai.extract.side_effect = landingai_ade.APIConnectionError(
        request=httpx.Request("POST", "https://landing.test")
    )

    result = _landingai_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert result["success"] is False and result.get("error_kind") != "bad_response"


def test_any_failure_to_read_a_paid_reply_is_a_bad_response(model, pdf, monkeypatch):
    monkeypatch.setattr(ModelExtractor, "_parse_table_to_dataframe", MagicMock(side_effect=TypeError("a private row")))

    result = _model_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert (result["error_kind"], result["cost_usd"]) == ("bad_response", 0.01)
    assert "private" not in result["error"]


def test_landingai_error_does_not_repeat_the_key(landingai, pdf, caplog):
    response = httpx.Response(401, request=httpx.Request("POST", "https://landing.test"))
    landingai.parse.side_effect = landingai_ade.AuthenticationError(
        f"Invalid key {KEY}", response=response, body=None
    )

    with caplog.at_level(logging.DEBUG):
        result = _landingai_extractor().extract_from_pdf(str(pdf), PARSER, "axis")

    assert result["success"] is False
    assert "AuthenticationError" in result["error"] and "401" in result["error"]
    assert KEY not in str(result) + caplog.text


def test_other_providers_get_the_model_extractor(landingai):
    assert isinstance(_model_extractor(), ModelExtractor)
    landingai.build.assert_not_called()


# --- The statement extractor helper uploads instead ---


async def _process(tmp_path, monkeypatch, pdf, upload_result):
    from src.services.orchestrator import statement_extractor_helper as module

    monkeypatch.setattr(module.pending_csv, "PENDING_DIR", tmp_path / "pending")
    log = MagicMock(
        get_log=AsyncMock(return_value={"status": "downloaded", "reconciliation": None}), record_check=AsyncMock(),
        check_already_extracted=AsyncMock(return_value=False), update_status=AsyncMock(), set_error=AsyncMock(),
    )
    totals = Totals("savings", Decimal("1000.00"), Decimal("900.00"), Decimal("100.00"), Decimal("0.00"))
    monkeypatch.setattr(module, "read_totals", lambda *_: totals)
    monkeypatch.setattr(module, "StatementLogOperations", log)
    unlocked = pdf.rename(tmp_path / "axis_bank_savings_20261114.pdf")
    helper = _helper(tmp_path, _model_extractor(), unlocked)
    helper.cloud_storage.upload_file.return_value = upload_result
    return await helper.process(_statement()), helper, log


async def test_helper_uploads_the_csv(model, pdf, tmp_path, monkeypatch):
    result, helper, log = await _process(tmp_path, monkeypatch, pdf, {"success": True})

    path = "2026-11/extracted_data/axis_bank_savings_20261114.csv"
    call, = helper.cloud_storage.upload_file.call_args_list
    assert call.kwargs["cloud_path"] == path and call.kwargs["local_file_path"] == result["saved_path"]
    assert call.kwargs["content_type"] == "text/csv"
    assert call.kwargs["metadata"]["account_slug"] == "axis_bank_savings"
    assert call.kwargs["metadata"]["file_type"] == "extracted_csv"
    assert result["csv_cloud_path"] == path
    assert log.update_status.call_args.args[1] == "csv_stored"
    assert not list((tmp_path / "pending").rglob("*.csv"))


@pytest.mark.parametrize("raises", [False, True])
async def test_helper_keeps_the_csv_when_the_upload_fails(model, pdf, tmp_path, monkeypatch, raises):
    outcome = MagicMock(get=MagicMock(side_effect=RuntimeError("down"))) if raises else {"success": False}
    result, _, log = await _process(tmp_path, monkeypatch, pdf, outcome)

    assert result["success"] and "csv_cloud_path" not in result
    assert log.update_status.call_args.args[1] == "csv_extracted"
    assert len(list((tmp_path / "pending").rglob("*.csv"))) == 1


# --- The workflow obtains its extractor from the saved settings ---


async def test_workflow_resolves_the_extractor_once(landingai, monkeypatch):
    from src.services.orchestrator import statement_workflow as module

    workflow = module.StatementWorkflow.__new__(module.StatementWorkflow)
    workflow.document_extractor = None
    resolved = Resolved("landingai", None, Connection("landingai", KEY))
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(module, "resolve", resolve)

    first = await workflow._get_document_extractor()

    assert isinstance(first, DocumentExtractor)
    assert await workflow._get_document_extractor() is first
    resolve.assert_awaited_once_with("statement_extraction")
