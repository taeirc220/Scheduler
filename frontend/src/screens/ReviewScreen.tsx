import { useState } from 'react'
import { useEffect } from 'react'
import {
  addLesson,
  changeLessonType,
  choose5050,
  chooseCompactDays,
  deleteLesson,
  exportWorkbook,
  get5050Status,
  getCompactDaysStatus,
  getReview,
  getWorkingHours,
  isError,
  lockLesson,
  moveLesson,
  resolvePartial,
  swapLessons,
  try5050,
  tryCompactDays,
  type CompactDaysComparison,
  type FiftyFiftyComparison,
  type ReviewData,
  type ReviewLesson,
  type StudentRequest,
} from '../api'
import {
  CheckIcon, ClockIcon, LinkIcon, LockIcon, MoveIcon, SwapIcon, TrashIcon, UnlockIcon,
  WarningIcon,
} from '../Icon'
import { DAY_LABELS, LESSON_TYPE_LABELS, PLACE_LABELS, minutesToTimeInput, studentLabel, timeInputToMinutes } from '../labels'
import { reasonLabel } from '../reasonLabels'
import { ruleIssueLabel } from '../ruleIssueLabels'
import StudentName from '../StudentName'
import TimeRange from '../TimeRange'

/** SPEC §6.6: formats a DOUBLE ratio as a percentage, or "אין נתון" when there were no
 * DOUBLE-eligible lessons at all to compute a ratio over (ScheduleMetrics.double_ratio is
 * null in that case, not 0 -- 0% would wrongly imply "none were DOUBLE" rather than "nothing
 * to measure"). */
function formatRatio(ratio: number | null): string {
  return ratio === null ? 'אין נתון' : `${Math.round(ratio * 100)}%`
}

const HALF_TOLERANCE = 0.05

function isCloseToHalf(ratio: number | null): boolean {
  return ratio !== null && Math.abs(ratio - 0.5) <= HALF_TOLERANCE
}

interface ReviewScreenProps {
  studentNames: Record<string, string>
  students: StudentRequest[]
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

interface IndexedLesson {
  lesson: ReviewLesson
  index: number
}

function LessonTypeBadge({ type }: { type: string }) {
  const isDouble = type === 'DOUBLE'
  return (
    <span className={`badge ${isDouble ? 'badge-double' : 'badge-muted'}`}>
      {LESSON_TYPE_LABELS[type] ?? type}
    </span>
  )
}

function ChainBadge({ chained }: { chained: boolean }) {
  return (
    <span className="badge badge-muted" style={{ gap: 4 }}>
      {chained && <LinkIcon size={12} />}
      {chained ? 'מחובר' : 'נפרד'}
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
        colSpan={6}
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

function LessonRow({
  entry,
  allLessons,
  studentNames,
  studentsById,
  selected,
  onSelect,
  onChanged,
  onError,
}: {
  entry: IndexedLesson
  allLessons: IndexedLesson[]
  studentNames: Record<string, string>
  studentsById: Record<string, StudentRequest>
  selected: boolean
  onSelect: () => void
  onChanged: (review: ReviewData) => void
  onError: (message: string) => void
}) {
  const { lesson, index } = entry
  const [busy, setBusy] = useState(false)
  const [moveDay, setMoveDay] = useState(lesson.day)
  const [moveStart, setMoveStart] = useState(minutesToTimeInput(lesson.start))
  const [swapWith, setSwapWith] = useState('')

  async function run(action: () => ReturnType<typeof getReview>) {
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

  const swappableLessons = allLessons.filter(
    (other) => other.index !== index && canSwap(entry, other, studentsById),
  )

  return (
    <>
      <tr
        className="lesson-row"
        aria-selected={selected}
        onClick={onSelect}
        style={{ cursor: 'pointer', background: selected ? 'var(--color-primary-tint)' : undefined }}
      >
        <td>
          <StudentName id={lesson.student_id} names={studentNames} showId />
          {lesson.locked && (
            <span title="שיעור נעול" style={{ marginInlineStart: 6, color: 'var(--color-text-muted)' }}>
              <LockIcon size={13} />
            </span>
          )}
        </td>
        <td><TimeRange start={lesson.start} end={lesson.end} /></td>
        <td><LessonTypeBadge type={lesson.lesson_type} /></td>
        <td>
          <span dir="rtl">{lesson.pickup_label} ← {lesson.drop_label}</span>
        </td>
        <td><ChainBadge chained={lesson.chained} /></td>
        <td style={{ color: 'var(--color-text-muted)', fontSize: 13 }}>
          {selected ? 'נבחר' : 'לבחירה'}
        </td>
      </tr>
      {selected && (
        <tr className="actions-row">
          <td colSpan={6} style={{ background: 'var(--color-primary-tint)', padding: 14 }}>
            <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', alignItems: 'flex-end' }}>
              <div>
                <span className="field-label">סוג שיעור</span>
                <select
                  value={lesson.lesson_type}
                  disabled={busy}
                  onChange={(event) => void run(() => changeLessonType(index, event.target.value))}
                >
                  {LESSON_TYPES.map((t) => (
                    <option key={t} value={t}>{LESSON_TYPE_LABELS[t]}</option>
                  ))}
                </select>
              </div>

              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={busy}
                onClick={() => void run(() => lockLesson(index, !lesson.locked))}
              >
                {lesson.locked ? <UnlockIcon size={14} /> : <LockIcon size={14} />}
                {lesson.locked ? 'שחרר נעילה' : 'נעל שיעור'}
              </button>

              <div>
                <span className="field-label">הזזה ליום ושעה</span>
                <div style={{ display: 'flex', gap: 6 }}>
                  <select value={moveDay} onChange={(event) => setMoveDay(Number(event.target.value))}>
                    {DAY_LABELS.map((label, day) => (
                      <option key={day} value={day}>{label}</option>
                    ))}
                  </select>
                  <input
                    type="time" dir="ltr" value={moveStart}
                    onChange={(event) => setMoveStart(event.target.value)}
                  />
                  <button
                    type="button" className="btn btn-secondary btn-sm" disabled={busy}
                    onClick={() => void run(() => moveLesson(index, moveDay, timeInputToMinutes(moveStart)))}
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
                    <select value={swapWith} onChange={(event) => setSwapWith(event.target.value)}>
                      <option value="">-- בחר/י --</option>
                      {swappableLessons.map((other) => (
                        <option key={other.index} value={other.index}>
                          {studentLabel(other.lesson.student_id, studentNames[other.lesson.student_id])}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button" className="btn btn-secondary btn-sm"
                      disabled={busy || swapWith === ''}
                      onClick={() => void run(() => swapLessons(index, Number(swapWith)))}
                    >
                      <SwapIcon size={14} />
                      החלף
                    </button>
                  </div>
                )}
              </div>

              <button
                type="button" className="btn btn-danger btn-sm" disabled={busy}
                onClick={() => void run(() => deleteLesson(index))}
              >
                <TrashIcon size={14} />
                מחק שיעור
              </button>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

function AddLessonForm({
  studentId,
  studentNames,
  onChanged,
  onError,
}: {
  studentId: string
  studentNames: Record<string, string>
  onChanged: (review: ReviewData) => void
  onError: (message: string) => void
}) {
  const [lessonType, setLessonType] = useState(LESSON_TYPES[0])
  const [day, setDay] = useState(0)
  const [start, setStart] = useState('08:00')
  const [pickup, setPickup] = useState(PLACES[0])
  const [busy, setBusy] = useState(false)

  async function handleAdd() {
    setBusy(true)
    onError('')
    const result = await addLesson({
      student_id: studentId, lesson_type: lessonType, day, start: timeInputToMinutes(start),
      pickup,
    })
    if (isError(result)) {
      onError(result.error)
    } else {
      onChanged(result)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
      <select value={lessonType} onChange={(event) => setLessonType(event.target.value)}>
        {LESSON_TYPES.map((t) => (
          <option key={t} value={t}>
            {LESSON_TYPE_LABELS[t]}
          </option>
        ))}
      </select>
      <select value={day} onChange={(event) => setDay(Number(event.target.value))}>
        {DAY_LABELS.map((label, d) => (
          <option key={d} value={d}>
            {label}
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
      <button type="button" className="btn btn-secondary btn-sm" disabled={busy} onClick={() => void handleAdd()}>
        הוסף שיעור ל<StudentName id={studentId} names={studentNames} showId />
      </button>
    </span>
  )
}

function ReviewScreen({ studentNames, students }: ReviewScreenProps) {
  const studentsById: Record<string, StudentRequest> = Object.fromEntries(
    students.map((s) => [s.id, s]),
  )
  const [review, setReview] = useState<ReviewData | null>(null)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [resolving, setResolving] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState('')
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null)
  const [fiftyFiftyBusy, setFiftyFiftyBusy] = useState(false)
  const [fiftyFiftyError, setFiftyFiftyError] = useState('')
  const [fiftyFiftyComparison, setFiftyFiftyComparison] = useState<FiftyFiftyComparison | null>(
    null,
  )
  const [compactDaysBusy, setCompactDaysBusy] = useState(false)
  const [compactDaysError, setCompactDaysError] = useState('')
  const [compactDaysComparison, setCompactDaysComparison] = useState<CompactDaysComparison | null>(
    null,
  )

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
  }, [])

  async function handleResolve() {
    setResolving(true)
    setActionError('')
    try {
      await resolvePartial()
      for (let i = 0; i < 300; i++) {
        const result = await getReview()
        if (isError(result)) {
          setActionError(result.error)
          break
        }
        setReview(result)
        if (!result.partial) break
        await new Promise((resolve) => setTimeout(resolve, 300))
      }
    } catch {
      setActionError('תקלת תקשורת עם השרת')
    } finally {
      setResolving(false)
    }
  }

  async function handleExport() {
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

  async function handleTry5050() {
    setFiftyFiftyBusy(true)
    setFiftyFiftyError('')
    setFiftyFiftyComparison(null)
    try {
      const started = await try5050()
      if (isError(started)) {
        setFiftyFiftyError(started.error)
        return
      }
      let status = started
      for (let i = 0; i < 300 && status.status === 'running'; i++) {
        await new Promise((resolve) => setTimeout(resolve, 300))
        status = await get5050Status()
      }
      if (status.status === 'error') {
        setFiftyFiftyError(status.error ?? 'תקלה בהרצת חלוקת חצי חצי')
      } else if (status.status === 'done' && status.comparison) {
        setFiftyFiftyComparison(status.comparison)
      }
    } catch {
      setFiftyFiftyError('תקלת תקשורת עם השרת')
    } finally {
      setFiftyFiftyBusy(false)
    }
  }

  async function handleChoose5050() {
    setFiftyFiftyBusy(true)
    setFiftyFiftyError('')
    try {
      const result = await choose5050()
      if (isError(result)) {
        setFiftyFiftyError(result.error)
        return
      }
      setReview(result)
      setFiftyFiftyComparison(null)
    } catch {
      setFiftyFiftyError('תקלת תקשורת עם השרת')
    } finally {
      setFiftyFiftyBusy(false)
    }
  }

  function handleKeepCurrent() {
    setFiftyFiftyComparison(null)
  }

  async function handleTryCompactDays() {
    setCompactDaysBusy(true)
    setCompactDaysError('')
    setCompactDaysComparison(null)
    try {
      const started = await tryCompactDays()
      if (isError(started)) {
        setCompactDaysError(started.error)
        return
      }
      let status = started
      for (let i = 0; i < 300 && status.status === 'running'; i++) {
        await new Promise((resolve) => setTimeout(resolve, 300))
        status = await getCompactDaysStatus()
      }
      if (status.status === 'error') {
        setCompactDaysError(status.error ?? 'תקלה בהרצת השוואת ימים קומפקטיים')
      } else if (status.status === 'done' && status.comparison) {
        setCompactDaysComparison(status.comparison)
      }
    } catch {
      setCompactDaysError('תקלת תקשורת עם השרת')
    } finally {
      setCompactDaysBusy(false)
    }
  }

  async function handleChooseCompactDays() {
    setCompactDaysBusy(true)
    setCompactDaysError('')
    try {
      const result = await chooseCompactDays()
      if (isError(result)) {
        setCompactDaysError(result.error)
        return
      }
      setReview(result)
      setCompactDaysComparison(null)
    } catch {
      setCompactDaysError('תקלת תקשורת עם השרת')
    } finally {
      setCompactDaysBusy(false)
    }
  }

  function handleKeepCurrentInsteadOfCompactDays() {
    setCompactDaysComparison(null)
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

  // SPEC §6.x: a driving-test student with no regular lessons isn't a scheduling failure --
  // named in the tests section instead, never counted here (SPEC §6.6's banner included).
  const failures = review.unscheduled.filter((item) => item.reason !== 'HAS_TEST')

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
        <button type="button" className="btn btn-primary" disabled={exporting} onClick={() => void handleExport()}>
          {exporting ? 'מייצא…' : 'ייצוא ללוח זמנים'}
        </button>
      </div>

      {actionError && <p role="alert" className="banner banner-danger">{actionError}</p>}
      {exportError && <p role="alert" className="banner banner-danger">לא ניתן לייצא: {exportError}</p>}
      {fiftyFiftyError && <p role="alert" className="banner banner-danger">{fiftyFiftyError}</p>}
      {compactDaysError && <p role="alert" className="banner banner-danger">{compactDaysError}</p>}

      {review.outdated && (
        <div className="banner banner-warning">
          <WarningIcon />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <strong>השיבוץ המוצג כבר לא תואם את הנתונים העדכניים (נעשה שינוי מאז הריצה האחרונה).</strong>
            <div>
              <button type="button" className="btn btn-primary btn-sm" disabled={resolving} onClick={() => void handleResolve()}>
                שבץ מחדש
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
        <div className="banner banner-danger">
          <WarningIcon />
          <div>
            <strong>{failures.length} תלמידים ללא שיעור השבוע: </strong>
            {failures
              .map((item) => `${studentLabel(item.student_id, studentNames[item.student_id])} (${reasonLabel(item.reason)})`)
              .join(', ')}
          </div>
        </div>
      )}

      <div style={{ display: 'flex', gap: 10 }}>
        <button type="button" className="btn btn-secondary" disabled={resolving} onClick={() => void handleResolve()}>
          שבץ מחדש (שומר על שיעורים נעולים)
        </button>
        <button type="button" className="btn btn-secondary" disabled={fiftyFiftyBusy} onClick={() => void handleTry5050()}>
          {fiftyFiftyBusy ? 'מריץ…' : 'נסה חלוקה של חצי חצי'}
        </button>
        <button type="button" className="btn btn-secondary" disabled={compactDaysBusy} onClick={() => void handleTryCompactDays()}>
          {compactDaysBusy ? 'מריץ…' : 'נסה ימים קומפקטיים'}
        </button>
      </div>

      {fiftyFiftyComparison && (
        <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>השוואה: שיבוץ נוכחי לעומת חצי חצי</h3>
          <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
            ההשוואה הזו וההשוואה של ימים קומפקטיים הן כל אחת לעומת השיבוץ הנוכחי בנפרד -- בחירה
            באחת מהן מחליפה את השיבוץ הנוכחי; אין אפשרות לשלב ביניהן בשלב זה.
          </p>
          <table className="app-table">
            <thead>
              <tr><th></th><th>נוכחי</th><th>חצי חצי</th></tr>
            </thead>
            <tbody>
              <tr>
                <td>תלמידים משובצים</td>
                <td>{fiftyFiftyComparison.current?.scheduled_count ?? '--'}</td>
                <td>{fiftyFiftyComparison.fifty_fifty.scheduled_count}</td>
              </tr>
              <tr>
                <td>שיעורים בסך הכל</td>
                <td>{fiftyFiftyComparison.current?.total_lessons ?? '--'}</td>
                <td>{fiftyFiftyComparison.fifty_fifty.total_lessons}</td>
              </tr>
              <tr>
                <td>דקות הוראה בסך הכל</td>
                <td>{fiftyFiftyComparison.current?.total_teaching_minutes ?? '--'}</td>
                <td>{fiftyFiftyComparison.fifty_fifty.total_teaching_minutes}</td>
              </tr>
              <tr>
                <td>יחס שיעורים כפולים</td>
                <td>{formatRatio(fiftyFiftyComparison.current?.double_ratio ?? null)}</td>
                <td>{formatRatio(fiftyFiftyComparison.fifty_fifty.double_ratio)}</td>
              </tr>
              <tr>
                <td>תלמידים ללא שיעור</td>
                <td>
                  {(fiftyFiftyComparison.current?.zero_lesson_student_ids ?? [])
                    .map((id) => studentLabel(id, studentNames[id]))
                    .join(', ') || 'אין'}
                </td>
                <td>
                  {fiftyFiftyComparison.fifty_fifty.zero_lesson_student_ids
                    .map((id) => studentLabel(id, studentNames[id]))
                    .join(', ') || 'אין'}
                </td>
              </tr>
            </tbody>
          </table>
          {!isCloseToHalf(fiftyFiftyComparison.fifty_fifty.double_ratio) && (
            <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
              לא הושגה חלוקה מדויקת של חצי חצי -- זהו היחס הקרוב ביותר שהתאפשר.
            </p>
          )}
          {fiftyFiftyComparison.fifty_fifty.repaired && (
            <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
              תלמיד/ה שהועבר/ה לשיעור כפול ונשאר/ה בלי שיעור הוחזר/ה אוטומטית לשיעור רגיל וההרצה
              חזרה פעם אחת.
            </p>
          )}
          <div style={{ display: 'flex', gap: 10 }}>
            <button type="button" className="btn btn-primary btn-sm" disabled={fiftyFiftyBusy} onClick={() => void handleChoose5050()}>
              בחר בחלוקת חצי חצי
            </button>
            <button type="button" className="btn btn-text btn-sm" disabled={fiftyFiftyBusy} onClick={handleKeepCurrent}>
              השאר את השיבוץ הנוכחי
            </button>
          </div>
        </section>
      )}

      {compactDaysComparison && (
        <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>השוואה: מקסימום שיעורים לעומת ימים קומפקטיים</h3>
          <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
            ההשוואה הזו וההשוואה של חצי חצי הן כל אחת לעומת השיבוץ הנוכחי בנפרד -- בחירה באחת
            מהן מחליפה את השיבוץ הנוכחי; אין אפשרות לשלב ביניהן בשלב זה.
          </p>
          <table className="app-table">
            <thead>
              <tr><th></th><th>מקסימום שיעורים</th><th>ימים קומפקטיים</th></tr>
            </thead>
            <tbody>
              <tr>
                <td>שיעורים בסך הכל</td>
                <td>{compactDaysComparison.max_lessons?.total_lessons ?? '--'}</td>
                <td>{compactDaysComparison.compact_days.total_lessons}</td>
              </tr>
              <tr>
                <td>דקות הוראה בסך הכל</td>
                <td>{compactDaysComparison.max_lessons?.total_teaching_minutes ?? '--'}</td>
                <td>{compactDaysComparison.compact_days.total_teaching_minutes ?? '--'}</td>
              </tr>
              <tr>
                <td>דקות נסיעה לבד</td>
                <td>{compactDaysComparison.max_lessons?.solo_drive_minutes ?? '--'}</td>
                <td>{compactDaysComparison.compact_days.solo_drive_minutes ?? '--'}</td>
              </tr>
              <tr>
                <td>דקות המתנה</td>
                <td>{compactDaysComparison.max_lessons?.idle_minutes ?? '--'}</td>
                <td>{compactDaysComparison.compact_days.idle_minutes ?? '--'}</td>
              </tr>
              <tr>
                <td>אחוז זמן בהוראה</td>
                <td>{formatRatio(compactDaysComparison.max_lessons?.teaching_share ?? null)}</td>
                <td>{formatRatio(compactDaysComparison.compact_days.teaching_share)}</td>
              </tr>
              <tr>
                <td>תלמידים ללא שיעור</td>
                <td>
                  {(compactDaysComparison.max_lessons?.zero_lesson_student_ids ?? [])
                    .map((id) => studentLabel(id, studentNames[id]))
                    .join(', ') || 'אין'}
                </td>
                <td>
                  {compactDaysComparison.compact_days.zero_lesson_student_ids
                    .map((id) => studentLabel(id, studentNames[id]))
                    .join(', ') || 'אין'}
                </td>
              </tr>
            </tbody>
          </table>
          <div style={{ display: 'flex', gap: 10 }}>
            <button type="button" className="btn btn-primary btn-sm" disabled={compactDaysBusy} onClick={() => void handleChooseCompactDays()}>
              בחר בימים קומפקטיים
            </button>
            <button type="button" className="btn btn-text btn-sm" disabled={compactDaysBusy} onClick={handleKeepCurrentInsteadOfCompactDays}>
              השאר את השיבוץ הנוכחי
            </button>
          </div>
        </section>
      )}

      <section className="card">
        <h3 style={{ fontSize: 16, fontWeight: 700, margin: '0 0 10px' }}>סך הכל השבוע</h3>
        <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', fontSize: 14 }}>
          <span>הוראה: {review.week_metrics.total_teaching_minutes} דק&apos;</span>
          <span>המתנה: {review.week_metrics.total_idle_minutes} דק&apos;</span>
          <span>נסיעה לבד: {review.week_metrics.total_solo_drive_minutes} דק&apos;</span>
        </div>
      </section>

      {review.driving_tests.length > 0 && (
        <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>טסטים השבוע</h3>
          {review.driving_tests.map((test) => (
            <div
              key={test.index}
              style={{
                border: '1.5px solid var(--color-double)', borderRadius: 'var(--radius-md)',
                padding: '12px 16px', display: 'flex', flexDirection: 'column', gap: 6,
                background: 'var(--color-double-tint)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                <span className="badge badge-double">טסט</span>
                <strong>
                  {test.student_ids.map((id) => studentLabel(id, studentNames[id])).join(', ')}
                </strong>
                <span style={{ color: 'var(--color-text-muted)' }}>
                  יום {DAY_LABELS[test.day]}, הטסט ב-{minutesToTimeInput(test.test_start)}
                </span>
              </div>
              <div style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
                חסום <TimeRange start={test.block_start} end={test.block_end} /> -- איסוף והחזרה בקניון איילון
              </div>
              {test.warnings.length > 0 && (
                <ul style={{ margin: 0, paddingInlineStart: 20 }}>
                  {test.warnings.map((warning, i) => (
                    <li key={i} style={{ fontSize: 13, color: 'var(--color-warning)' }}>
                      {ruleIssueLabel(warning.code)}
                      {warning.student_id && (
                        <> ({studentLabel(warning.student_id, studentNames[warning.student_id])})</>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ))}
        </section>
      )}

      {[...byDay.entries()]
        .sort(([a], [b]) => a - b)
        .map(([day, entries]) => {
          const dayMetrics = review.week_metrics.days.find((d) => d.day === day)
          return (
          <section key={day} className="card" style={{ padding: 0, overflow: 'hidden' }}>
            <div style={{ padding: '16px 18px 0', display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
              <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0 }}>יום {DAY_LABELS[day]}</h3>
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
            <table className="app-table" style={{ marginTop: 8 }}>
              <thead>
                <tr>
                  <th>תלמיד/ה</th>
                  <th>שעות</th>
                  <th>סוג שיעור</th>
                  <th>איסוף ← הורדה</th>
                  <th>חיבור</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry, position) => (
                  <>
                    <LessonRow
                      key={entry.index}
                      entry={entry}
                      allLessons={indexed}
                      studentNames={studentNames}
                      studentsById={studentsById}
                      selected={selectedIndex === entry.index}
                      onSelect={() => setSelectedIndex((current) => (
                        current === entry.index ? null : entry.index
                      ))}
                      onChanged={setReview}
                      onError={setActionError}
                    />
                    {position < entries.length - 1 && (() => {
                      const gap = entries[position + 1].lesson.start - entry.lesson.end
                      return gap > 0 ? <IdleGapRow key={`gap-${entry.index}`} minutes={gap} /> : null
                    })()}
                  </>
                ))}
              </tbody>
            </table>
          </section>
          )
        })}

      {failures.length > 0 && (
        <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>תלמידים ללא שיעור ({failures.length})</h3>
          <ul style={{ margin: 0, paddingInlineStart: 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
            {failures.map((item) => (
              <li key={item.student_id}>
                <StudentName id={item.student_id} names={studentNames} showId /> --{' '}
                {reasonLabel(item.reason)}
                {item.detail && ` (${item.detail})`}
                <br />
                <AddLessonForm
                  studentId={item.student_id}
                  studentNames={studentNames}
                  onChanged={setReview}
                  onError={setActionError}
                />
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  )
}

export default ReviewScreen
