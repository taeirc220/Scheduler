// Typed fetch helpers for the backend (SPEC §2). Endpoints return `{ error: CODE }` for an
// expected "not ready yet" state (e.g. no upload); that's modeled here, not thrown as an
// exception -- only a genuine network/HTTP failure throws.

import { ruleIssueLabel } from './ruleIssueLabels'

export interface Issue {
  severity: 'error' | 'warning'
  code: string
  row: number | null
  column: string | null
  student_id: string | null
  detail: string
  dropped: string | null
  // SPEC §6.1/§8 (added 2026-12-13): set only for a day-level issue with no single student to
  // key off (H7's two daily-session-cap codes) -- null for every other issue.
  day: number | null
}

export interface ValidationSummary {
  student_count: number
  window_count: number
  option_count: number
  issues: Issue[]
  acknowledged: boolean
}

export type ApiResult<T> = T | { error: string }

export function isError<T>(result: ApiResult<T>): result is { error: string } {
  return typeof result === 'object' && result !== null && 'error' in result
}

async function asJson<T>(response: Response): Promise<T> {
  if (!response.ok && response.status !== 422) {
    throw new Error(`${response.status} ${response.statusText}`)
  }
  return response.json() as Promise<T>
}

// Known pydantic validator messages translated to plain Hebrew (the raw message is in English
// and names no specific rule a non-technical instructor would recognise).
const VALIDATION_MESSAGE_LABELS: Record<string, string> = {
  'week_start must be a Sunday': 'תאריך תחילת השבוע חייב להיות יום ראשון',
  'latest_start must be after earliest_start': 'שעת הסיום האחרונה להתחלת שיעור חייבת להיות מאוחרת משעת ההתחלה המוקדמת',
  // SPEC §8/§9: the UI never offers a pick button for a non-pickable candidate, but this is
  // the backend's own enforcement -- kept as a real, readable message in case it's ever hit.
  CANDIDATE_NOT_PICKABLE: 'אפשר לבחור רק תוצאה במדויק כתובת (לא רמת עיר או רחוב בלבד)',
  // SPEC §6.x: driving-test entry rejections (main.py's own string details, plus its pydantic
  // model_validator messages, which land here too since they're in English by default).
  DRIVING_TEST_STUDENT_ALREADY_HAS_ONE: 'לתלמיד/ה הזה יש כבר טסט השבוע',
  DRIVING_TEST_OVERLAPS_ANOTHER: 'הטסט חופף לטסט אחר שכבר נקבע',
  DRIVING_TEST_NOT_FOUND: 'הטסט הזה לא קיים יותר',
  STUDENT_NOT_FOUND: 'התלמיד/ה הזה לא נמצא',
  'a driving test needs 1 or 2 students': 'יש לבחור תלמיד אחד או שניים לטסט',
  'a driving test cannot list the same student twice': 'לא ניתן לבחור את אותו תלמיד/ה פעמיים',
}

// Pydantic's own 422 body shapes `detail` as a list of error objects (each with its own `msg`),
// not a plain string -- unlike the handwritten `HTTPException(detail=...)` used elsewhere in this
// backend. Reading only `detail: string` left a pydantic validation failure (e.g. a non-Sunday
// week-start date) silently falling back to `response.statusText` ("Unprocessable Entity"),
// never explaining the actual reason.
function detailFromBody(body: unknown): string | null {
  if (typeof body !== 'object' || body === null || !('detail' in body)) return null
  const value = (body as { detail: unknown }).detail
  if (typeof value === 'string') return VALIDATION_MESSAGE_LABELS[value] ?? value
  if (Array.isArray(value)) {
    const messages = value
      .map((item) => (typeof item === 'object' && item !== null && 'msg' in item
        ? String((item as { msg: unknown }).msg) : null))
      .filter((msg): msg is string => msg !== null)
      .map((msg) => msg.replace(/^Value error, /, ''))
    if (messages.length > 0) {
      return messages.map((msg) => VALIDATION_MESSAGE_LABELS[msg] ?? msg).join('; ')
    }
  }
  return null
}

// For the repair endpoints: a 404/422/502 is an expected outcome (unknown student, pin outside
// the service area, geocoding unavailable), not a bug -- modeled as { error } like everything
// else here, reading FastAPI's own `detail` field for the message.
async function asJsonOrError<T>(response: Response): Promise<ApiResult<T>> {
  if (!response.ok) {
    let detail = response.statusText
    try {
      const body: unknown = await response.json()
      detail = detailFromBody(body) ?? detail
    } catch {
      // keep statusText
    }
    return { error: detail }
  }
  return response.json() as Promise<T>
}

const jsonHeaders = { 'Content-Type': 'application/json' }

// SPEC §2 step 1 (fixed 2026-12-08, instructor report): a network failure (the backend
// unreachable) used to throw the same plain `fetch` TypeError as any other failure, and the
// screen showed one generic "invalid file" message for every cause -- including a dead server,
// which has nothing to do with the file itself. `fetch` failing outright is marked
// NETWORK_ERROR; an HTTP error status carries the server's own detail text when there is one.
export async function uploadFile(file: File): Promise<ValidationSummary> {
  const body = new FormData()
  body.append('file', file)
  let response: Response
  try {
    response = await fetch('/api/upload', { method: 'POST', body })
  } catch {
    throw new Error('NETWORK_ERROR')
  }
  if (!response.ok && response.status !== 422) {
    let detail = `${response.status} ${response.statusText}`
    try {
      detail = detailFromBody(await response.json()) ?? detail
    } catch {
      // keep the status text
    }
    throw new Error(detail)
  }
  return response.json() as Promise<ValidationSummary>
}

export function getValidation(): Promise<ApiResult<ValidationSummary>> {
  return fetch('/api/validation').then(asJson<ApiResult<ValidationSummary>>)
}

export function acknowledgeValidation(): Promise<ApiResult<ValidationSummary>> {
  return fetch('/api/validation/acknowledge', { method: 'POST' })
    .then(asJson<ApiResult<ValidationSummary>>)
}

// --- Location status and repair (SPEC §8, H5) -----------------------------------------------

export interface Candidate {
  label: string
  lat: number
  lng: number
  confidence: number | null
  pickable: boolean // SPEC §8/§9: only a street-address/premise-level result
  precision: string // plain-Hebrew precision label, for display next to the candidate
}

export interface HomeStatus {
  status: 'verified' | 'flagged' | 'failed' | 'pinned' | 'overridden'
  outcome: string
  candidates: Candidate[]
  selected_index: number | null
  pin: [number, number] | null
  overridden: boolean
  only_city_level: boolean // every candidate is city-level only -- no street was found at all
  typed_address: string | null // the text actually geocoded (original export text, or an edit)
}

export interface PlaceStatus {
  text: string
  kind: 'SCHOOL' | 'MALL'
  status: 'verified' | 'unresolved'
}

export interface StudentLocationStatus {
  student_id: string
  home: HomeStatus | null
  places: PlaceStatus[]
}

export interface LocationsStatus {
  geocoding_error: string | null
  students: StudentLocationStatus[]
  // The internal test's fixed meeting point (SPEC §6.7/§8, added 2026-11-28): a standing
  // setting, not tied to any one student -- null only if it's never been resolved at all
  // (e.g. its Places entry was never geocoded even once).
  meeting_point: PlaceStatus | null
}

export function getValidationLocations(): Promise<ApiResult<LocationsStatus>> {
  return fetch('/api/validation/locations').then(asJson<ApiResult<LocationsStatus>>)
}

export function editHomeAddress(
  studentId: string,
  address: string,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/edit`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ address }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function selectHomeCandidate(
  studentId: string,
  candidateIndex: number,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/select`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ candidate_index: candidateIndex }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function setHomePin(
  studentId: string,
  lat: number,
  lng: number,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/pin`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ lat, lng }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function overrideHome(
  studentId: string,
  overridden: boolean,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/override`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ overridden }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function mapPlaceAlias(
  text: string,
  placeId: string,
): Promise<ApiResult<LocationsStatus>> {
  return fetch('/api/validation/locations/place/alias', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ text, place_id: placeId }),
  }).then(asJsonOrError<LocationsStatus>)
}

// SPEC §5.2/§8 (added 2026-11-28): the Places list itself, and the search-by-name/address
// alternative to typing a raw Google place ID -- the instructor picks a place, never an ID.

export interface PlaceListEntry {
  place_id: string
  address: string
  aliases: string[]
}

export function getPlaces(): Promise<ApiResult<{ places: PlaceListEntry[] }>> {
  return fetch('/api/places').then(asJson<ApiResult<{ places: PlaceListEntry[] }>>)
}

export interface PlaceSearchCandidate {
  label: string
  place_id: string
  lat: number
  lng: number
}

export function searchPlace(query: string): Promise<ApiResult<{ candidates: PlaceSearchCandidate[] }>> {
  return fetch('/api/validation/locations/place/search', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ query }),
  }).then(asJsonOrError<{ candidates: PlaceSearchCandidate[] }>)
}

export function matchPlace(
  text: string,
  placeId: string,
  address: string,
): Promise<ApiResult<LocationsStatus>> {
  return fetch('/api/validation/locations/place/match', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ text, place_id: placeId, address }),
  }).then(asJsonOrError<LocationsStatus>)
}

// --- Requests (SPEC §2 step 3, §6.3) ---------------------------------------------------------

export interface RequestWindow {
  index: number
  day: number
  start: number
  end: number
  places: string[]
  enabled: boolean
}

// Three fixed stages (SPEC §6.3, redefined 2026-11-26) -- no "automatic" any more.
export type LessonTypeMode = 'STANDARD_ONLY' | 'TRANSITIONING' | 'DOUBLE_ONLY'

export interface StudentRequest {
  id: string
  name: string
  special_requests: string | null
  lesson_type_mode: LessonTypeMode
  // False for a student with no explicitly saved stage (defaulted to STANDARD_ONLY) --
  // highlighted on the Requests screen so the instructor confirms them.
  lesson_type_confirmed: boolean
  must_schedule: boolean
  // H8 (SPEC §6.1, added 2026-11-26): session-only cap on regular sessions this week, default
  // 1. A driving test's own block never counts toward this.
  max_sessions_per_week: number
  // Explicit whole-student removal for this week (SPEC §2/§7/§8, added 2026-12-16) -- the
  // "הסר"/"החזר" button. `current_lesson_index` is this student's own index into the current
  // schedule's lessons, if any, so removing can also offer to delete that lesson (DELETE
  // /api/review/lessons/{index}) and free the slot.
  removed: boolean
  current_lesson_index: number | null
  windows: RequestWindow[]
}

export interface RequestsList {
  students: StudentRequest[]
}

export function getRequests(): Promise<ApiResult<RequestsList>> {
  return fetch('/api/requests').then(asJson<ApiResult<RequestsList>>)
}

export function setLessonTypeMode(
  studentId: string,
  mode: LessonTypeMode,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/lesson-type`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ mode }),
  }).then(asJsonOrError<StudentRequest>)
}

export function setMustSchedule(
  studentId: string,
  mustSchedule: boolean,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/must-schedule`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ must_schedule: mustSchedule }),
  }).then(asJsonOrError<StudentRequest>)
}

export function setMaxSessionsPerWeek(
  studentId: string,
  maxSessionsPerWeek: number,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/max-sessions`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ max_sessions_per_week: maxSessionsPerWeek }),
  }).then(asJsonOrError<StudentRequest>)
}

export function setRemoved(
  studentId: string,
  removed: boolean,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/remove`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ removed }),
  }).then(asJsonOrError<StudentRequest>)
}

export function toggleWindow(
  studentId: string,
  index: number,
  enabled: boolean,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/windows/${index}/toggle`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ enabled }),
  }).then(asJsonOrError<StudentRequest>)
}

// --- Working hours (SPEC §2 step 4, §5.1, H6 redefined 2026-11-14) ---------------------------

// A *blocked* range only now (e.g. a lunch break) -- never a lesson's own start/end.
export interface WorkingHoursRange {
  start: number
  end: number
}

// One day's working hours: a lesson must START at or after earliest_start AND END at or
// before latest_end -- both ends apply. `blocked` ranges (if any) still fully exclude the
// lesson's interval, independent of these bounds.
export interface DayHours {
  earliest_start: number
  latest_end: number
}

export interface EffectiveDayHours extends DayHours {
  blocked: WorkingHoursRange[]
}

export interface WorkingHoursSummary {
  defaults: Record<string, DayHours>
  friday_enabled: boolean
  friday_hours: DayHours | null
  blocks: Record<string, WorkingHoursRange[]>
  // This week's own "לא עובד ביום הזה" cancellations (SPEC §2/§5.1, added 2026-12-16) -- on
  // top of `friday_enabled`/`defaults`, never remembered as a default, cleared every week.
  cancelled_days: number[]
  working_hours: Record<string, EffectiveDayHours>
  confirmed: boolean
  week_start: string // ISO date (YYYY-MM-DD), always a Sunday
  // "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16): set once, right after this week's own
  // start date matches a locked week already saved to disk -- null if nothing matched (a
  // first-time week start, or a genuinely different week).
  week_lock_report: WeekLockReport | null
  // Google Routes matrix usage this calendar month (SPEC §9, added 2026-12-20) -- `cap` is
  // the free-tier monthly element limit, shown so the instructor can see how close a run gets
  // before it costs money.
  matrix_usage: MatrixUsage
}

export interface WeekLockReport {
  matched: string[]
  availability_changed: string[]
  missing_restored: string[]
  missing_unrestorable: string[]
}

export interface MatrixUsage {
  elements: number
  cap: number
}

export function getWorkingHours(): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours').then(asJsonOrError<WorkingHoursSummary>)
}

export function setBlockedRanges(
  blocks: Record<number, WorkingHoursRange[]>,
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/blocks', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ blocks }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export function setDayHours(
  day: number,
  hours: DayHours,
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch(`/api/working-hours/days/${day}`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify(hours),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export function setFriday(
  enabled: boolean,
  hours: DayHours,
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/friday', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ enabled, ...hours }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export interface DayCancelImpactLesson {
  student_id: string
  name: string
  lesson_type: string
  overridden: boolean
}

export interface DayCancelImpactDrivingTest {
  index: number
  test_start: number
  student_names: string[]
}

export interface DayCancelImpactInternalTest {
  student_id: string
  name: string
}

export interface DayCancelImpact {
  lessons: DayCancelImpactLesson[]
  driving_tests: DayCancelImpactDrivingTest[]
  internal_tests: DayCancelImpactInternalTest[]
}

export function getDayCancelImpact(day: number): Promise<ApiResult<DayCancelImpact>> {
  return fetch(`/api/working-hours/days/${day}/cancel-impact`).then(asJsonOrError<DayCancelImpact>)
}

export function setDayCancelled(
  day: number,
  cancelled: boolean,
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch(`/api/working-hours/days/${day}/cancel`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ cancelled }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export function confirmWorkingHours(): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/confirm', { method: 'POST' }).then(
    asJsonOrError<WorkingHoursSummary>,
  )
}

export function setWeekStart(weekStart: string): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/week-start', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ week_start: weekStart }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

// --- Driving tests (SPEC §6.x, added 2026-11-11) ---------------------------------------------

export interface DrivingTestWarning {
  code: string
  student_id: string | null
}

export interface DrivingTest {
  index: number
  day: number
  test_start: number
  student_ids: string[]
  // Resolves every id in student_ids to a display name -- roster or walk-in (free-text, added
  // 2026-11-25) alike -- so nothing here needs a separate roster lookup to show a test card.
  student_names: Record<string, string>
  block_start: number
  block_end: number
  warnings: DrivingTestWarning[]
}

export interface DrivingTestsSummary {
  tests: DrivingTest[]
  confirmed: boolean
}

export function getDrivingTests(): Promise<ApiResult<DrivingTestsSummary>> {
  return fetch('/api/driving-tests').then(asJsonOrError<DrivingTestsSummary>)
}

// One test slot: either an existing roster student (by id) or a free-text name for a student
// not in the uploaded roster (SPEC §6.5, added 2026-11-25).
export type DrivingTestStudentRef = { student_id: string } | { name: string }

export function addDrivingTest(
  day: number, testStart: number, students: DrivingTestStudentRef[],
): Promise<ApiResult<DrivingTestsSummary>> {
  return fetch('/api/driving-tests', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ day, test_start: testStart, students }),
  }).then(asJsonOrError<DrivingTestsSummary>)
}

export function removeDrivingTest(index: number): Promise<ApiResult<DrivingTestsSummary>> {
  return fetch(`/api/driving-tests/${index}`, { method: 'DELETE' }).then(
    asJsonOrError<DrivingTestsSummary>,
  )
}

export function confirmDrivingTests(): Promise<ApiResult<DrivingTestsSummary>> {
  return fetch('/api/driving-tests/confirm', { method: 'POST' }).then(
    asJsonOrError<DrivingTestsSummary>,
  )
}

// --- Internal tests ("טסט פנימי", SPEC §6.7, added 2026-11-27) -------------------------------
// Shares driving tests' own confirmation gate (confirmDrivingTests) -- one Tests-screen
// confirmation covers both, not a separate one.

export interface InternalTestOption {
  day: number
  test_start: number
}

export interface InternalTest {
  index: number
  student_id: string
  student_name: string
  options: InternalTestOption[]
}

export interface InternalTestsSummary {
  tests: InternalTest[]
  confirmed: boolean
}

export function getInternalTests(): Promise<ApiResult<InternalTestsSummary>> {
  return fetch('/api/internal-tests').then(asJsonOrError<InternalTestsSummary>)
}

export function setInternalTest(
  studentId: string, options: InternalTestOption[],
): Promise<ApiResult<InternalTestsSummary>> {
  return fetch('/api/internal-tests', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ student_id: studentId, options }),
  }).then(asJsonOrError<InternalTestsSummary>)
}

export function removeInternalTest(index: number): Promise<ApiResult<InternalTestsSummary>> {
  return fetch(`/api/internal-tests/${index}`, { method: 'DELETE' }).then(
    asJsonOrError<InternalTestsSummary>,
  )
}

// --- Solve (SPEC §2 step 5, §12 M4 scope note) -----------------------------------------------

export interface SolveResultSummary {
  status: string
  objective_gap: number
  tiers_completed: number
  deterministic_time_used: number
  possibly_nonreproducible: boolean
  scheduled_count: number
  unscheduled_count: number
}

export interface SolveStatus {
  status: string // idle | running | done | error | timeout
  elapsed_seconds: number | null
  ceiling_seconds: number
  result?: SolveResultSummary
  error?: string
}

export function startSolve(): Promise<ApiResult<SolveStatus>> {
  return fetch('/api/solve', { method: 'POST' }).then(asJsonOrError<SolveStatus>)
}

export function getSolveStatus(): Promise<SolveStatus> {
  return fetch('/api/solve/status').then(asJson<SolveStatus>)
}

export function applyExtensionHint(index: number): Promise<ApiResult<SolveStatus>> {
  return fetch(`/api/review/extension-hints/${index}/apply`, { method: 'POST' })
    .then(asJsonOrError<SolveStatus>)
}

// --- Review (SPEC §2 step 6, §8) --------------------------------------------------------------

export interface ReviewLesson {
  student_id: string
  day: number
  start: number
  end: number
  lesson_type: string
  pickup: string
  drop: string
  pickup_label: string // the specific place (e.g. a school's own name), not just its type
  drop_label: string
  chained: boolean
  locked: boolean
  // Three handover states (SPEC §6.1/H2, added 2026-11-25): null for a day's first lesson
  // (nothing before it to transfer from). Exactly one of the two minute figures is set, except
  // for "HANDOVER" where both are null.
  transfer_kind: 'CHAINED' | 'HANDOVER' | 'SOLO' | null
  chained_drive_minutes: number | null
  solo_drive_minutes: number | null
  // Display-only (SPEC §10, added 2026-11-26): true when solo_drive_minutes is longer than the
  // long_solo_drive_minutes setting -- highlighted in red, never a rule.
  solo_drive_is_long: boolean
  // SPEC §6.7 (added 2026-11-27): the fixed test time and meeting point, both null unless
  // lesson_type is INTERNAL_TEST.
  internal_test_start: number | null
  internal_test_meeting_point_label: string | null
  // SPEC §6.1/§8 (added 2026-12-13): the rule codes the instructor confirmed breaking when
  // manually scheduling this lesson -- empty for a solver-placed lesson or an edit that broke
  // no rule.
  override_codes: string[]
}

export interface InternalTestFailure {
  student_id: string
  student_name: string
  reason: string
}

export interface UnscheduledItem {
  student_id: string
  reason: string
  detail: string
  must_schedule: boolean
}

// Per-day and weekly compactness metrics (SPEC §6.2 item 3, added 2026-11-16): first lesson
// start, last lesson end, teaching minutes, idle minutes, minutes driving alone, and the share
// of the day spent teaching -- shown so the instructor can judge a schedule directly, under
// either objective mode.
export interface DayMetrics {
  day: number
  first_start: number
  last_end: number
  teaching_minutes: number
  idle_minutes: number
  solo_drive_minutes: number
  teaching_share: number | null // null only for a degenerate zero-span day, never a real one
}

export interface WeekMetrics {
  days: DayMetrics[] // only days with >=1 lesson, sorted by day
  total_teaching_minutes: number
  total_idle_minutes: number
  total_solo_drive_minutes: number
}

// One lesson whose removal -- followed by a real reflow of its day, not a bare deletion (SPEC
// §8, added 2026-11-30, reworked 2026-12-01) -- either closes a long break or saves at least
// 60 idle minutes that day. `new_first_start`/`new_last_end` differ from the `old_*` ones only
// when the removed lesson was the day's first/last (including a driving-test block), so the
// Review screen can say the day will start later or end earlier instead of a generic message.
export interface BreakSuggestion {
  day: number
  lesson_index: number
  student_id: string
  student_name: string
  lesson_start: number
  idle_saved_minutes: number
  closes_long_break: boolean
  old_first_start: number
  new_first_start: number
  old_last_end: number
  new_last_end: number
}

export interface ReviewData extends SolveResultSummary {
  partial: boolean
  lessons: ReviewLesson[]
  unscheduled: UnscheduledItem[]
  // Explicitly removed on the Requests screen this week (SPEC §2/§7/§8, added 2026-12-16) --
  // never part of `unscheduled`, shown in its own collapsed group with an undo button.
  removed_students: { id: string; name: string }[]
  driving_tests: DrivingTest[]
  internal_test_failures: InternalTestFailure[]
  outdated: boolean
  auto_unlocked_students: string[]
  // "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16): days locked as a whole, via lockDay --
  // every lesson on them shares the per-lesson `locked` flag above, set/cleared together.
  locked_days: number[]
  week_metrics: WeekMetrics
  break_suggestions: BreakSuggestion[]
  break_suggestion_undo_available: boolean
  missing_travel_pairs: number
  extension_hints: ExtensionHint[]
  extension_hints_status: 'idle' | 'computing' | 'done'
}

export interface ExtensionHint {
  kind: 'earlier_start' | 'later_end' | 'lesson_type_switch'
  day: number | null
  earliest_start: number | null
  latest_end: number | null
  student_id: string | null
  newly_scheduled: string[]
}

// Plain-string error codes the edit endpoints raise directly (main.py), outside rules.validate()
// -- e.g. a swap partner whose home/school/mall was never resolved. Without this map, these
// codes reached the instructor completely unchanged ("LOCATION_UNRESOLVED"), which is as good as
// no message at all for a non-technical Hebrew speaker: a rejected edit that shows nothing they
// can read is indistinguishable from an edit that silently did nothing (SPEC §8).
const EDIT_ERROR_LABELS: Record<string, string> = {
  LOCATION_UNRESOLVED: 'המיקום של התלמיד/ה (בית, קניון או בית ספר) לא אומת עדיין',
  ILLEGAL_PICKUP_PLACE: 'סוג השיעור הזה לא יכול להתחיל ממקום האיסוף הזה',
  CANNOT_SWAP_WITH_ITSELF: 'לא ניתן להחליף שיעור עם עצמו',
  LESSON_NOT_FOUND: 'השיעור הזה לא קיים יותר (ייתכן שהשיבוץ השתנה) -- רענן את המסך',
  NO_SOLVE_RESULT: 'אין עדיין שיבוץ -- יש להריץ שיבוץ קודם',
  NO_WEEK_ROUTING: 'זמני הנסיעה לשבוע הזה עדיין לא חושבו',
  NO_BREAK_SUGGESTION_FOR_DAY: 'ההצעה הזו כבר לא רלוונטית -- ייתכן שהשיבוץ השתנה',
  NO_BREAK_SUGGESTION_TO_UNDO: 'אין פעולת הסרה אחרונה לבטל',
}

// A review edit's 422 body carries `detail` as a list of Issues (rules.validate()'s own
// output), not a plain string -- asJsonOrError only handles the string case, so edits need
// their own parsing to surface which rule actually failed, not just "Unprocessable Entity".
function _editErrorMessage(response: Response, body: unknown): string {
  const value = (body as { detail?: unknown } | null)?.detail
  if (typeof value === 'string') {
    return EDIT_ERROR_LABELS[value] ?? value
  }
  if (Array.isArray(value)) {
    return (value as Issue[])
      .map((issue) => `${ruleIssueLabel(issue.code)}${issue.detail ? ` (${issue.detail})` : ''}`)
      .join('; ')
  }
  return response.statusText
}

async function asEditResult<T>(response: Response): Promise<ApiResult<T>> {
  if (!response.ok) {
    let body: unknown = null
    try {
      body = await response.json()
    } catch {
      // keep body null -> falls back to response.statusText below
    }
    return { error: _editErrorMessage(response, body) }
  }
  return response.json() as Promise<T>
}

// SPEC §6.1/§8 (added 2026-12-13): add/move/swap/lesson-type-change can break any rule but
// H2_OVERLAP with the instructor's confirmation ("לבצע בכל זאת"). A 409 (not yet confirmed)
// carries the same Issue-list `detail` shape as a 422 (blocked outright) -- the status code is
// what tells the caller whether a confirm button can fix this or not.
export interface NeedsConfirmation {
  needsConfirm: true
  issues: Issue[]
}

export type EditOutcome<T> = ApiResult<T> | NeedsConfirmation

export function needsConfirmation<T>(result: EditOutcome<T>): result is NeedsConfirmation {
  return typeof result === 'object' && result !== null && 'needsConfirm' in result
}

async function asOverridableEditResult<T>(response: Response): Promise<EditOutcome<T>> {
  if (response.ok) {
    return response.json() as Promise<T>
  }
  let body: unknown = null
  try {
    body = await response.json()
  } catch {
    // keep body null -> falls back to response.statusText below
  }
  if (response.status === 409) {
    const value = (body as { detail?: unknown } | null)?.detail
    if (Array.isArray(value)) {
      return { needsConfirm: true, issues: value as Issue[] }
    }
  }
  return { error: _editErrorMessage(response, body) }
}

export function getReview(): Promise<ApiResult<ReviewData>> {
  return fetch('/api/review').then(asJsonOrError<ReviewData>)
}

export function lockLesson(index: number, locked: boolean): Promise<ApiResult<ReviewData>> {
  return fetch(`/api/review/lessons/${index}/lock`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ locked }),
  }).then(asEditResult<ReviewData>)
}

// "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16): locks (or unlocks) every lesson on `day` at
// once -- the same per-lesson flag as lockLesson above, set/cleared together.
export function lockDay(day: number, locked: boolean): Promise<ApiResult<ReviewData>> {
  return fetch(`/api/review/days/${day}/lock`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ locked }),
  }).then(asEditResult<ReviewData>)
}

// "התחל שבוע חדש" (SPEC §2/§8, added 2026-12-16): forgets every locked day and "נשלח" mark for
// this week, on disk and in this session. The caller confirms with the instructor first.
export function clearWeekLock(): Promise<ApiResult<ReviewData | { ok: true }>> {
  return fetch('/api/review/week-lock/clear', { method: 'POST' }).then(
    asJsonOrError<ReviewData | { ok: true }>,
  )
}

export function moveLesson(
  index: number,
  day: number,
  start: number,
  confirmOverride = false,
): Promise<EditOutcome<ReviewData>> {
  return fetch(`/api/review/lessons/${index}/move`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ day, start, confirm_override: confirmOverride }),
  }).then(asOverridableEditResult<ReviewData>)
}

export function deleteLesson(index: number): Promise<ApiResult<ReviewData>> {
  return fetch(`/api/review/lessons/${index}`, { method: 'DELETE' }).then(
    asEditResult<ReviewData>,
  )
}

export function resolvePartial(): Promise<ApiResult<SolveStatus>> {
  return fetch('/api/review/resolve', { method: 'POST' }).then(asJsonOrError<SolveStatus>)
}

export function acceptBreakSuggestion(day: number): Promise<ApiResult<ReviewData>> {
  return fetch(`/api/review/break-suggestions/${day}/accept`, { method: 'POST' }).then(
    asEditResult<ReviewData>,
  )
}

export function undoBreakSuggestion(): Promise<ApiResult<ReviewData>> {
  return fetch('/api/review/break-suggestions/undo', { method: 'POST' }).then(
    asEditResult<ReviewData>,
  )
}


export interface AddLessonBody {
  student_id: string
  lesson_type: string
  day: number
  start: number
  pickup: string
  confirm_override?: boolean
}

export function addLesson(body: AddLessonBody): Promise<EditOutcome<ReviewData>> {
  return fetch('/api/review/add', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify(body),
  }).then(asOverridableEditResult<ReviewData>)
}

export function changeLessonType(
  index: number,
  lessonType: string,
  confirmOverride = false,
): Promise<EditOutcome<ReviewData>> {
  return fetch(`/api/review/lessons/${index}/type`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ lesson_type: lessonType, confirm_override: confirmOverride }),
  }).then(asOverridableEditResult<ReviewData>)
}

export function swapLessons(
  index: number,
  otherIndex: number,
  confirmOverride = false,
): Promise<EditOutcome<ReviewData>> {
  return fetch(`/api/review/lessons/${index}/swap`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ other_index: otherIndex, confirm_override: confirmOverride }),
  }).then(asOverridableEditResult<ReviewData>)
}

// --- export (SPEC §10, M5) --------------------------------------------------------------------

// Not JSON, so it doesn't fit ApiResult<T> -- the caller downloads the blob directly and builds
// its own (Hebrew) filename; the backend's Content-Disposition is an ASCII-safe fallback only.
export async function exportWorkbook(): Promise<{ blob: Blob } | { error: string }> {
  const response = await fetch('/api/export')
  if (!response.ok) {
    let detail = response.statusText
    try {
      const body: unknown = await response.json()
      if (typeof body === 'object' && body !== null && 'detail' in body) {
        const value = (body as { detail: unknown }).detail
        if (typeof value === 'string') detail = value
      }
    } catch {
      // keep statusText
    }
    return { error: detail }
  }
  return { blob: await response.blob() }
}

// --- messages (SPEC §8, added 2026-12-06) ----------------------------------------------------

export interface MessageEntry {
  student_id: string
  name: string
  message: string
  whatsapp_link: string
  status: 'not_sent' | 'sent' | 'needs_resend'
  // The days (0 = Sunday) this particular message actually covers -- SPEC §8, added
  // 2026-12-16, so a day filter can mark/unmark sent per day without re-deriving it.
  days: number[]
}

export interface MessagesSummary {
  students: MessageEntry[]
  sent_count: number
  total: number
}

// `days` (SPEC §8, added 2026-12-16): omit for every day (unchanged default); pass the
// selected day indices to include only those days' lessons in every message, hiding any
// student with nothing on them.
export function getMessages(days?: number[]): Promise<ApiResult<MessagesSummary>> {
  const query = days && days.length > 0 ? `?days=${days.join(',')}` : ''
  return fetch(`/api/messages${query}`).then(asJson<ApiResult<MessagesSummary>>)
}

export function setMessageSent(
  studentId: string,
  sent: boolean,
  days?: number[],
): Promise<ApiResult<MessagesSummary>> {
  return fetch(`/api/messages/${studentId}/sent`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ sent, days: days && days.length > 0 ? days : null }),
  }).then(asJsonOrError<MessagesSummary>)
}
