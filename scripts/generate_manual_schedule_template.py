"""Generates the fillable "manual schedule" Excel template (no real data) at
templates/manual_schedule_template.xlsx -- re-run this after changing the template's shape
instead of hand-editing the committed .xlsx.

The instructor fills one row per lesson he actually gave that week, by hand, from his own
paper/phone schedule -- this is a one-off comparison input, not an upload format the app parses
through its normal flow. scripts/compare_manual_schedule.py reads it.
"""

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "templates" / "manual_schedule_template.xlsx"

HEADER = ("תאריך", "שעת התחלה", "שעת סיום", "שם התלמיד", "סוג שיעור", "איסוף", "הורדה")

# Fake example rows only (CLAUDE.md: never commit real student data) -- illustrate the exact
# expected text for the lesson-type and place columns, which the comparison script matches
# literally. A header note explains them; the instructor deletes these two rows before filling
# in his own.
EXAMPLE_ROWS = (
    ("2026-11-01", "08:00", "09:00", "דוגמה ראשונה", "שיעור וחצי", "בית", "בית"),
    ("2026-11-01", "09:00", "10:20", "דוגמה שנייה", "שיעור כפול", "בית", "קניון איילון"),
)

NOTE = (
    "שורה אחת לכל שיעור. סוג שיעור: \"שיעור וחצי\" או \"שיעור כפול\" בלבד. "
    "איסוף/הורדה: \"בית\", \"קניון איילון\", או שם בית הספר כפי שהוא רשום ברשימת הזמינות. "
    "מחק את שתי שורות הדוגמה (3-4) לפני המילוי."
)


def _write_sheet(sheet: Worksheet) -> None:
    sheet.append(HEADER)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in EXAMPLE_ROWS:
        sheet.append(row)
    for cell in sheet[2]:
        cell.font = Font(italic=True, color="999999")
    for cell in sheet[3]:
        cell.font = Font(italic=True, color="999999")
    note_row = sheet.max_row + 2
    sheet.cell(row=note_row, column=1, value=NOTE).font = Font(italic=True, color="999999")
    widths = (12, 10, 10, 18, 12, 16, 16)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.sheet_view.rightToLeft = True


def main() -> None:
    workbook = Workbook()
    _write_sheet(workbook.active)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT)
    print(f"wrote {OUTPUT}")


if __name__ == "__main__":
    main()
