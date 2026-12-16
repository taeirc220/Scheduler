import { Fragment, useState } from 'react'
import { useEffect } from 'react'
import {
  acceptBreakSuggestion,
  addLesson,
  applyExtensionHint,
  changeLessonType,
  deleteLesson,
  exportWorkbook,
  getReview,
  clearWeekLock,
  getSolveStatus,
  getWorkingHours,
  isError,
  lockDay,
  lockLesson,
  moveLesson,
  needsConfirmation,
  resolvePartial,
  setRemoved,
  swapLessons,
  undoBreakSuggestion,
  type BreakSuggestion,
  type DrivingTest,
  type EditOutcome,
  type ExtensionHint,
  type Issue,
  type ReviewData,
  type ReviewLesson,
  type SolveStatus,
  type StudentRequest,
  type UnscheduledItem,
} from '../api'
import {
  CheckIcon, ClockIcon, LinkIcon, LockIcon, MoveIcon, SwapIcon, TrashIcon, UnlockIcon,
  WarningIcon,
} from '../Icon'
import { DAY_LABELS, LESSON_TYPE_LABELS, PLACE_LABELS, drivingTestLabel, minutesToTimeInput, studentLabel, timeInputToMinutes } from '../labels'
import ProgressBar from '../ProgressBar'
import { groupLabel } from '../reasonLabels'
import { ruleIssueLabel } from '../ruleIssueLabels'
import { solveErrorMessage } from '../solveErrorLabels'
import StudentName from '../StudentName'
import TimeRange from '../TimeRange'

interface ReviewScreenProps {
  studentNames: Record<string, string>
  students: StudentRequest[]
  onContinue: () => void
}

/** Whether `student` could plausibly take over a slot at `day`/`start`-`end` picked up at
 * `place` -- an enabled window on that day, covering the full lesson time, that lists that
 * pickup place (SPEC §2's per-window toggle, H1). This is a UX-level pre-filter for the swap
 * dropdown, not a substitute for the server's own validate() check (location verification,
 * travel times, working hours, etc. aren't checked here) -- the edit can still be rejected
 * after a filtered pick, just far less often. */
function studentCoversSlot(
  student: StudentRequest | undefined, day: number, start: number, end: number, place: string,
): boolean {
  if (!student) return false
  return student.windows.some(
    (w) => w.enabled && w.day === day && w.start <= start && end <= w.end
      && w.places.includes(place),
  )
}

function canSwap(
  a: IndexedLesson, b: IndexedLesson, studentsById: Record<string, StudentRequest>,
): boolean {
  if (a.lesson.student_id === b.lesson.student_id) return false
  const studentForA = studentsById[b.lesson.student_id] // b's student would move into a's slot
  const studentForB = studentsById[a.lesson.student_id]
  return (
    studentCoversSlot(studentForA, a.lesson.day, a.lesson.start, a.lesson.end, a.lesson.pickup)
    && studentCoversSlot(studentForB, b.lesson.day, b.lesson.start, b.lesson.end, b.lesson.pickup)
  )
}

const LESSON_TYPES = Object.keys(LESSON_TYPE_LABELS)
const PLACES = Object.keys(PLACE_LABELS)

// Lesson-length minutes (domain cheat sheet, CLAUDE.md) -- used only to pick a default add-row
// option that's actually long enough, never sent to the server (the server derives its own
// duration from lesson_type the same way).
const LESSON_TYPE_MINUTES: Record<string, number> = { STANDARD: 60, DOUBLE: 80, INTERNAL_TEST: 100 }

/** A short, plain-Hebrew reason list for a rejected or not-yet-confirmed edit (SPEC §6.1/§8,
 * added 2026-12-13): one line per issue, each a code's own label plus its detail when there is
 * one. Shown next to the row's own button, not in a top-of-page banner. */
function issuesMessage(issues: Issue[]): string {
  return issues
    .map((issue) => `${ruleIssueLabel(issue.code)}${issue.detail ? ` (${issue.detail})` : ''}`)
    .join('; ')
}

/** The student's first feasible option this week (SPEC §8, added 2026-12-13): the earliest
 * working day (in `dayOrder`, working days first) with an enabled window long enough for
 * `lessonType` and offering at least one pickup place -- that window's own start and first
 * place. `null` if nothing fits (falls back to the old Sunday/08:00 default). A best-effort
 * pick, not a guarantee: the server's own validate() still decides for real. */
function firstFeasibleAddOption(
  student: StudentRequest | undefined, lessonType: string, dayOrder: number[],
): { day: number; start: string; pickup: string } | null {
  if (!student) return null
  const duration = LESSON_TYPE_MINUTES[lessonType] ?? 60
  for (const day of dayOrder) {
    const windows = student.windows
      .filter((w) => w.enabled && w.day === day && w.end - w.start >= duration && w.places.length > 0)
      .sort((a, b) => a.start - b.start)
    if (windows.length > 0) {
      return { day, start: minutesToTimeInput(windows[0].start), pickup: windows[0].places[0] }
    }
  }
  return null
}

interface IndexedLesson {
  lesson: ReviewLesson
  index: number
}

function LessonTypeBadge({ type }: { type: string }) {
  const isDouble = type === 'DOUBLE' || type === 'INTERNAL_TEST'
  return (
    <span className={`badge ${isDouble ? 'badge-double' : 'badge-muted'}`}>
      {LESSON_TYPE_LABELS[type] ?? type}
    </span>
  )
}

/** Three handover states (SPEC §6.1/H2, added 2026-11-25): "מחובר" (the next student drives the
 * previous one to their drop), "החלפה במקום" (same place, no driving -- just the mandatory
 * handover break), or "נפרד" (the instructor drives alone). `null` for a day's first lesson
 * (nothing before it to transfer from). */
function TransferBadge({ kind }: { kind: ReviewLesson['transfer_kind'] }) {
  if (kind === null) {
    return <span style={{ color: 'var(--color-text-muted)', fontSize: 13 }}>—</span>
  }
  const label = kind === 'CHAINED' ? 'מחובר' : kind === 'HANDOVER' ? 'החלפה במקום' : 'נפרד'
  return (
    <span className="badge badge-muted" style={{ gap: 4 }}>
      {kind === 'CHAINED' && <LinkIcon size={12} />}
      {label}
    </span>
  )
}

/** The idle gap between one day's two consecutive lessons (SPEC design pass item 3): shown
 * whenever there's any real gap at all, so a long one visibly stands out among short ones
 * rather than disappearing below some hidden threshold. */
function IdleGapRow({ minutes }: { minutes: number }) {
  return (
    <tr>
      <td
        colSpan={8}
        style={{
          padding: '6px 14px', color: 'var(--color-text-muted)', fontSize: 12,
          textAlign: 'center', background: 'var(--color-bg)',
        }}
      >
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
          <ClockIcon size={13} />
          {minutes} דק&apos; הפסקה עד השיעור הבא
        </span>
      </td>
    </tr>
  )
}

/** A driving-test block shown inline in its own day's table (moved out of a separate standalone
 * section, 2026-11-30), in chronological order among that day's lessons -- same distinct style
 * as before (double-lesson border/background), just placed where it actually falls in the
 * day. */
function TestBlockRow({ test }: { test: DrivingTest }) {
  return (
    <tr>
      <td colSpan={8} style={{ padding: 0 }}>
        <div
          style={{
            border: '1.5px solid var(--color-double)', borderRadius: 'var(--radius-md)',
            margin: '6px 10px', padding: '10px 14px', display: 'flex', flexDirection: 'column',
            gap: 6, background: 'var(--color-double-tint)',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span className="badge badge-double">{drivingTestLabel(test.student_ids.length)}</span>
            <strong>
              {test.student_ids.map((id) => studentLabel(id, test.student_names[id])).join(', ')}
            </strong>
            <span style={{ color: 'var(--color-text-muted)' }}>
              <TimeRange start={test.block_start} end={test.block_end} />
              {' · '}הטסט ב-{minutesToTimeInput(test.test_start)}
            </span>
          </div>
          {test.warnings.length > 0 && (
            <ul style={{ margin: 0, paddingInlineStart: 20 }}>
              {test.warnings.map((warning, i) => (
                <li key={i} style={{ fontSize: 13, color: 'var(--color-warning)' }}>
                  {ruleIssueLabel(warning.code)}
                  {warning.student_id && (
                    <> ({studentLabel(warning.student_id, test.student_names[warning.student_id])})</>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      </td>
    </tr>
  )
}

function BreakSuggestionBanner({
  suggestion, disabled, onChanged, onError,
}: {
  suggestion: BreakSuggestion
  disabled: boolean
  onChanged: (review: ReviewData) => void
  onError: (message: string) => void
}) {
  const [busy, setBusy] = useState(false)

  async function run(action: () => ReturnType<typeof acceptBreakSuggestion>) {
    setBusy(true)
    onError('')
    const result = await action()
    if (isError(result)) {
      onError(result.error)
    } else {
      onChanged(result)
    }
    setBusy(false)
  }

  return (
    <div
      role="status"
      style={{
        margin: '10px 10px 0', padding: '10px 14px', borderRadius: 'var(--radius-md)',
        border: '1.5px solid var(--color-warning)', background: 'var(--color-warning-tint)',
        display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12,
        flexWrap: 'wrap',
      }}
    >
      <span>
        הסרת השיעור של {studentLabel(suggestion.student_id, suggestion.student_name)} ב-
        {minutesToTimeInput(suggestion.lesson_start)} תחסוך {suggestion.idle_saved_minutes} דק&apos;
        המתנה ביום {DAY_LABELS[suggestion.day]}
        {suggestion.new_first_start !== suggestion.old_first_start && (
          <>; היום יתחיל ב-{minutesToTimeInput(suggestion.new_first_start)}</>
        )}
        {suggestion.new_last_end !== suggestion.old_last_end && (
          <>; היום יסתיים ב-{minutesToTimeInput(suggestion.new_last_end)}</>
        )}
      </span>
      <button
        type="button" className="btn btn-secondary btn-sm" disabled={disabled || busy}
        onClick={() => void run(() => acceptBreakSuggestion(suggestion.day))}
      >
        הסר
      </button>
    </div>
  )
}

function LessonRow({
  entry,
  allLessons,
  studentNames,
  studentsById,
  selected,
  disabled,
  onSelect,
  onChanged,
}: {
  entry: IndexedLesson
  allLessons: IndexedLesson[]
  studentNames: Record<string, string>
  studentsById: Record<string, StudentRequest>
  selected: boolean
  disabled: boolean
  onSelect: () => void
  onChanged: (review: ReviewData) => void
}) {
  const { lesson, index } = entry
  const [busy, setBusy] = useState(false)
  const [moveDay, setMoveDay] = useState(lesson.day)
  const [moveStart, setMoveStart] = useState(minutesToTimeInput(lesson.start))
  const [swapWith, setSwapWith] = useState('')
  const [rowMessage, setRowMessage] = useState('')
  const [pendingConfirm, setPendingConfirm] = useState<(() => void) | null>(null)
  const actionsDisabled = busy || disabled

  // For lock/delete, which can never need an override confirmation (SPEC §6.1/§8).
  async function run(action: () => ReturnType<typeof getReview>) {
    setBusy(true)
    setRowMessage('')
    setPendingConfirm(null)
    const result = await action()
    if (isError(result)) {
      setRowMessage(result.error)
    } else {
      onChanged(result)
    }
    setBusy(false)
  }

  // For move/swap/type-change, which can (SPEC §6.1/§8, added 2026-12-13): a 409 means the
  // edit broke an overridable rule and needs "לבצע בכל זאת" before it's applied.
  async function runOverridable(
    action: (confirmOverride: boolean) => Promise<EditOutcome<ReviewData>>,
    confirmOverride = false,
  ) {
    setBusy(true)
    if (!confirmOverride) setRowMessage('')
    const result = await action(confirmOverride)
    if (needsConfirmation(result)) {
      setRowMessage(issuesMessage(result.issues))
      setPendingConfirm(() => () => void runOverridable(action, true))
    } else if (isError(result)) {
      setRowMessage(result.error)
      setPendingConfirm(null)
    } else {
      onChanged(result)
      setRowMessage('')
      setPendingConfirm(null)
    }
    setBusy(false)
  }

  const swappableLessons = allLessons.filter(
    (other) => other.index !== index && canSwap(entry, other, studentsById),
  )

  return (
    <>
      <tr
        className="lesson-row"
        aria-selected={selected}
        onClick={disabled ? undefined : onSelect}
        style={{
          cursor: disabled ? 'default' : 'pointer',
          background: selected ? 'var(--color-primary-tint)' : undefined,
        }}
      >
        <td>
          <StudentName id={lesson.student_id} names={studentNames} showId />
          {lesson.locked && (
            <span title="שיעור נעול" style={{ marginInlineStart: 6, color: 'var(--color-text-muted)' }}>
              <LockIcon size={13} />
            </span>
          )}
          {lesson.override_codes.length > 0 && (
            <span
              title={`שובץ ידנית בחריגה: ${lesson.override_codes.map(ruleIssueLabel).join('; ')}`}
              style={{ marginInlineStart: 6, color: 'var(--color-danger)' }}
            >
              <WarningIcon size={13} />
            </span>
          )}
        </td>
        <td><TimeRange start={lesson.start} end={lesson.end} /></td>
        <td><LessonTypeBadge type={lesson.lesson_type} /></td>
        <td>
          <span dir="rtl">{lesson.pickup_label} ← {lesson.drop_label}</span>
          {lesson.internal_test_start !== null && (
            <div style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>
              הטסט ב-{minutesToTimeInput(lesson.internal_test_start)}, {lesson.internal_test_meeting_point_label}
            </div>
          )}
        </td>
        <td><TransferBadge kind={lesson.transfer_kind} /></td>
        <td>{lesson.chained_drive_minutes ?? ''}</td>
        <td style={lesson.solo_drive_is_long ? { color: 'var(--color-danger)', fontWeight: 600 } : undefined}>
          {lesson.solo_drive_minutes ?? ''}
        </td>
        <td style={{ color: 'var(--color-text-muted)', fontSize: 13 }}>
          {selected ? 'נבחר' : 'לבחירה'}
        </td>
      </tr>
      {selected && (
        <tr className="actions-row">
          <td colSpan={8} style={{ background: 'var(--color-primary-tint)', padding: 14 }}>
            <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', alignItems: 'flex-end' }}>
              <div>
                <span className="field-label">סוג שיעור</span>
                <select
                  value={lesson.lesson_type}
                  disabled={actionsDisabled}
                  onChange={(event) => {
                    const lessonType = event.target.value
                    void runOverridable((confirm) => changeLessonType(index, lessonType, confirm))
                  }}
                >
                  {LESSON_TYPES.map((t) => (
                    <option key={t} value={t}>{LESSON_TYPE_LABELS[t]}</option>
                  ))}
                </select>
              </div>

              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={actionsDisabled}
                onClick={() => void run(() => lockLesson(index, !lesson.locked))}
              >
                {lesson.locked ? <UnlockIcon size={14} /> : <LockIcon size={14} />}
                {lesson.locked ? 'שחרר נעילה' : 'נעל שיעור'}
              </button>

              <div>
                <span className="field-label">הזזה ליום ושעה</span>
                <div style={{ display: 'flex', gap: 6 }}>
                  <select
                    value={moveDay} disabled={actionsDisabled}
                    onChange={(event) => setMoveDay(Number(event.target.value))}
                  >
                    {DAY_LABELS.map((label, day) => (
                      <option key={day} value={day}>{label}</option>
                    ))}
                  </select>
                  <input
                    type="time" dir="ltr" value={moveStart} disabled={actionsDisabled}
                    onChange={(event) => setMoveStart(event.target.value)}
                  />
                  <button
                    type="button" className="btn btn-secondary btn-sm" disabled={actionsDisabled}
                    onClick={() => void runOverridable(
                      (confirm) => moveLesson(index, moveDay, timeInputToMinutes(moveStart), confirm),
                    )}
                  >
                    <MoveIcon size={14} />
                    הזז
                  </button>
                </div>
              </div>

              <div>
                <span className="field-label">החלפה עם תלמיד/ה אחר/ת</span>
                {swappableLessons.length === 0 ? (
                  <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
                    אין שיעור מתאים להחלפה (זמינות או מקום לא מתאימים)
                  </p>
                ) : (
                  <div style={{ display: 'flex', gap: 6 }}>
                    <select
                      value={swapWith} disabled={actionsDisabled}
                      onChange={(event) => setSwapWith(event.target.value)}
                    >
                      <option value="">-- בחר/י --</option>
                      {swappableLessons.map((other) => (
                        <option key={other.index} value={other.index}>
                          {studentLabel(other.lesson.student_id, studentNames[other.lesson.student_id])}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button" className="btn btn-secondary btn-sm"
                      disabled={actionsDisabled || swapWith === ''}
                      onClick={() => void runOverridable(
                        (confirm) => swapLessons(index, Number(swapWith), confirm),
                      )}
                    >
                      <SwapIcon size={14} />
                      החלף
                    </button>
                  </div>
                )}
              </div>

              <button
                type="button" className="btn btn-danger btn-sm" disabled={actionsDisabled}
                onClick={() => void run(() => deleteLesson(index))}
              >
                <TrashIcon size={14} />
                מחק שיעור
              </button>
            </div>

            {rowMessage && (
              <div
                role="alert"
                style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 10 }}
              >
                <span style={{ color: 'var(--color-danger)', fontSize: 13 }}>{rowMessage}</span>
                {pendingConfirm && (
                  <button
                    type="button" className="btn btn-secondary btn-sm" disabled={actionsDisabled}
                    onClick={pendingConfirm}
                  >
                    לבצע בכל זאת
                  </button>
                )}
              </div>
            )}
          </td>
        </tr>
      )}
    </>
  )
}

function AddLessonForm({
  studentId,
  student,
  studentNames,
  dayOrder,
  disabled,
  onChanged,
}: {
  studentId: string
  student: StudentRequest | undefined
  studentNames: Record<string, string>
  dayOrder: number[]
  disabled: boolean
  onChanged: (review: ReviewData) => void
}) {
  const [lessonType, setLessonType] = useState(LESSON_TYPES[0])
  // The student's own first feasible option this week (SPEC §8, added 2026-12-13) -- day,
  // start and pickup place all come from their own windows, not Sunday/08:00. Computed once at
  // mount (by then `dayOrder` has almost always already loaded, since the unscheduled list only
  // renders after the review itself has); a later manual change is never overwritten.
  const [defaultOption] = useState(() => firstFeasibleAddOption(student, lessonType, dayOrder))
  const [day, setDay] = useState(defaultOption?.day ?? 0)
  const [start, setStart] = useState(defaultOption?.start ?? '08:00')
  const [pickup, setPickup] = useState(defaultOption?.pickup ?? PLACES[0])
  const [busy, setBusy] = useState(false)
  const [rowMessage, setRowMessage] = useState('')
  const [pendingConfirm, setPendingConfirm] = useState<(() => void) | null>(null)

  async function handleAdd(confirmOverride = false) {
    setBusy(true)
    if (!confirmOverride) setRowMessage('')
    const result = await addLesson({
      student_id: studentId, lesson_type: lessonType, day, start: timeInputToMinutes(start),
      pickup, confirm_override: confirmOverride,
    })
    if (needsConfirmation(result)) {
      setRowMessage(issuesMessage(result.issues))
      setPendingConfirm(() => () => void handleAdd(true))
    } else if (isError(result)) {
      setRowMessage(result.error)
      setPendingConfirm(null)
    } else {
      onChanged(result)
      setRowMessage('')
      setPendingConfirm(null)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', flexDirection: 'column', gap: 6 }}>
      <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
        <select value={lessonType} onChange={(event) => setLessonType(event.target.value)}>
          {LESSON_TYPES.map((t) => (
            <option key={t} value={t}>
              {LESSON_TYPE_LABELS[t]}
            </option>
          ))}
        </select>
        <select value={day} onChange={(event) => setDay(Number(event.target.value))}>
          {dayOrder.map((d) => (
            <option key={d} value={d}>
              {DAY_LABELS[d]}
            </option>
          ))}
        </select>
        <input type="time" dir="ltr" value={start} onChange={(event) => setStart(event.target.value)} />
        <select value={pickup} onChange={(event) => setPickup(event.target.value)}>
          {PLACES.map((p) => (
            <option key={p} value={p}>
              {PLACE_LABELS[p]}
            </option>
          ))}
        </select>
        <button
          type="button" className="btn btn-secondary btn-sm" disabled={busy || disabled}
          onClick={() => void handleAdd()}
        >
          הוסף שיעור ל<StudentName id={studentId} names={studentNames} />
        </button>
      </span>
      {rowMessage && (
        <span role="alert" style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ color: 'var(--color-danger)', fontSize: 13 }}>{rowMessage}</span>
          {pendingConfirm && (
            <button
              type="button" className="btn btn-secondary btn-sm" disabled={busy || disabled}
              onClick={pendingConfirm}
            >
              לבצע בכל זאת
            </button>
          )}
        </span>
      )}
    </span>
  )
}

function extensionHintText(hint: ExtensionHint, studentNames: Record<string, string>): string {
  const names = hint.newly_scheduled.map((id) => studentLabel(id, studentNames[id])).join(', ')
  if (hint.kind === 'lesson_type_switch' && hint.student_id !== null) {
    return `שיעור וחצי במקום שיעור כפול ל${studentLabel(hint.student_id, studentNames[hint.student_id])} ` +
      `השבוע יכניס גם את ${names}.`
  }
  if (hint.day === null || hint.earliest_start === null || hint.latest_end === null) return ''
  return hint.kind === 'later_end'
    ? `הארכת יום ${DAY_LABELS[hint.day]} עד ${minutesToTimeInput(hint.latest_end)} תכניס לסידור גם את ${names}.`
    : `הקדמת תחילת יום ${DAY_LABELS[hint.day]} ל-${minutesToTimeInput(hint.earliest_start)} תכניס לסידור גם את ${names}.`
}

// "החזר" (SPEC §2/§7/§8, added 2026-12-16): undoes a Requests-screen "הסר" -- re-fetches the
// whole review afterwards (not just the one student), since un-removing can also bring the
// student back as a new unscheduled failure or change the outdated flag.
function UndoRemovedButton({
  studentId,
  onChanged,
}: {
  studentId: string
  onChanged: (review: ReviewData) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleUndo() {
    setBusy(true)
    setError('')
    const result = await setRemoved(studentId, false)
    if (isError(result)) {
      setError(result.error)
      setBusy(false)
      return
    }
    const refreshed = await getReview()
    if (!isError(refreshed)) onChanged(refreshed)
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <button type="button" className="btn btn-secondary btn-sm" disabled={busy} onClick={() => void handleUndo()}>
        החזר
      </button>
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </span>
  )
}

/** "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16): locks or unlocks every lesson on `day` at
 * once, the same H4 flag the per-lesson lock button already uses -- held exactly through the
 * next "שבץ מחדש" (resolve_partial), which only fills the still-unlocked days. Also saved to
 * disk, so it survives a later restart or a newer export re-uploaded for this same week. */
function LockDayButton({
  day, locked, disabled, onChanged,
}: {
  day: number
  locked: boolean
  disabled: boolean
  onChanged: (review: ReviewData) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function toggle() {
    setBusy(true)
    setError('')
    const result = await lockDay(day, !locked)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChanged(result)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <button
        type="button"
        className={locked ? 'btn btn-secondary btn-sm' : 'btn btn-primary btn-sm'}
        disabled={disabled || busy}
        onClick={() => void toggle()}
      >
        {locked ? <UnlockIcon size={14} /> : <LockIcon size={14} />}
        {locked ? 'בטל נעילה' : 'נעל יום'}
      </button>
      {locked && (
        <span style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>יום נעול</span>
      )}
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 12 }}>{error}</span>}
    </span>
  )
}

/** "התחל שבוע חדש" (SPEC §2/§8, added 2026-12-16): forgets every locked day and "נשלח" mark for
 * this week, for when the instructor wants to abandon a half-finished week rather than continue
 * it -- confirmed here, client-side, same pattern as the Requests screen's own "הסר" button. */
function StartNewWeekButton({
  disabled, onChanged,
}: {
  disabled: boolean
  onChanged: (review: ReviewData) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleClick() {
    if (!window.confirm('לשכוח את כל הימים הנעולים ואת סימוני "נשלח" לשבוע הזה?')) return
    setBusy(true)
    setError('')
    const result = await clearWeekLock()
    if (isError(result)) {
      setError(result.error)
    } else if ('lessons' in result) {
      onChanged(result)
    } else {
      const refreshed = await getReview()
      if (!isError(refreshed)) onChanged(refreshed)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <button type="button" className="btn btn-secondary btn-sm" disabled={disabled || busy} onClick={() => void handleClick()}>
        התחל שבוע חדש
      </button>
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 12 }}>{error}</span>}
    </span>
  )
}

function ReviewScreen({ studentNames, students, onContinue }: ReviewScreenProps) {
  const studentsById: Record<string, StudentRequest> = Object.fromEntries(
    students.map((s) => [s.id, s]),
  )
  const [review, setReview] = useState<ReviewData | null>(null)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [resolving, setResolving] = useState(false)
  const [resolveStatus, setResolveStatus] = useState<SolveStatus | null>(null)
  const [resolveNotice, setResolveNotice] = useState('')
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState('')
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null)
  // Working days first in the day selector (SPEC §8, added 2026-12-13) -- every day 0-5, the
  // ones this run actually works ordered first (as confirmed on the Working Hours step), the
  // rest after. Starts as every day in its plain order and narrows once working hours load, so
  // the add-lesson form is still usable even if that fetch is slow or fails.
  const [dayOrder, setDayOrder] = useState<number[]>(DAY_LABELS.map((_, d) => d))
  const anyActionRunning = resolving || exporting

  useEffect(() => {
    getReview()
      .then((result) => {
        if (isError(result)) {
          setLoadError(result.error)
        } else {
          setReview(result)
        }
      })
      .catch(() => setLoadError('תקלת תקשורת עם השרת'))
    getWorkingHours().then((result) => {
      if (isError(result)) return
      const workingDays = Object.keys(result.working_hours).map(Number).sort((a, b) => a - b)
      const restOfWeek = DAY_LABELS.map((_, d) => d).filter((d) => !workingDays.includes(d))
      setDayOrder([...workingDays, ...restOfWeek])
    })
  }, [])

  // "What if" hints keep computing in the background after the real solve is already shown
  // (SPEC §9, added 2026-12-13) -- poll while still "computing" so a hint appears as soon as its
  // own trial finishes, instead of only on the next unrelated refresh.
  useEffect(() => {
    if (review?.extension_hints_status !== 'computing') return undefined
    const timer = setInterval(() => {
      getReview().then((result) => {
        if (!isError(result)) setReview(result)
      })
    }, 1500)
    return () => clearInterval(timer)
  }, [review?.extension_hints_status])

  async function handleResolve() {
    if (anyActionRunning) return // no double-click: a run is already in flight
    setResolving(true)
    setActionError('')
    setResolveNotice('')
    setResolveStatus(null)
    try {
      const started = await resolvePartial()
      if (isError(started)) {
        setActionError(started.error)
        return
      }
      let status = started
      setResolveStatus(status)
      while (status.status === 'running') {
        await new Promise((resolve) => setTimeout(resolve, 500))
        status = await getSolveStatus()
        setResolveStatus(status)
      }
      if (status.status === 'done') {
        const result = await getReview()
        if (isError(result)) {
          setActionError(result.error)
        } else {
          setReview(result)
          setResolveNotice(
            result.auto_unlocked_students.length > 0
              ? `השיבוץ מחדש הסתיים. שיעורים נעולים נפתחו אוטומטית: ${result.auto_unlocked_students
                  .map((id) => studentLabel(id, studentNames[id]))
                  .join(', ')}`
              : 'השיבוץ מחדש הסתיים בהצלחה.',
          )
        }
      } else if (status.status === 'timeout') {
        setActionError('השיבוץ מחדש נמשך זמן רב מהצפוי ונעצר. השיבוץ הקודם נשאר בתוקף.')
      } else {
        setActionError(
          status.error ? solveErrorMessage(status.error) : 'תקלה בשיבוץ מחדש. השיבוץ הקודם נשאר בתוקף.',
        )
      }
    } catch {
      setActionError('תקלת תקשורת עם השרת')
    } finally {
      setResolving(false)
      setResolveStatus(null)
    }
  }

  async function handleApplyExtensionHint(index: number) {
    if (anyActionRunning) return
    setResolving(true)
    setActionError('')
    setResolveNotice('')
    setResolveStatus(null)
    try {
      const started = await applyExtensionHint(index)
      if (isError(started)) {
        setActionError(started.error)
        return
      }
      let status = started
      setResolveStatus(status)
      while (status.status === 'running') {
        await new Promise((resolve) => setTimeout(resolve, 500))
        status = await getSolveStatus()
        setResolveStatus(status)
      }
      if (status.status === 'done') {
        const result = await getReview()
        if (isError(result)) {
          setActionError(result.error)
        } else {
          setReview(result)
          setResolveNotice('השינוי הוחל והשיבוץ מחדש הסתיים בהצלחה.')
        }
      } else if (status.status === 'timeout') {
        setActionError('השיבוץ מחדש נמשך זמן רב מהצפוי ונעצר. השיבוץ הקודם נשאר בתוקף.')
      } else {
        setActionError(
          status.error ? solveErrorMessage(status.error) : 'תקלה בשיבוץ מחדש. השיבוץ הקודם נשאר בתוקף.',
        )
      }
    } catch {
      setActionError('תקלת תקשורת עם השרת')
    } finally {
      setResolving(false)
      setResolveStatus(null)
    }
  }

  async function handleExport() {
    if (anyActionRunning) return
    setExporting(true)
    setExportError('')
    try {
      const [exported, hours] = await Promise.all([exportWorkbook(), getWorkingHours()])
      if ('error' in exported) {
        setExportError(exported.error)
        return
      }
      const weekStart = isError(hours) ? '' : hours.week_start
      const url = URL.createObjectURL(exported.blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `לוח-זמנים-${weekStart || 'שבועי'}.xlsx`
      document.body.appendChild(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(url)
    } catch {
      setExportError('תקלת תקשורת עם השרת')
    } finally {
      setExporting(false)
    }
  }

  if (loadError) {
    return <p role="alert">לא ניתן לטעון את השיבוץ: {loadError}</p>
  }
  if (review === null) {
    return <p role="status">טוען שיבוץ…</p>
  }

  const indexed: IndexedLesson[] = review.lessons.map((lesson, index) => ({ lesson, index }))
  const byDay = new Map<number, IndexedLesson[]>()
  for (const entry of indexed) {
    const list = byDay.get(entry.lesson.day) ?? []
    list.push(entry)
    byDay.set(entry.lesson.day, list)
  }
  for (const list of byDay.values()) {
    list.sort((a, b) => a.lesson.start - b.lesson.start)
  }

  // Driving-test blocks merged into their own day's rows in chronological order (moved out of
  // a separate section, 2026-11-30) -- `start`/`end` is the test's own block, not any one
  // lesson's, so it sorts and gaps correctly alongside ordinary lessons.
  type DayRow =
    | { kind: 'lesson'; entry: IndexedLesson; start: number; end: number }
    | { kind: 'test'; test: DrivingTest; start: number; end: number }
  const dayRows = new Map<number, DayRow[]>()
  for (const [day, entries] of byDay) {
    dayRows.set(day, entries.map((entry) => (
      { kind: 'lesson', entry, start: entry.lesson.start, end: entry.lesson.end } as DayRow
    )))
  }
  for (const test of review.driving_tests) {
    const list = dayRows.get(test.day) ?? []
    list.push({ kind: 'test', test, start: test.block_start, end: test.block_end })
    dayRows.set(test.day, list)
  }
  for (const list of dayRows.values()) {
    list.sort((a, b) => a.start - b.start)
  }

  // SPEC §6.x: a driving-test student with no regular lessons isn't a scheduling failure --
  // named in the tests section instead, never counted here (SPEC §6.6's banner included).
  // SPEC §7/§8 (added 2026-12-13, instructor report): MANUALLY_REMOVED (every window turned
  // off on the Requests screen) is an intentional exclusion, not a failure -- shown in its own
  // collapsed group below instead, never counted in the banner or this list.
  // "חובה לשבץ" (SPEC §6.2) failures surface first -- the forced student the instructor most
  // needs to notice and act on, not buried in an alphabetical/solve-order list.
  const failures = [...review.unscheduled]
    .filter((item) => item.reason !== 'HAS_TEST' && item.reason !== 'MANUALLY_REMOVED')
    .sort((a, b) => Number(b.must_schedule) - Number(a.must_schedule))
  const manuallyRemoved = review.unscheduled.filter((item) => item.reason === 'MANUALLY_REMOVED')
  // Grouped by reason (SPEC §7/§8, added 2026-12-13), cascade order preserved since `failures`
  // is already in solve order -- must-schedule students stay first within their own group too,
  // since they were already sorted first above.
  const failureGroups: { reason: string; items: UnscheduledItem[] }[] = []
  for (const item of failures) {
    const group = failureGroups.find((g) => g.reason === item.reason)
    if (group) group.items.push(item)
    else failureGroups.push({ reason: item.reason, items: [item] })
  }

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap' }}>
        <div>
          <h2 style={{ fontSize: 22, fontWeight: 700 }}>סידור השיעורים</h2>
          <p style={{ color: 'var(--color-text-muted)', marginTop: 4 }}>
            {review.partial && 'תוצאה חלקית (השיבוץ עדיין רץ) · '}
            {review.scheduled_count} תלמידים משובצים · {review.lessons.length} שיעורים השבוע
          </p>
        </div>
        <div style={{ display: 'flex', gap: 10 }}>
          <button type="button" className="btn btn-primary" disabled={anyActionRunning} onClick={() => void handleExport()}>
            {exporting ? 'מייצא…' : 'ייצוא ללוח זמנים'}
          </button>
          <button type="button" className="btn btn-secondary" onClick={onContinue}>
            המשך להודעות
          </button>
        </div>
      </div>

      {resolving && (
        <div className="banner banner-info" role="status">
          <ClockIcon />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, flex: 1 }}>
            <strong>משבץ מחדש… זה יכול לקחת כמה דקות. אפשר להשאיר את הדף הזה פתוח ברקע.</strong>
            <ProgressBar
              elapsedSeconds={resolveStatus?.elapsed_seconds ?? null}
              ceilingSeconds={resolveStatus?.ceiling_seconds ?? 1}
            />
            {resolveStatus?.elapsed_seconds != null && (
              <span style={{ fontSize: 13 }}>{resolveStatus.elapsed_seconds.toFixed(0)} שניות</span>
            )}
          </div>
        </div>
      )}

      {resolveNotice && (
        <p role="status" className="banner banner-success">
          <CheckIcon />
          {resolveNotice}
        </p>
      )}

      {actionError && <p role="alert" className="banner banner-danger">{actionError}</p>}
      {exportError && <p role="alert" className="banner banner-danger">לא ניתן לייצא: {exportError}</p>}

      {review.break_suggestion_undo_available && (
        <div
          role="status" className="banner banner-info"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}
        >
          <span>השיעור שהוסר כדי לקבץ את היום נשמר -- אפשר להחזיר אותו.</span>
          <button
            type="button" className="btn btn-secondary btn-sm" disabled={anyActionRunning}
            onClick={() => void (async () => {
              setActionError('')
              const result = await undoBreakSuggestion()
              if (isError(result)) setActionError(result.error)
              else setReview(result)
            })()}
          >
            בטל הסרה
          </button>
        </div>
      )}

      {review.auto_unlocked_students.length > 0 && (
        <p role="alert" className="banner banner-warning">
          <WarningIcon />
          שיעורים נעולים נפתחו אוטומטית כי הם לא מתאימים לשעות העבודה הנוכחיות:{' '}
          {review.auto_unlocked_students
            .map((id) => studentLabel(id, studentNames[id]))
            .join(', ')}
        </p>
      )}

      {review.missing_travel_pairs > 0 && (
        <p role="alert" className="banner banner-warning">
          <WarningIcon />
          זמן נסיעה לא ידוע עבור {review.missing_travel_pairs} צירופי מוצא-יעד -- ייתכן שחלק
          מהשיבוצים שסומנו כ"אין מקום פנוי" הם בעצם חוסר במידע, לא חוסר מקום אמיתי.
        </p>
      )}

      {review.extension_hints_status === 'computing' && (
        <p role="status" style={{ display: 'flex', alignItems: 'center', gap: 8, margin: 0, color: 'var(--color-text-muted)' }}>
          <ClockIcon />
          מחפש הצעות לשיפור...
        </p>
      )}

      {review.extension_hints.map((hint, index) => (
        <div
          key={index} role="status" className="banner banner-info"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}
        >
          <span>{extensionHintText(hint, studentNames)}</span>
          <button
            type="button" className="btn btn-secondary btn-sm" disabled={anyActionRunning}
            onClick={() => void handleApplyExtensionHint(index)}
          >
            החל ושבץ מחדש
          </button>
        </div>
      ))}

      {review.outdated && (
        <div className="banner banner-warning">
          <WarningIcon />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <strong>השיבוץ המוצג כבר לא תואם את הנתונים העדכניים (נעשה שינוי מאז הריצה האחרונה).</strong>
            <div>
              <button type="button" className="btn btn-primary btn-sm" disabled={anyActionRunning} onClick={() => void handleResolve()}>
                {resolving ? 'משבץ מחדש…' : 'שבץ מחדש'}
              </button>
            </div>
          </div>
        </div>
      )}

      {!review.outdated && (
        <div className="banner banner-success">
          <CheckIcon />
          <div>
            <strong>השיבוץ תקין.</strong>
            {review.possibly_nonreproducible && (
              <span> החיפוש נעצר מוקדם -- ריצה חוזרת על אותם נתונים עשויה לתת תוצאה מעט שונה.</span>
            )}
          </div>
        </div>
      )}

      {failures.length > 0 && (
        <div
          className="banner banner-danger"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <WarningIcon />
            <strong>{failures.length} תלמידים ללא שיעור השבוע</strong>
          </span>
          <a href="#unscheduled-list">לרשימה המלאה ↓</a>
        </div>
      )}

      {review.internal_test_failures.length > 0 && (
        <div className="banner banner-danger">
          <WarningIcon />
          <div>
            <strong>לא ניתן היה לשבץ את הטסט הפנימי: </strong>
            {review.internal_test_failures
              .map((item) => `${studentLabel(item.student_id, item.student_name)} (${item.reason})`)
              .join(', ')}
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
        <button type="button" className="btn btn-secondary" disabled={anyActionRunning} onClick={() => void handleResolve()}>
          {resolving ? 'משבץ מחדש…' : 'שבץ מחדש (שומר על שיעורים נעולים)'}
        </button>
        {review.locked_days.length > 0 && (
          <StartNewWeekButton disabled={anyActionRunning} onChanged={setReview} />
        )}
      </div>

      <section className="card">
        <h3 style={{ fontSize: 16, fontWeight: 700, margin: '0 0 10px' }}>סך הכל השבוע</h3>
        <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', fontSize: 14 }}>
          <span>הוראה: {review.week_metrics.total_teaching_minutes} דק&apos;</span>
          <span>המתנה: {review.week_metrics.total_idle_minutes} דק&apos;</span>
          <span>נסיעה לבד: {review.week_metrics.total_solo_drive_minutes} דק&apos;</span>
        </div>
      </section>

      {[...dayRows.entries()]
        .sort(([a], [b]) => a - b)
        .map(([day, entries]) => {
          const dayMetrics = review.week_metrics.days.find((d) => d.day === day)
          return (
          <section key={day} className="card" style={{ padding: 0, overflow: 'hidden' }}>
            <div style={{ padding: '16px 18px 0', display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
              <span style={{ display: 'inline-flex', alignItems: 'baseline', gap: 10 }}>
                <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0 }}>יום {DAY_LABELS[day]}</h3>
                <LockDayButton
                  day={day} locked={review.locked_days.includes(day)}
                  disabled={anyActionRunning} onChanged={setReview}
                />
              </span>
              {dayMetrics && (
                <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
                  <TimeRange start={dayMetrics.first_start} end={dayMetrics.last_end} />
                  {' · '}הוראה: {dayMetrics.teaching_minutes} דק&apos;
                  {' · '}המתנה: {dayMetrics.idle_minutes} דק&apos;
                  {' · '}נסיעה לבד: {dayMetrics.solo_drive_minutes} דק&apos;
                  {dayMetrics.teaching_share !== null && (
                    <>{' · '}{Math.round(dayMetrics.teaching_share * 100)}% מהיום בהוראה</>
                  )}
                </span>
              )}
            </div>
            {review.break_suggestions
              .filter((suggestion) => suggestion.day === day)
              .map((suggestion) => (
                <BreakSuggestionBanner
                  key={suggestion.lesson_index} suggestion={suggestion}
                  disabled={anyActionRunning} onChanged={setReview} onError={setActionError}
                />
              ))}
            <table
              className="app-table"
              style={{
                marginTop: 8,
                opacity: resolving ? 0.5 : 1,
                transition: 'opacity 0.2s ease',
              }}
            >
              <thead>
                <tr>
                  <th>תלמיד/ה</th>
                  <th>שעות</th>
                  <th>סוג שיעור</th>
                  <th>איסוף ← הורדה</th>
                  <th>חיבור</th>
                  <th>הסעת התלמיד הקודם (דק&apos;)</th>
                  <th>נסיעה לבד לפני האיסוף (דק&apos;)</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {entries.map((row, position) => {
                  const key = row.kind === 'lesson' ? row.entry.index : `test-${row.test.index}`
                  const nextGap = position < entries.length - 1
                    ? entries[position + 1].start - row.end
                    : 0
                  return (
                    <Fragment key={key}>
                      {row.kind === 'lesson' ? (
                        <LessonRow
                          entry={row.entry}
                          allLessons={indexed}
                          studentNames={studentNames}
                          studentsById={studentsById}
                          selected={selectedIndex === row.entry.index}
                          disabled={resolving}
                          onSelect={() => setSelectedIndex((current) => (
                            current === row.entry.index ? null : row.entry.index
                          ))}
                          onChanged={setReview}
                        />
                      ) : (
                        <TestBlockRow test={row.test} />
                      )}
                      {nextGap > 0 && <IdleGapRow key={`gap-${key}`} minutes={nextGap} />}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </section>
          )
        })}

      {(failures.length > 0 || manuallyRemoved.length > 0 || review.removed_students.length > 0) && (
        <section id="unscheduled-list" className="card" style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
          <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0 }}>תלמידים ללא שיעור ({failures.length})</h3>
          {failureGroups.map((group) => (
            <div key={group.reason} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <h4 style={{ fontSize: 14, fontWeight: 700, margin: 0 }}>
                {groupLabel(group.reason)} ({group.items.length})
              </h4>
              <table className="app-table">
                <thead>
                  <tr>
                    <th>תלמיד/ה</th>
                    <th>פירוט</th>
                    <th>הוספת שיעור</th>
                  </tr>
                </thead>
                <tbody>
                  {group.items.map((item) => (
                    <tr
                      key={item.student_id}
                      style={item.must_schedule ? { background: 'var(--color-danger-tint)' } : undefined}
                    >
                      <td>
                        {item.must_schedule && (
                          <strong style={{ color: 'var(--color-danger)' }}>⚠ חובה לשבץ -- </strong>
                        )}
                        <StudentName id={item.student_id} names={studentNames} />
                      </td>
                      <td>{item.detail || '--'}</td>
                      <td>
                        <AddLessonForm
                          studentId={item.student_id}
                          student={studentsById[item.student_id]}
                          studentNames={studentNames}
                          dayOrder={dayOrder}
                          disabled={resolving}
                          onChanged={setReview}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ))}
          {manuallyRemoved.length > 0 && (
            <details>
              <summary style={{ cursor: 'pointer', fontWeight: 700, fontSize: 14 }}>
                {groupLabel('MANUALLY_REMOVED')} ({manuallyRemoved.length})
              </summary>
              <ul style={{ margin: '8px 0 0', paddingInlineStart: 20 }}>
                {manuallyRemoved.map((item) => (
                  <li key={item.student_id}>
                    <StudentName id={item.student_id} names={studentNames} />
                  </li>
                ))}
              </ul>
            </details>
          )}
          {review.removed_students.length > 0 && (
            <details>
              <summary style={{ cursor: 'pointer', fontWeight: 700, fontSize: 14 }}>
                הוסרו ידנית ({review.removed_students.length})
              </summary>
              <ul style={{ margin: '8px 0 0', paddingInlineStart: 20, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 6 }}>
                {review.removed_students.map((student) => (
                  <li key={student.id} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                    <StudentName id={student.id} names={studentNames} />
                    <UndoRemovedButton studentId={student.id} onChanged={setReview} />
                  </li>
                ))}
              </ul>
            </details>
          )}
        </section>
      )}
    </section>
  )
}

export default ReviewScreen
