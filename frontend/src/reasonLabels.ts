// Plain-Hebrew labels for SPEC §7's unscheduled-student reason codes. An unknown code falls
// back to the code itself.
const LABELS: Record<string, string> = {
  NO_AVAILABILITY: 'לא הציע זמינות כלל',
  WINDOW_TOO_SHORT: 'כל החלונות שהציע קצרים מכדי להכיל שיעור',
  ADDRESS_MISSING_OR_FAILED: 'כתובת הבית חסרה או לא אומתה',
  PLACE_UNRESOLVED: 'מקום (קניון או בית ספר) לא זוהה ברשימת המקומות',
  LOCATION_UNVERIFIED: 'מיקום לא אומת',
  OUTSIDE_WORKING_HOURS: 'כל האפשרויות יוצאות משעות העבודה',
  // SPEC §7 (added 2026-12-13, instructor report): OUTSIDE_WORKING_HOURS's own specialisation
  // for a student whose only offered day(s) have no usable hours at all this week (blocked or
  // simply not worked) -- never just a window narrower than the hours that are open.
  DAY_BLOCKED_OR_OFF: 'היום הפנוי היחיד חסום או אינו יום עבודה השבוע',
  // SPEC §7/§9 (added 2026-12-11, instructor report): looks identical to NO_FREE_SLOT to the
  // solver itself (a real candidate existed but didn't win) -- split out because the actual
  // cause here is a travel-time pair the matrix call never resolved, not real congestion.
  DRIVE_TIME_UNKNOWN: 'זמן נסיעה לא ידוע לאפשרות הפנויה -- לא בהכרח חוסר מקום אמיתי',
  NO_FREE_SLOT: 'לא נשאר מקום פנוי בשעות שהגיש/ה',
  // SPEC §6.2 (2026-11-16): the cost-aware objective's own version of NO_FREE_SLOT -- a legal
  // slot existed, but its driving/waiting/lateness cost outweighed the lesson's own value.
  NOT_WORTH_THE_COST: 'נמצאה אפשרות, אבל הנסיעה וההמתנה שהיא גוררת לא הצדיקו את השיעור הזה',
  // SPEC §6.x: not a scheduling failure -- the Review screen filters this out of the "no
  // lesson" list entirely rather than showing it here, but kept for any other caller.
  HAS_TEST: 'טסט השבוע',
  // SPEC §8 (added 2026-11-30): set only by accepting a long-break suggestion -- a manual
  // removal, never a solver decision.
  REMOVED_TO_COMPACT_DAY: 'הוסר כדי לקבץ את היום',
  // SPEC §7/§8 (added 2026-12-13, instructor report): every window the student submitted was
  // turned off by the instructor on the Requests screen -- an intentional exclusion, not a
  // scheduling failure. The Review screen filters this out of the main "no lesson" banner/list
  // the same way it already does for HAS_TEST, showing it in its own collapsed group instead.
  MANUALLY_REMOVED: 'הוצאו ידנית מהשיבוץ',
}

export function reasonLabel(code: string): string {
  return LABELS[code] ?? code
}

// Short group-header labels (SPEC §7/§8, added 2026-12-13) -- a few words, for the Review
// screen's grouped unscheduled table and the export's "לא שובצו" sheet (mirrored in
// backend/scheduler/export.py's own GROUP_LABELS, same duplication pattern as LABELS above).
const GROUP_LABELS: Record<string, string> = {
  NO_AVAILABILITY: 'לא הציעו זמינות כלל',
  WINDOW_TOO_SHORT: 'החלון קצר מדי',
  ADDRESS_MISSING_OR_FAILED: 'כתובת חסרה או לא אומתה',
  PLACE_UNRESOLVED: 'מקום לא זוהה',
  LOCATION_UNVERIFIED: 'מיקום לא אומת',
  DAY_BLOCKED_OR_OFF: 'היום הפנוי היחיד חסום או אינו יום עבודה',
  OUTSIDE_WORKING_HOURS: 'מחוץ לשעות העבודה',
  DRIVE_TIME_UNKNOWN: 'זמן נסיעה לא ידוע',
  NO_FREE_SLOT: 'החלון תפוס ע"י שיעורים אחרים',
  NOT_WORTH_THE_COST: 'הנסיעה לא הצדיקה את השיעור',
  REMOVED_TO_COMPACT_DAY: 'הוסר כדי לקבץ את היום',
  MANUALLY_REMOVED: 'הוצאו ידנית מהשיבוץ',
}

export function groupLabel(code: string): string {
  return GROUP_LABELS[code] ?? reasonLabel(code)
}
