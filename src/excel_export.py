from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

def _style_header(ws, row: int = 1) -> None:
    # Imported here so a missing openpyxl doesn't crash the whole CLI on
    # import; users who never export won't pay the cost either.
    from openpyxl.styles import Font, PatternFill, Alignment  # type: ignore

    fill = PatternFill("solid", fgColor="4472C4")
    font = Font(color="FFFFFF", bold=True)
    for cell in ws[row]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def write_alerts_workbook(
    export_dir: str,
    water_rows: List[Dict[str, Any]],
    gas_rows: List[Dict[str, Any]],
    prefix: str = "tms_alerts",
) -> Path:
    """Writes Water_Alerts and Gas_Alerts sheets (toilet_id, sensor_id, normal, alert)."""
    try:
        from openpyxl import Workbook  # type: ignore
        from openpyxl.styles import Font  # type: ignore
        from openpyxl.utils import get_column_letter  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Excel export requires the 'openpyxl' package. Install it with: pip install openpyxl"
        ) from exc

    root = Path(export_dir)
    root.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = root / f"{prefix}_{ts}.xlsx"

    wb = Workbook()
    ws_w = wb.active
    ws_w.title = "Water_Alerts"
    ws_g = wb.create_sheet("Gas_Alerts")

    headers = ["toilet_id", "sensor_id", "normal", "alert"]
    for ws, rows in ((ws_w, water_rows), (ws_g, gas_rows)):
        for col, h in enumerate(headers, start=1):
            ws.cell(row=1, column=col, value=h)
        _style_header(ws, 1)
        for r_i, row in enumerate(rows, start=2):
            ws.cell(row=r_i, column=1, value=row.get("toilet_id", ""))
            ws.cell(row=r_i, column=2, value=row.get("sensor_id", ""))
            ws.cell(row=r_i, column=3, value=row.get("normal", ""))
            c_alert = ws.cell(row=r_i, column=4, value=row.get("alert", ""))
            if str(row.get("alert", "")).upper() != "OK":
                c_alert.font = Font(color="C00000", bold=True)
        for col in range(1, 5):
            ws.column_dimensions[get_column_letter(col)].width = 28

    wb.save(path)
    return path.resolve()
