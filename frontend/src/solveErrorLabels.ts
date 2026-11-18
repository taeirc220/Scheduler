// Plain-Hebrew labels for a failed solve (SPEC §8/§12): the category is always a safe code --
// never the exception's own type name or message (CLAUDE.md). An unknown code gets a generic
// message, never shown as just the code to the instructor.
const LABELS: Record<string, string> = {
  NO_KEY: 'מפתח הגישה לשירות בדיקת הכתובות (Google) חסר בהגדרות השרת. יש להגדיר אותו ולהפעיל ' +
    'את השרת מחדש.',
  AUTH: 'מפתח הגישה לשירות בדיקת הכתובות נדחה על ידי השירות. יש לבדוק את המפתח עם המפתח/ת של המערכת.',
  UNKNOWN_PROVIDER: 'שירות בדיקת הכתובות אינו מוגדר כראוי בשרת. יש לפנות למפתח/ת של המערכת.',
  SOLVE_FAILED: 'השיבוץ נכשל מסיבה לא צפויה. אפשר לנסות שוב; אם זה חוזר על עצמו, פנה למפתח/ת ' +
    'של המערכת -- הפרטים הטכניים נשמרו ביומן השרת.',
  SCHEDULE_RULE_VIOLATION: 'השיבוץ שחושב הפר אחד מכללי השיבוץ (למשל שיעור נעול שאינו מתאים ' +
    'לשעות העבודה שהוגדרו) ולכן לא נשמר. בדוק שיעורים נעולים לעומת שעות העבודה הנוכחיות, ' +
    'ונסה לשבץ מחדש.',
}

export function solveErrorMessage(code: string): string {
  return LABELS[code] ??
    'השיבוץ נכשל מסיבה לא ידועה. אפשר לנסות שוב; אם זה חוזר על עצמו, פנה למפתח/ת של המערכת.'
}
