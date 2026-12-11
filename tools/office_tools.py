"""
tools/office_tools.py - create real Word (.docx) and Excel (.xlsx) files with actual content,
save them in the requested folder, and open them in their application.

Before this file, open_app could only launch Word/Excel empty - there was no way to put your own
text or data into a new document. These tools generate the file directly (python-docx / openpyxl),
so no Word/Excel automation driver is needed, then hand it to the already-fixed open_app(name, path).

Needs: pip install python-docx openpyxl
"""
from __future__ import annotations

import logging

from core.registry import tool

log = logging.getLogger("alpha.office")


def _on(svc) -> bool:
    try:
        import docx  # noqa: F401
        import openpyxl  # noqa: F401
    except ImportError:
        return False
    return bool(getattr(svc, "pc", None))


@tool("create_word_document", "Create a new Microsoft Word (.docx) document containing the given text, "
      "save it in the given folder, and open it in Word. Use this whenever the user wants Word opened "
      "WITH content in it, not just opened empty.",
      params={"path": {"type": "string", "description": "Folder and filename, e.g. 'Desktop/MyProjects/report.docx' "
                       "(relative paths go on the Desktop)"},
              "content": {"type": "string", "description": "The body text. Use \\n for new paragraphs."},
              "title": {"type": "string", "description": "Optional heading shown at the top of the document"}},
      required=["path", "content"], agent="Office", available=_on,
      title=lambda a: f"Creating Word document: {a.get('path', '')}")
def create_word_document(ctx, path: str, content: str, title: str = "") -> str:
    import docx

    resolved = ctx.svc.pc.resolve_path(path)
    if resolved.suffix.lower() != ".docx":
        resolved = resolved.with_suffix(".docx")
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        ctx.step("Writing the document")
        doc = docx.Document()
        if title:
            doc.add_heading(title, level=1)
        for para in (content or "").split("\n"):
            doc.add_paragraph(para)
        doc.save(str(resolved))
    except Exception as exc:
        log.exception("create_word_document failed")
        return f"I couldn't create that document: {exc}"
    ctx.step("Opening it in Word")
    ctx.svc.pc.open_app("word", str(resolved))
    return f"Created {resolved.name} in {resolved.parent} and opened it in Word."


@tool("create_excel_sheet", "Create a new Microsoft Excel (.xlsx) spreadsheet with the given data, save it "
      "in the given folder, and open it in Excel. Use this whenever the user wants Excel opened WITH data "
      "in it, not just opened empty.",
      params={"path": {"type": "string", "description": "Folder and filename, e.g. 'Desktop/MyProjects/data.xlsx' "
                       "(relative paths go on the Desktop)"},
              "headers": {"type": "string", "description": "Column headers separated by commas, e.g. 'Name,Score'"},
              "rows": {"type": "string", "description": "Data rows; cells in a row separated by commas, rows "
                       "separated by semicolons, e.g. '1,Ali,90;2,Sara,85'"}},
      required=["path"], agent="Office", available=_on,
      title=lambda a: f"Creating Excel sheet: {a.get('path', '')}")
def create_excel_sheet(ctx, path: str, headers: str = "", rows: str = "") -> str:
    import openpyxl

    resolved = ctx.svc.pc.resolve_path(path)
    if resolved.suffix.lower() != ".xlsx":
        resolved = resolved.with_suffix(".xlsx")
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        ctx.step("Writing the spreadsheet")
        wb = openpyxl.Workbook()
        ws = wb.active
        if headers:
            ws.append([h.strip() for h in headers.split(",")])
        for row in (rows or "").split(";"):
            row = row.strip()
            if row:
                ws.append([c.strip() for c in row.split(",")])
        wb.save(str(resolved))
    except Exception as exc:
        log.exception("create_excel_sheet failed")
        return f"I couldn't create that spreadsheet: {exc}"
    ctx.step("Opening it in Excel")
    ctx.svc.pc.open_app("excel", str(resolved))
    return f"Created {resolved.name} in {resolved.parent} and opened it in Excel."