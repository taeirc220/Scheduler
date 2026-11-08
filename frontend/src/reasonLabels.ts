// Plain-Hebrew labels for SPEC §7's unscheduled-student reason codes. An unknown code falls
// back to the code itself.
const LABELS: Record<string, string> = {
  NO_AVAILABILITY: 'לא הציע זמינות כלל',
  WINDOW_TOO_SHORT: 'כל החלונות שהציע קצרים מכדי להכיל שיעור',
  ADDRESS_MISSING_OR_FAILED: 'כתובת הבית חסרה או לא אומתה',
  PLACE_UNRESOLVED: 'מקום (קניון או בית ספר) לא זוהה ברשימת המקומות',
  LOCATION_UNVERIFIED: 'מיקום לא אומת',
  OUTSIDE_WORKING_HOURS: 'כל האפשרויות יוצאות משעות העבודה',
  NO_FREE_SLOT: 'לא נמצא מקום פנוי -- האפשרויות הפנויות הלכו לשיעורים בעלי ערך גבוה יותר',
}

export function reasonLabel(code: string): string {
  return LABELS[code] ?? code
}
