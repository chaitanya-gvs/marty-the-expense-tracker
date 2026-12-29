"""
What every statement extractor shares: parsing the extracted table and writing
it to a local CSV. Extractors never upload; the caller decides what happens to
the CSV.
"""

import tempfile
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional

import pandas as pd

from src.utils.logger import get_logger

logger = get_logger(__name__)


class StatementExtractor(ABC):
    """Extracts the transaction table of one bank statement PDF."""

    provider: str
    model: Optional[str] = None

    @abstractmethod
    def _extract(self, pdf_path: Path, parser_key: str) -> Dict[str, Any]:
        """
        Return ``success`` with ``table_data``, or a failure with ``error``.

        A failure whose reply was paid for but cannot be used has the
        ``error_kind`` "bad_response": the caller must not simply try again.
        """

    def extract_from_pdf(self, pdf_path: str, parser_key: str, account_slug: str, save_results: bool = True, email_date: str = None) -> Dict[str, Any]:
        """
        Extract the transactions of a PDF bank statement.

        Args:
            pdf_path: Path to the PDF file
            parser_key: Selects the extraction schema and page filter
            account_slug: Names the extracted CSV
            save_results: Whether to write the rows to a local CSV
            email_date: Email date for determining the correct month folder

        Returns:
            ``success``, ``provider``, ``model``, ``cost_usd`` and either
            ``error`` (and perhaps ``error_kind``, see ``_extract``), or ``table_data``, ``kept_pages`` and, for a written CSV,
            ``saved_path``, ``row_count`` and ``csv_intended_cloud_path``
        """
        origin = {"provider": self.provider, "model": self.model, "cost_usd": None}
        try:
            pdf_path = Path(pdf_path)
            if not pdf_path.exists():
                raise FileNotFoundError(f"PDF file not found: {pdf_path}")

            logger.info(f"Extracting {pdf_path.name} with {self.provider}")
            extraction_result = {**origin, **self._extract(pdf_path, parser_key)}
            if not extraction_result.get("success"):
                return extraction_result

            if save_results:
                extraction_result["saved_path"] = self._save_csv(
                    extraction_result, pdf_path, account_slug, email_date
                )
                if not extraction_result["saved_path"]:
                    del extraction_result["saved_path"]
                    return {
                        **extraction_result,
                        "success": False,
                        "error": "No rows could be read from the extracted table",
                        "error_kind": "bad_response",
                    }

            logger.info(f"Successfully extracted data from {pdf_path.name}")
            return extraction_result

        except Exception as e:
            logger.error(f"Error extracting data from PDF {pdf_path}", exc_info=True)
            return {**origin, "success": False, "error": str(e)}

    def _parse_table_to_dataframe(self, table_data: str) -> pd.DataFrame:
        """
        Parse an extracted table into a pandas DataFrame.

        Models are non-deterministic about output format — they
        return HTML (<table>…</table>) on some runs and markdown pipe tables on
        others.  This method detects which format was returned and delegates to
        the appropriate parser; unparseable HTML is retried as markdown.

        Args:
            table_data: Table string from the extraction (HTML or markdown)

        Returns:
            Pandas DataFrame with parsed transaction data, or empty DataFrame on failure
        """
        if not table_data:
            return pd.DataFrame()

        is_html = "<table" in table_data.lower()

        if is_html:
            logger.info("Extraction returned HTML table — parsing with pd.read_html")
            df = self._parse_html_table(table_data)
            if df.empty:
                logger.warning("HTML parse produced empty DataFrame, retrying as markdown")
                df = self._parse_markdown_table(table_data)
        else:
            logger.info("Extraction returned markdown table — parsing pipe-table format")
            df = self._parse_markdown_table(table_data)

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
            lines = [line.strip() for line in markdown.strip().splitlines() if line.strip()]
            # Drop separator rows (|---|---|)
            data_lines = [line for line in lines if not re.match(r'^\|[\s|\-:]+\|$', line)]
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

    def _save_csv(self, extraction_result: Dict[str, Any], pdf_path: Path, account_slug: str, email_date: str = None) -> Optional[str]:
        """Write the table to a local CSV and note where in cloud storage it belongs."""
        try:
            df = self._parse_table_to_dataframe(extraction_result["table_data"])
            if df.empty:
                return None

            # {account}_{date} convention, date taken from the PDF filename
            csv_filename = f"{account_slug}_{self._extract_date_from_pdf_filename(pdf_path)}.csv"
            csv_file = Path(tempfile.mkdtemp()) / csv_filename
            df.to_csv(csv_file, index=False, encoding='utf-8')
            logger.info(f"Saved CSV table to: {csv_file}")

            extraction_result["csv_intended_cloud_path"] = (
                f"{self._get_previous_month_folder(email_date)}/extracted_data/{csv_filename}"
            )
            extraction_result["row_count"] = len(df)
            return str(csv_file)

        except Exception:
            logger.error("Error saving extraction CSV", exc_info=True)
            return None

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

        except Exception:
            logger.error("Error extracting date from filename", exc_info=True)
            return datetime.now().strftime("%Y%m%d")

    def _get_previous_month_folder(self, email_date: str = None) -> str:
        """Get the previous month folder name in YYYY-MM format"""
        try:
            from datetime import datetime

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

        except Exception:
            logger.error("Error calculating previous month folder", exc_info=True)
            # Fallback to current month if there's an error
            return datetime.now().strftime("%Y-%m")
