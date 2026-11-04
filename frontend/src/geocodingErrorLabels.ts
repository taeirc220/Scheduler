// Plain-Hebrew explanations for a top-level geocoding failure (SPEC §8): the provider itself
// couldn't be created, so nothing at all was checked -- distinct from one student's own
// flagged/failed result. An unknown code gets a generic message; the code itself is shown
// only in small print by the caller, not as the main message.
const LABELS: Record<string, string> = {
  NO_KEY: 'מפתח הגישה לשירות בדיקת הכתובות (Google) חסר בהגדרות השרת. יש להגדיר אותו ולהפעיל ' +
    'את השרת מחדש.',
  AUTH: 'מפתח הגישה לשירות בדיקת הכתובות נדחה על ידי השירות. יש לבדוק את המפתח עם המפתח/ת של המערכת.',
  UNKNOWN_PROVIDER: 'שירות בדיקת הכתובות אינו מוגדר כראוי בשרת. יש לפנות למפתח/ת של המערכת.',
}

export function geocodingErrorMessage(code: string): string {
  return LABELS[code] ??
    'לא ניתן לבדוק כתובות ובתי ספר כרגע. נסה להעלות את הקובץ מחדש בעוד מעט; אם זה חוזר, פנה ' +
    'למפתח/ת של המערכת.'
}
