"""
tools/sheets_tool.py - read/append rows in a Google Sheet for Alpha.

Typical flow: "Alpha, read column A of my recruiters sheet and email all of them this message" -
the LLM calls read_sheet first, then feeds that list straight into send_bulk_emails.
"""
from __future__ import annotations

import logging

from core.registry import tool
from tools.google_client import GoogleAuthError, sheets_service

log = logging.getLogger("alpha.sheets")


def _on(svc) -> bool:
    return True  # self-contained: needs nothing from core.registry.Services


@tool("read_sheet", "Read a range of cells from a Google Sheet (e.g. a column of email addresses "
      "or names). Returns the rows as plain text.",
      params={"sheet_id": {"type": "string", "description": "The spreadsheet ID from its URL "
                           "(the long id between /d/ and /edit)"},
              "range": {"type": "string", "description": "A1 notation, e.g. 'Sheet1!A2:A81'"}},
      required=["sheet_id", "range"], agent="Spreadsheets", available=_on,
      title=lambda a: f"Reading {a.get('range', '')}")
def read_sheet(ctx, sheet_id: str, range: str) -> str:
    try:
        ctx.step("Reading the sheet")
        result = sheets_service().spreadsheets().values().get(spreadsheetId=sheet_id, range=range).execute()
        rows = result.get("values", [])
        if not rows:
            return "That range is empty."
        return "\n".join(", ".join(r) for r in rows)
    except GoogleAuthError as exc:
        return str(exc)
    except Exception as exc:
        log.exception("read_sheet failed")
        return f"That action failed: {exc}"


# FIX: "values" used to be a JSON array - the array schema broke Gemini's function-calling request
# for EVERY tool, not just this one (see gmail_tool.py's send_bulk_emails fix for the full story).
# Comma-separated string avoids the issue entirely.
@tool("append_sheet_row", "Add a new row to the end of a Google Sheet.",
      params={"sheet_id": {"type": "string"}, "sheet_name": {"type": "string", "description": "Tab name, e.g. 'Sheet1'"},
              "values": {"type": "string", "description": "Cell values for the new row, separated by commas"}},
      required=["sheet_id", "sheet_name", "values"], agent="Spreadsheets", available=_on,
      title=lambda a: "Adding a row to the sheet")
def append_sheet_row(ctx, sheet_id: str, sheet_name: str, values: str) -> str:
    row = [v.strip() for v in (values or "").split(",")]
    try:
        ctx.step("Appending the row")
        sheets_service().spreadsheets().values().append(
            spreadsheetId=sheet_id, range=f"{sheet_name}!A1", valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS", body={"values": [row]}).execute()
        return "Row added."
    except GoogleAuthError as exc:
        return str(exc)
    except Exception as exc:
        log.exception("append_sheet_row failed")
        return f"That action failed: {exc}"