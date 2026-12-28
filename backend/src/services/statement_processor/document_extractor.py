"""
LandingAI ADE Processor Service

This service integrates with LandingAI's ADE library to extract structured data
from PDF bank statements and save the results.
"""

import os
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional

import pandas as pd
from landingai_ade import LandingAIADE
from landingai_ade.lib import pydantic_to_json_schema
from dotenv import load_dotenv

# Add the backend directory to Python path
backend_path = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(backend_path))

from src.services.statement_processor.schemas import BANK_STATEMENT_MODELS
from src.services.cloud_storage.gcs_service import GoogleCloudStorageService
from src.services.statement_processor.pdf_page_filter import PDFPageFilter
from src.utils.logger import get_logger

logger = get_logger(__name__)
load_dotenv("configs/secrets/.env")


class DocumentExtractor:
    """Extract structured data from documents using AI-powered extraction models"""
    
    def __init__(self):
        self.api_key = os.getenv("VISION_AGENT_API_KEY")
        
        if not self.api_key:
            logger.warning("VISION_AGENT_API_KEY environment variable not set")
            logger.warning("LandingAI ADE functionality will not be available")
            self.available = False
            return

        # Initialize LandingAI ADE client
        self.client = LandingAIADE(apikey=self.api_key)

        # Initialize GCS service for CSV uploads
        self.cloud_storage = GoogleCloudStorageService()
        

    
    def _parse_table_to_dataframe(self, table_data: str) -> pd.DataFrame:
        """
        Parse a table returned by LandingAI extract() into a pandas DataFrame.

        LandingAI's extract model is non-deterministic about output format — it
        returns HTML (<table>…</table>) on some runs and markdown pipe tables on
        others.  This method detects which format was returned and delegates to
        the appropriate parser, falling back to the other if the first attempt
        produces an empty result.

        Args:
            table_data: Table string from LandingAI extraction (HTML or markdown)

        Returns:
            Pandas DataFrame with parsed transaction data, or empty DataFrame on failure
        """
        if not table_data:
            return pd.DataFrame()

        is_html = "<table" in table_data.lower()

        if is_html:
            logger.info("LandingAI returned HTML table — parsing with pd.read_html")
            df = self._parse_html_table(table_data)
            if df.empty:
                logger.warning("HTML parse produced empty DataFrame, retrying as markdown")
                df = self._parse_markdown_table(table_data)
        else:
            logger.info("LandingAI returned markdown table — parsing pipe-table format")
            df = self._parse_markdown_table(table_data)
            if df.empty:
                logger.warning("Markdown parse produced empty DataFrame, retrying as HTML")
                df = self._parse_html_table(table_data)

        return df

    def _parse_html_table(self, html: str) -> pd.DataFrame:
        """Parse an HTML <table> string into a DataFrame using lxml."""
        try:
            from io import StringIO
            tables = pd.read_html(StringIO(html), flavor="lxml")
            if not tables:
                return pd.DataFrame()
            df = pd.concat(tables, ignore_index=True) if len(tables) > 1 else tables[0]
            df = df.dropna(how="all")
            # Promote first row to header if pandas assigned numeric column names
            if len(df) > 0 and all(str(c).isdigit() for c in df.columns):
                df.columns = df.iloc[0]
                df = df.iloc[1:].reset_index(drop=True)
            logger.info(f"Parsed HTML table: {len(df)} rows, columns: {list(df.columns)}")
            return df
        except Exception:
            logger.warning("HTML table parse failed", exc_info=True)
            return pd.DataFrame()

    def _parse_markdown_table(self, markdown: str) -> pd.DataFrame:
        """Parse a markdown pipe-table string into a DataFrame."""
        import re
        try:
            lines = [l.strip() for l in markdown.strip().splitlines() if l.strip()]
            # Drop separator rows (|---|---|)
            data_lines = [l for l in lines if not re.match(r'^\|[\s|\-:]+\|$', l)]
            rows = []
            for line in data_lines:
                cells = [c.strip() for c in line.split('|')]
                cells = [c for c in cells if c != '']
                if cells:
                    rows.append(cells)
            if len(rows) < 2:
                logger.warning(f"Markdown table has fewer than 2 rows ({len(rows)} found)")
                return pd.DataFrame()
            headers = rows[0]
            data = rows[1:]
            data = [r[:len(headers)] + [''] * max(0, len(headers) - len(r)) for r in data]
            df = pd.DataFrame(data, columns=headers)
            df = df[~(df == '').all(axis=1)].reset_index(drop=True)
            logger.info(f"Parsed markdown table: {len(df)} rows, columns: {list(df.columns)}")
            return df
        except Exception:
            logger.warning("Markdown table parse failed", exc_info=True)
            return pd.DataFrame()
    
    def extract_from_pdf(self, pdf_path: str, parser_key: str, account_slug: str, save_results: bool = True, email_date: str = None) -> Dict[str, Any]:
        """
        Extract structured data from a PDF bank statement using agentic-doc
        
        Args:
            pdf_path: Path to the PDF file
            parser_key: Selects the extraction schema and page filter
            account_slug: Names the extracted CSV
            save_results: Whether to save results to file
            email_date: Email date for determining the correct month folder
        
        Returns:
            Dictionary containing extracted data and metadata
        """
        try:
            pdf_path = Path(pdf_path)
            if not pdf_path.exists():
                raise FileNotFoundError(f"PDF file not found: {pdf_path}")
            
            logger.info(f"Processing PDF with LandingAI ADE: {pdf_path.name}")

            # Extract data using LandingAI ADE
            logger.info("Starting extraction with LandingAI ADE...")
            extraction_result = self._extract_with_agentic_doc(pdf_path, parser_key)
            
            if not extraction_result.get("success"):
                return extraction_result
            
            # Save results if requested (only CSV in temp directory)
            if save_results:
                saved_path = self._save_extraction_csv_only(extraction_result, pdf_path, account_slug, email_date)
                extraction_result["saved_path"] = saved_path
            
            # Add metadata
            extraction_result["metadata"] = {
                "source_file": str(pdf_path),
                "extraction_method": "landingai-ade",
                "extracted_at": self._get_timestamp()
            }
            
            logger.info(f"Successfully extracted data from {pdf_path.name}")
            return extraction_result
            
        except Exception as e:
            logger.error(f"Error extracting data from PDF {pdf_path}", exc_info=True)
            return {
                "success": False,
                "error": str(e)
            }
    
    def _extract_with_agentic_doc(self, pdf_path: Path, parser_key: str) -> Dict[str, Any]:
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
            parse_response = self.client.parse(document=parse_path, model="dpt-2-latest")

            if not parse_response or not getattr(parse_response, 'markdown', None):
                raise Exception("LandingAI ADE parse returned no markdown content")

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
            extract_response = self.client.extract(
                schema=schema_json,
                markdown=extract_input,
                model="extract-latest",
            )

            if not extract_response or not getattr(extract_response, 'extraction', None):
                logger.warning("No extraction data found in LandingAI ADE result")
                return {
                    "success": False,
                    "error": "No extraction data found in LandingAI ADE result"
                }

            # .extraction is a dict in landingai-ade (not an attribute-access object)
            table_data = extract_response.extraction.get('table')
            if not table_data:
                logger.warning("No table field in LandingAI ADE extraction result")
                return {
                    "success": False,
                    "error": "No table field in LandingAI ADE extraction result"
                }

            logger.info(f"Successfully extracted transaction table with {len(table_data)} characters")

            return {
                "success": True,
                "table_data": table_data,
                "raw_result": extract_response,
                "extraction_schema": extraction_schema.__name__,
                "kept_pages": kept_pages,
                "page_filter_fallback": kept_pages == [],
            }

        except Exception as e:
            logger.error("Error in LandingAI ADE extraction", exc_info=True)
            raise
        finally:
            if filtered_path is not None and filtered_path.exists():
                filtered_path.unlink()
                logger.debug(f"Cleaned up filtered PDF: {filtered_path.name}")
    
    def _save_extraction_csv_only(self, extraction_result: Dict[str, Any], pdf_path: Path, account_slug: str, email_date: str = None) -> Optional[str]:
        """Save extraction results as CSV only in extracted_data directory and upload to GCS"""
        try:
            # Use a temp directory — CSV is transient staging before GCS upload
            output_dir = Path(tempfile.mkdtemp())
            
            # {account}_{date} convention, date taken from the PDF filename
            base_filename = f"{account_slug}_{self._extract_date_from_pdf_filename(pdf_path)}"
            
            # Parse HTML table and save as CSV only
            if extraction_result.get("table_data"):
                df = self._parse_table_to_dataframe(extraction_result["table_data"])
                if not df.empty:
                    # Save as CSV only
                    csv_filename = f"{base_filename}.csv"
                    csv_file = output_dir / csv_filename
                    df.to_csv(csv_file, index=False, encoding='utf-8')
                    logger.info(f"Saved CSV table to: {csv_file}")
                    
                    # Upload CSV to GCS bucket
                    csv_cloud_path = self._upload_csv_to_gcs(csv_file, account_slug, pdf_path, email_date)
                    if csv_cloud_path:
                        logger.info(f"☁️ Uploaded CSV to GCS: {csv_cloud_path}")
                        extraction_result["csv_cloud_path"] = csv_cloud_path
                    else:
                        logger.warning(f"Failed to upload CSV to GCS: {csv_filename}")
                    
                    # Add file path and row count to result
                    extraction_result["csv_file"] = str(csv_file)
                    extraction_result["row_count"] = len(df)
                    return str(csv_file)
            
            return None
            
        except Exception as e:
            logger.error("Error saving extraction CSV", exc_info=True)
            return None
    
    def _get_timestamp(self) -> str:
        """Get current timestamp as string"""
        return datetime.now().isoformat()
    
    def _extract_date_from_pdf_filename(self, pdf_path: Path) -> str:
        """Extract date from PDF filename or use current date as fallback"""
        try:
            filename = pdf_path.stem
            
            # Look for date pattern YYYYMMDD in filename
            import re
            date_match = re.search(r'(\d{8})', filename)
            if date_match:
                date_str = date_match.group(1)
                # Convert YYYYMMDD to YYYYMMDD format
                return date_str
            
            # Look for date pattern YYYY-MM-DD or YYYY_MM_DD
            date_match = re.search(r'(\d{4})[-_](\d{2})[-_](\d{2})', filename)
            if date_match:
                year, month, day = date_match.groups()
                return f"{year}{month}{day}"
            
            # Fallback to current date
            return datetime.now().strftime("%Y%m%d")
            
        except Exception as e:
            logger.error("Error extracting date from filename", exc_info=True)
            return datetime.now().strftime("%Y%m%d")
    
    def _upload_csv_to_gcs(self, csv_file: Path, account_slug: str = None, pdf_path: Path = None, email_date: str = None) -> Optional[str]:
        """Upload CSV file to GCS bucket with new directory structure"""
        try:
            if not csv_file.exists():
                logger.error(f"CSV file does not exist: {csv_file}", exc_info=True)
                return None
            
            # Generate cloud path for CSV file with new structure: previous_month/extracted_data/filename.csv
            csv_filename = csv_file.name
            month_folder = self._get_previous_month_folder(email_date)
            cloud_path = f"{month_folder}/extracted_data/{csv_filename}"
            
            # Upload CSV to GCS
            upload_result = self.cloud_storage.upload_file(
                local_file_path=str(csv_file),
                cloud_path=cloud_path,
                content_type="text/csv",
                metadata={
                    "account_slug": account_slug or "unknown",
                    "source_pdf": str(pdf_path) if pdf_path else "unknown",
                    "upload_timestamp": self._get_timestamp(),
                    "file_type": "extracted_csv"
                }
            )
            
            if upload_result.get("success"):
                logger.info(f"Successfully uploaded CSV to GCS: {cloud_path}")
                return cloud_path
            else:
                logger.error(f"Failed to upload CSV to GCS: {upload_result.get('error')}", exc_info=True)
                return None
                
        except Exception as e:
            logger.error("Error uploading CSV to GCS", exc_info=True)
            return None
    
    def _get_previous_month_folder(self, email_date: str = None) -> str:
        """Get the previous month folder name in YYYY-MM format"""
        try:
            from datetime import datetime, timedelta
            
            if email_date:
                # Parse email date (handle Gmail format)
                try:
                    # Try Gmail format first: "Wed, 03 Sep 2025 06:48:41 +0530"
                    email_datetime = datetime.strptime(email_date, "%a, %d %b %Y %H:%M:%S %z")
                except ValueError:
                    try:
                        # Try Gmail format without timezone: "Wed, 03 Sep 2025 11:47:18 GMT"
                        email_datetime = datetime.strptime(email_date, "%a, %d %b %Y %H:%M:%S %Z")
                    except ValueError:
                        try:
                            # Try ISO format: "2025-09-04T10:00:00Z"
                            email_datetime = datetime.strptime(email_date.split('T')[0], "%Y-%m-%d")
                        except ValueError:
                            # Fallback to current date
                            email_datetime = datetime.now()
                            logger.warning(f"Could not parse email date '{email_date}', using current date")
                
                # Get previous month from email date
                if email_datetime.month == 1:
                    previous_month = 12
                    previous_year = email_datetime.year - 1
                else:
                    previous_month = email_datetime.month - 1
                    previous_year = email_datetime.year
            else:
                # Get current date and subtract one month
                current_date = datetime.now()
                
                # Calculate previous month
                if current_date.month == 1:
                    previous_month = 12
                    previous_year = current_date.year - 1
                else:
                    previous_month = current_date.month - 1
                    previous_year = current_date.year
            
            return f"{previous_year}-{previous_month:02d}"
            
        except Exception as e:
            logger.error("Error calculating previous month folder", exc_info=True)
            # Fallback to current month if there's an error
            return datetime.now().strftime("%Y-%m")


# Global instance for easy access
document_extractor = DocumentExtractor()


def get_document_extractor() -> DocumentExtractor:
    """Get the global document extractor instance"""
    return document_extractor
