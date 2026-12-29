"""
LandingAI ADE Processor Service

This service integrates with LandingAI's ADE library to extract structured data
from PDF bank statements, and picks the extractor for a configured provider.
"""

import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from landingai_ade import APIError, LandingAIADE
from landingai_ade.lib import pydantic_to_json_schema
from dotenv import load_dotenv

# Add the backend directory to Python path
backend_path = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(backend_path))

from src.services.llm.gateway import Connection
from src.services.llm.settings_store import Resolved
from src.services.statement_processor.base_extractor import StatementExtractor
from src.services.statement_processor.model_extractor import ModelExtractor
from src.services.statement_processor.schemas import BANK_STATEMENT_MODELS
from src.services.statement_processor.pdf_page_filter import PDFPageFilter
from src.utils.logger import get_logger

logger = get_logger(__name__)
load_dotenv("configs/secrets/.env")


class DocumentExtractor(StatementExtractor):
    """Extract statements with LandingAI"""

    provider = "landingai"

    def __init__(self, connection: Connection):
        # Without a key the client would take one from the environment.
        if not connection.api_key:
            raise ValueError("No API key is set for LandingAI")
        self.client = LandingAIADE(apikey=connection.api_key, max_retries=0)  # a repeat can be charged

    @staticmethod
    def _call(method: Callable, **kwargs) -> Any:
        """Call LandingAI. Its error messages may echo the key, so only class and status are kept."""
        try:
            return method(**kwargs)
        except APIError as error:
            failure = f"{type(error).__name__} (status {getattr(error, 'status_code', None)})"
        # Raised outside the handler so the original error is not chained.
        raise RuntimeError(f"LandingAI call failed: {failure}")

    @staticmethod
    def _unusable(error: str) -> Dict[str, Any]:
        """The result for a call that LandingAI answered, and charged for, without a table."""
        logger.warning(error)
        return {"success": False, "error": error, "error_kind": "bad_response"}

    def _extract(self, pdf_path: Path, parser_key: str) -> Dict[str, Any]:
        """Extract data using the LandingAI ADE library"""
        filtered_path: Optional[Path] = None
        try:
            logger.info("Calling LandingAI ADE parse function...")

            extraction_schema = BANK_STATEMENT_MODELS.get(parser_key)
            if not extraction_schema:
                raise Exception(f"No extraction schema for parser key: {parser_key}")

            logger.info(f"Using extraction schema: {extraction_schema.__name__}")

            # Pre-filter pages to skip non-transaction pages (covers, ads, T&Cs)
            page_filter = PDFPageFilter()
            parse_path, kept_pages = page_filter.filter_transaction_pages(
                pdf_path, parser_key, ade_client=self.client
            )
            if parse_path != pdf_path:
                filtered_path = parse_path  # track so we can clean up after parse

            # Step 1: Parse PDF → markdown + typed chunks
            parse_response = self._call(self.client.parse, document=parse_path, model="dpt-2-latest")

            if not parse_response or not getattr(parse_response, 'markdown', None):
                return self._unusable("LandingAI ADE parse returned no markdown content")

            # Step 2: Narrow input to table chunks only so the extractor sees less noise.
            # LandingAI chunk types for tables: "chunkTable" and "table".
            TABLE_CHUNK_TYPES = {"chunkTable", "table"}
            chunks = getattr(parse_response, 'chunks', None) or []
            table_chunks = [c for c in chunks if getattr(c, 'type', '') in TABLE_CHUNK_TYPES]
            if table_chunks:
                extract_input = "\n\n".join(c.markdown for c in table_chunks)
                logger.info(
                    f"Filtered to {len(table_chunks)} table chunk(s) for extraction "
                    f"({len(extract_input)} chars, down from {len(parse_response.markdown)} chars)"
                )
            else:
                extract_input = parse_response.markdown
                logger.info(
                    f"No table chunks found in parse response — falling back to full markdown "
                    f"({len(extract_input)} chars)"
                )

            # Step 3: Extract structured data from table markdown using the schema
            schema_json = pydantic_to_json_schema(extraction_schema)
            extract_response = self._call(
                self.client.extract,
                schema=schema_json,
                markdown=extract_input,
                model="extract-latest",
            )

            if not extract_response or not getattr(extract_response, 'extraction', None):
                return self._unusable("No extraction data found in LandingAI ADE result")

            # .extraction is a dict in landingai-ade (not an attribute-access object)
            table_data = extract_response.extraction.get('table')
            if not table_data:
                return self._unusable("No table field in LandingAI ADE extraction result")

            logger.info(f"Successfully extracted transaction table with {len(table_data)} characters")

            return {
                "success": True,
                "table_data": table_data,
                "extraction_schema": extraction_schema.__name__,
                "kept_pages": kept_pages,
                "page_filter_fallback": kept_pages == [],
            }

        finally:
            if filtered_path is not None and filtered_path.exists():
                filtered_path.unlink()
                logger.debug(f"Cleaned up filtered PDF: {filtered_path.name}")


def get_document_extractor(resolved: Resolved) -> StatementExtractor:
    """The extractor for a provider, model and connection from the settings store."""
    if resolved.provider == "landingai":
        return DocumentExtractor(resolved.connection)
    return ModelExtractor(resolved.connection, resolved.model)
