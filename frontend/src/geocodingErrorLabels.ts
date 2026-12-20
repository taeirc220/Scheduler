// Plain-Hebrew explanations for a top-level geocoding failure (SPEC §8): the provider itself
// couldn't be created, so nothing at all was checked -- distinct from one student's own
// flagged/failed result. An unknown code gets a generic message; the code itself is shown
// only in small print by the caller, not as the main message.
const LABELS: Record<string, string> = {
  NO_KEY: 'מפתח הגישה לשירות בדיקת הכתובות (Google) חסר בהגדרות השרת. יש להגדיר אותו ולהפעיל ' +
    'את השרת מחדש.',
  AUTH: 'Google חסם את מפתח המפות — בדוק חיוב/הרשאות ב-Google Cloud.',
  // Added 2026-12-20, instructor report: a 429/local-cap failure must not look like 34
  // individually broken addresses either -- same one-banner treatment as AUTH.
  RATE_LIMIT: 'יותר מדי פניות לשירות בדיקת הכתובות (Google) בזמן קצר. אפשר לנסות שוב בעוד כמה ' +
    'דקות.',
  QUOTA_LOCAL: 'הגעתם למכסה היומית של בדיקת הכתובות בשרת. אפשר לנסות שוב מחר, או לפנות למפתח/ת ' +
    'של המערכת.',
  UNKNOWN_PROVIDER: 'שירות בדיקת הכתובות אינו מוגדר כראוי בשרת. יש לפנות למפתח/ת של המערכת.',
}

export function geocodingErrorMessage(code: string): string {
  return LABELS[code] ??
    'לא ניתן לבדוק כתובות ובתי ספר כרגע. נסה להעלות את הקובץ מחדש בעוד מעט; אם זה חוזר, פנה ' +
    'למפתח/ת של המערכת.'
}
