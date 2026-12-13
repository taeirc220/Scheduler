// Plain-Hebrew labels for rules.validate() issue codes (SPEC §6.1/§8: never show a raw code
// alone when a clear explanation is possible). An unknown code falls back to the code itself.
const LABELS: Record<string, string> = {
  H1_UNKNOWN_STUDENT: 'השיעור משויך לתלמיד שלא קיים',
  H1_WINDOW: 'השיעור לא נכנס בתוך חלון זמינות של התלמיד',
  H1_GRID: 'שעת ההתחלה לא מתאימה לרשת הזמנים',
  H1_SHAPE_DURATION: 'אורך השיעור לא תואם את סוג השיעור',
  H1_SHAPE_PICKUP: 'מקום האיסוף לא מתאים לסוג השיעור',
  H1_SHAPE_DROP: 'מקום ההורדה לא מתאים לסוג השיעור ולמקום האיסוף',
  H2_OVERLAP: 'השיעור חופף לשיעור אחר באותו היום',
  H2_CHAIN_NOT_CONSECUTIVE: 'שיעור מחובר חייב להתחיל מיד בסיום הקודם',
  H2_TRAVEL_UNKNOWN: 'לא ידוע זמן נסיעה בין שני השיעורים',
  H2_GAP_TOO_SHORT: 'אין מספיק זמן נסיעה בין שני השיעורים',
  H2_CHAIN_LEG_TOO_LONG: 'זמן החיבור בין השיעורים חורג מהמקסימום המותר',
  H2_CHAIN_LEG_OVER_TARGET: 'זמן החיבור בין השיעורים חורג מהיעד (אך עדיין תקין)',
  H2_CHAIN_AT_SAME_PLACE: 'שיעור מחובר לא יכול להתחיל באותו מקום שבו הקודם הסתיים (זו החלפה, לא חיבור)',
  H3_DOUBLE_BOOKED: 'לתלמיד הזה יותר משיעור אחד באותו יום',
  H8_TOO_MANY_SESSIONS_FOR_STUDENT: 'יותר שיעורים השבוע ממקסימום המפגשים שהוגדר לתלמיד/ה',
  H7_TOO_MANY_SESSIONS: 'יותר מדי שיעורים/טסטים ביום הזה',
  H7_TOO_MANY_EXCEPTION_DAYS: 'יותר מיום אחד השבוע עם 8 שיעורים/טסטים',
  H9_TOO_MANY_CONSECUTIVE_WITHOUT_BREAK: 'שלושה שיעורים ברצף בלי הפסקה אמיתית',
  H11_LESSON_TYPE_STAGE: 'סוג השיעור לא תואם את השלב של התלמיד/ה',
  H4_LOCK_VIOLATED: 'שיעור נעול לא נשמר כפי שהיה',
  H5_UNVERIFIED: 'המקום בשיעור הזה לא אומת',
  H6_OUTSIDE_HOURS: 'השיעור יוצא משעות העבודה',
  TEST_OVERLAP: 'הטסט חופף לטסט אחר',
  TEST_OUTSIDE_WORKING_HOURS: 'הטסט יוצא משעות העבודה',
  TEST_OUTSIDE_STUDENT_WINDOW: 'הטסט יוצא מחלון הזמינות של התלמיד/ה',
}

export function ruleIssueLabel(code: string): string {
  return LABELS[code] ?? code
}
