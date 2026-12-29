"""Extract statements with a language model, through the gateway."""

import re
from pathlib import Path
from typing import Any, Dict, Iterator, Type

import lxml.html
import pandas as pd
import pymupdf
from pydantic import BaseModel

from src.services.llm.gateway import Completion, Connection, LLMError, complete_structured
from src.services.statement_processor.base_extractor import StatementExtractor
from src.services.statement_processor.pdf_page_filter import PDFPageFilter
from src.services.statement_processor.schemas import BANK_STATEMENT_MODELS
from src.utils.logger import get_logger
from src.utils.pdf_lock import uses_pdf

logger = get_logger(__name__)

IMAGE_DPI = 150
# Page text without a single amount (none at all, or only a footer) is not a statement's text.
_AMOUNT = re.compile(r"\d\.\d{2}\b")


@uses_pdf
def _page_text(pdf_path: Path) -> str:
    with pymupdf.open(pdf_path) as document:
        if document.needs_pass:
            raise ValueError("The PDF is still locked with a password")
        return "\n\n".join(page.get_text(sort=True) for page in document)


@uses_pdf
def _page_images(pdf_path: Path) -> list[bytes]:
    with pymupdf.open(pdf_path) as document:
        return [page.get_pixmap(dpi=IMAGE_DPI).tobytes("jpeg") for page in document]


class ModelExtractor(StatementExtractor):
    """Extract statements with any model the gateway can call"""

    def __init__(self, connection: Connection, model: str):
        self.connection = connection
        self.provider = connection.provider
        self.model = model

    def _extract(self, pdf_path: Path, parser_key: str) -> Dict[str, Any]:
        schema = BANK_STATEMENT_MODELS.get(parser_key)
        if not schema:
            raise ValueError(f"No extraction schema for parser key: {parser_key}")

        filtered_path, kept_pages = PDFPageFilter().filter_transaction_pages(pdf_path, parser_key)
        result: Dict[str, Any] = {
            "success": False,
            "extraction_schema": schema.__name__,
            "kept_pages": kept_pages,
            "page_filter_fallback": kept_pages == [],
        }
        try:
            completion = self._complete(filtered_path, schema)
        except LLMError as error:
            logger.warning(f"{self.provider} could not extract {pdf_path.name}: {error}")
            return {**result, "error": str(error), "error_kind": error.kind, "cost_usd": error.cost_usd}
        finally:
            if filtered_path != pdf_path:
                filtered_path.unlink(missing_ok=True)

        result["cost_usd"] = completion.cost_usd
        table = completion.data.table
        try:
            row_count = len(self._parse_table_to_dataframe(table))
        except ValueError as error:
            return {**result, "error": str(error), "error_kind": "bad_response"}
        except Exception as error:  # paid for all the same; its message could quote a row
            message = f"The model's table could not be read ({type(error).__name__})"
            return {**result, "error": message, "error_kind": "bad_response"}
        if not row_count:
            return {**result, "error": "The model returned no transactions", "error_kind": "bad_response"}
        return {**result, "success": True, "table_data": table, "row_count": row_count}

    def _complete(self, pdf_path: Path, schema: Type[BaseModel]) -> Completion:
        """
        Send the statement, as another kind of input each time the model refuses one.

        "unsupported" is any request the provider rejected, so this is bounded
        by the kinds of input rather than by the reason.
        """
        text = _page_text(pdf_path)
        has_text = bool(_AMOUNT.search(text))

        def inputs() -> Iterator[Dict[str, Any]]:
            yield {"pdf": pdf_path.read_bytes()}
            if has_text:
                yield {"text": text}
            yield {"images": _page_images(pdf_path)}

        failure: LLMError | None = None
        for attachment in inputs():
            try:
                return complete_structured(
                    self.connection,
                    self.model,
                    instructions=schema.model_fields["table"].description,
                    schema=schema,
                    **attachment,
                )
            except LLMError as error:
                if error.kind != "unsupported":
                    raise
                logger.info(f"{self.provider} did not accept the statement as {next(iter(attachment))}")
                failure = error
        if not has_text:
            raise LLMError("unsupported", f"This model cannot read scanned statements. {failure}")
        raise failure

    def _parse_markdown_table(self, markdown: str) -> pd.DataFrame:
        """Keeps empty cells, which the shared parser drops: without them an amount
        moves to a neighbouring column."""
        rows: list[list[str]] = []
        for line in markdown.splitlines():
            line = line.strip()
            if "|" not in line:
                continue
            if line.startswith("|"):
                line = line[1:].removesuffix("|")
            rows.append([c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)])
        return self._to_dataframe(rows)

    def _parse_html_table(self, html: str) -> pd.DataFrame:
        """Reads the cells itself: pandas pads a short row, which hides a missing cell."""
        rows: list[list[str]] = []
        for row in lxml.html.fromstring(html).iter("tr"):
            cells = row.xpath("./td | ./th")
            if any(cell.get(span, "1") != "1" for cell in cells for span in ("colspan", "rowspan")):
                raise ValueError("The model returned a table with merged cells")
            rows.append([" ".join(" ".join(cell.xpath(".//text()")).split()) for cell in cells])
        return self._to_dataframe(rows)

    @staticmethod
    def _to_dataframe(lines: list[list[str]]) -> pd.DataFrame:
        """Raises ValueError on a misshapen row, since cutting it to size could lose its amount."""
        rows: list[list[str]] = []
        for cells in lines:
            if not any(cells) or all(re.fullmatch(r":?-+:?", c) for c in cells):
                continue
            if rows and cells == rows[0]:
                continue  # the header again, on a new page
            if rows and len(cells) != len(rows[0]):
                raise ValueError(
                    f"The model returned a row with {len(cells)} cells in a table of {len(rows[0])} columns"
                )
            rows.append(cells)
        return pd.DataFrame(rows[1:], columns=rows[0]) if len(rows) > 1 else pd.DataFrame()
