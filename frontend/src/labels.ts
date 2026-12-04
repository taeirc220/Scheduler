// Shared Hebrew display labels (SPEC §3, §4, §5.1) -- display only, never used as keys.

export const DAY_LABELS = ['ראשון', 'שני', 'שלישי', 'רביעי', 'חמישי', 'שישי']

export const PLACE_LABELS: Record<string, string> = {
  HOME: 'בית',
  MALL: 'קניון איילון',
  SCHOOL: 'בית הספר',
}

export const LESSON_TYPE_LABELS: Record<string, string> = {
  STANDARD: 'שיעור וחצי',
  DOUBLE: 'שיעור כפול',
  INTERNAL_TEST: 'שיעור כפול + טסט פנימי',
}

// A driving-test block's own label (SPEC §6.5, added 2026-12-04, instructor report) -- names
// the 1-2 real pre-test lessons riding along with the test, distinct from
// LESSON_TYPE_LABELS.INTERNAL_TEST, an unrelated feature.
export function drivingTestLabel(studentCount: number): string {
  return studentCount === 1 ? 'טסט + שיעור בודד' : 'טסט + 2 שיעורים בודדים'
}

export function formatTime(minutes: number): string {
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

// <input type="time"> only accepts/returns "HH:MM" up to 23:59 -- 24:00 (a valid end time, SPEC
// §4) is clamped to 23:59 for display and expanded back to 24:00 on the rare case it's unchanged.
export function minutesToTimeInput(minutes: number): string {
  return formatTime(Math.min(minutes, 23 * 60 + 59))
}

export function timeInputToMinutes(value: string): number {
  const [h, m] = value.split(':').map(Number)
  return h * 60 + m
}

// A student's display name, with their stable ID kept available for disambiguation (two
// students sharing a name) -- never used in logs or saved files, those stay ID-only.
export function studentLabel(id: string, name: string | undefined): string {
  return name ?? id
}
