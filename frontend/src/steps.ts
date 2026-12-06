// The 8-step flow (visual design pass, 2026-11-13; "הודעות" added 2026-12-06), split out from
// StepIndicator.tsx so that file only exports the component (keeps Vite's fast-refresh happy).
export const STEP_NAMES = [
  'העלאה', 'בדיקה', 'בקשות', 'טסטים', 'שעות עבודה', 'שיבוץ', 'סקירה', 'הודעות',
] as const

export type StepIndex = 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7
