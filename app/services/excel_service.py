"""
app/services/excel_service.py
Dedicated Excel (.xlsx) and CSV export service for Agent 1.
Operates completely independently of PostgreSQL availability.
Generates genuine Microsoft Excel OpenXML spreadsheets containing all 18 standard exhibitor fields.
"""

import io
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from app.models.exhibitor import ExhibitorRecord
from app.ui.excel_exporter import EXCEL_COLUMNS, records_to_csv, records_to_xlsx


class ExcelExportService:
    """
    Decoupled service for generating genuine, styled Excel spreadsheets (.xlsx)
    and CSV exports from final processed exhibitor records.
    """

    @staticmethod
    def generate_excel_bytes(
        records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
        job_id: Optional[str] = None,
    ) -> bytes:
        """
        Generates a styled Microsoft Excel OpenXML (.xlsx) binary.
        Works in-memory without disk I/O and without external spreadsheet dependencies.
        """
        prepared_records = []
        for r in records:
            if isinstance(r, dict):
                prepared_records.append(r)
            elif hasattr(r, "model_dump"):
                prepared_records.append(r.model_dump())
            else:
                prepared_records.append(dict(r))

        return records_to_xlsx(prepared_records)

    @staticmethod
    def generate_csv_string(
        records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
    ) -> str:
        """
        Generates a UTF-8 RFC 4180 compliant CSV string containing all 18 fields.
        """
        prepared_records = []
        for r in records:
            if isinstance(r, dict):
                prepared_records.append(r)
            elif hasattr(r, "model_dump"):
                prepared_records.append(r.model_dump())
            else:
                prepared_records.append(dict(r))

        return records_to_csv(prepared_records)

    @classmethod
    def save_excel_file(
        cls,
        records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
        destination_path: Union[str, Path],
        job_id: Optional[str] = None,
    ) -> Path:
        """
        Exports the records directly to an Excel file on disk.
        """
        dest = Path(destination_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        xlsx_bytes = cls.generate_excel_bytes(records, job_id=job_id)
        dest.write_bytes(xlsx_bytes)
        return dest

