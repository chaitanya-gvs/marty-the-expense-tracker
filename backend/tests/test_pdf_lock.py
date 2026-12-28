"""
PyMuPDF is not thread-safe: one lock covers all use of it, but no network call.
Run from backend/ with: poetry run pytest tests/test_pdf_lock.py -v
"""
import threading
from concurrent.futures import ThreadPoolExecutor

import fitz
import pytest

from src.services.llm import gateway
from src.services.llm.gateway import Completion, Connection, LLMError
from src.services.statement_processor import model_extractor
from src.services.statement_processor.empty_statement import is_empty_statement
from src.services.statement_processor.model_extractor import ModelExtractor
from src.services.statement_processor.pdf_page_filter import PDFPageFilter
from src.services.statement_processor.pdf_unlocker import PDFUnlocker
from src.services.statement_processor.totals import read_totals
from src.utils.pdf_lock import PDF_LOCK

PARSER = "axis_bank_savings"


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "axis_20261214.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 50), "Date Transaction Details Chq No Withdrawal Deposits")
        page.insert_text((40, 70), "01/11/2026 UPI shop 100.00")
        document.save(path)
    return path


@pytest.mark.parametrize("use", [
    lambda pdf: is_empty_statement(pdf, PARSER),
    lambda pdf: read_totals(pdf, PARSER),
    lambda pdf: PDFPageFilter().analyze_pages(pdf, PARSER),
    lambda pdf: PDFPageFilter()._write_filtered_pdf(pdf, [0]),
    lambda pdf: PDFUnlocker()._unlock_pdf_with_password(pdf, ""),
    lambda pdf: gateway._probe_document(),
    lambda pdf: model_extractor._page_text(pdf),
    lambda pdf: model_extractor._page_images(pdf),
], ids=["empty", "totals", "analyze", "filter", "unlock", "probe", "text", "images"])
def test_every_use_waits_for_the_lock(pdf, use):
    with ThreadPoolExecutor() as pool:
        with PDF_LOCK:
            running = pool.submit(use, pdf)
            with pytest.raises(TimeoutError):
                running.result(timeout=0.2)
        running.result(timeout=10)


def _lock_is_free():
    taken = []

    def take():
        taken.append(PDF_LOCK.acquire(blocking=False))
        if taken[0]:
            PDF_LOCK.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return taken[0]


def test_lock_is_not_held_during_model_calls(pdf, monkeypatch):
    free = []

    def refuse(*_, **__):
        free.append(_lock_is_free())
        raise LLMError("unsupported", "no")

    monkeypatch.setattr(model_extractor, "complete_structured", refuse)
    ModelExtractor(Connection("openai", "k"), "m").extract_from_pdf(str(pdf), PARSER, "axis")
    assert free == [True] * 3

    def answer(connection, model, *, schema, **_):
        free.append(_lock_is_free())
        return Completion(schema(word="x"), None, model)

    monkeypatch.setattr(gateway, "complete_structured", answer)
    gateway.check_capabilities(Connection("openai", "k"), "m")
    assert free == [True] * 6
