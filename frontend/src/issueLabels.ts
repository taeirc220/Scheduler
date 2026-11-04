// Plain-Hebrew labels for parser issue codes (SPEC §4/§8: never show a raw code alone when a
// clear explanation is possible). An unknown code falls back to showing the code itself.
const LABELS: Record<string, string> = {
  FILE_UNREADABLE: 'לא ניתן לקרוא את הקובץ',
  EMPTY_SHEET: 'הגיליון ריק',
  MISSING_COLUMN: 'עמודה חסרה בקובץ',
  DUPLICATE_COLUMN: 'עמודה כפולה בקובץ',
  MISSING_ID: 'מזהה תלמיד חסר בשורה הזו',
  DUPLICATE_ID: 'מזהה תלמיד מופיע יותר מפעם אחת',
  UNKNOWN_TAG: 'תגית מקום לא מוכרת',
  BAD_TIME: 'שעה לא תקינה',
  END_BEFORE_START: 'שעת סיום לפני שעת התחלה',
  EMPTY_TAG: 'לא צוין מקום איסוף בחלון הזמינות',
  UNPARSEABLE_TEXT: 'טקסט לא תקין בתא הזמינות',
  NO_AVAILABILITY: 'לא נמצאה זמינות לתלמיד הזה',
  MISSING_ADDRESS: 'כתובת בית חסרה (יש חלון עם תגית "בית")',
  MISSING_SCHOOL: 'שם בית ספר חסר (יש חלון עם תגית "בית הספר")',
}

export function issueLabel(code: string): string {
  return LABELS[code] ?? code
}
