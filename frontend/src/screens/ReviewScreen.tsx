import { useEffect, useState } from 'react'
import {
  addLesson,
  changeLessonType,
  deleteLesson,
  exportWorkbook,
  getReview,
  getWorkingHours,
  isError,
  lockLesson,
  moveLesson,
  resolvePartial,
  swapLessons,
  type ReviewData,
  type ReviewLesson,
} from '../api'
import { DAY_LABELS, LESSON_TYPE_LABELS, PLACE_LABELS, minutesToTimeInput, timeInputToMinutes } from '../labels'
import { reasonLabel } from '../reasonLabels'
import StudentName from '../StudentName'
import TimeRange from '../TimeRange'

interface ReviewScreenProps {
  studentNames: Record<string, string>
}

const LESSON_TYPES = Object.keys(LESSON_TYPE_LABELS)
const PLACES = Object.keys(PLACE_LABELS)

interface IndexedLesson {
  lesson: ReviewLesson
  index: number
}

function LessonRow({
  entry,
  allLessons,
  studentNames,
  onChanged,
  onError,
}: {
  entry: IndexedLesson
  allLessons: IndexedLesson[]
  studentNames: Record<string, string>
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

  const otherLessons = allLessons.filter((other) => other.index !== index)

  return (
    <tr>
      <td>
        <StudentName id={lesson.student_id} names={studentNames} />
      </td>
      <td>
        <TimeRange start={lesson.start} end={lesson.end} />
      </td>
      <td>
        <select
          value={lesson.lesson_type}
          disabled={busy}
          onChange={(event) => void run(() => changeLessonType(index, event.target.value))}
        >
          {LESSON_TYPES.map((t) => (
            <option key={t} value={t}>
              {LESSON_TYPE_LABELS[t]}
            </option>
          ))}
        </select>
      </td>
      <td>
        {PLACE_LABELS[lesson.pickup] ?? lesson.pickup} ← {PLACE_LABELS[lesson.drop] ?? lesson.drop}
      </td>
      <td>{lesson.chained ? 'מחובר' : 'נפרד'}</td>
      <td>
        <button
          disabled={busy}
          onClick={() => void run(() => lockLesson(index, !lesson.locked))}
        >
          {lesson.locked ? 'שחרר נעילה' : 'נעל'}
        </button>
      </td>
      <td>
        <select value={moveDay} onChange={(event) => setMoveDay(Number(event.target.value))}>
          {DAY_LABELS.map((label, day) => (
            <option key={day} value={day}>
              {label}
            </option>
          ))}
        </select>
        <input
          type="time"
          value={moveStart}
          onChange={(event) => setMoveStart(event.target.value)}
        />
        <button
          disabled={busy}
          onClick={() => void run(() => moveLesson(index, moveDay, timeInputToMinutes(moveStart)))}
        >
          הזז
        </button>
      </td>
      <td>
        <select value={swapWith} onChange={(event) => setSwapWith(event.target.value)}>
          <option value="">-- החלף עם --</option>
          {otherLessons.map((other) => (
            <option key={other.index} value={other.index}>
              {studentNames[other.lesson.student_id] ?? other.lesson.student_id}
            </option>
          ))}
        </select>
        <button
          disabled={busy || swapWith === ''}
          onClick={() => void run(() => swapLessons(index, Number(swapWith)))}
        >
          החלף
        </button>
      </td>
      <td>
        <button disabled={busy} onClick={() => void run(() => deleteLesson(index))}>
          מחק
        </button>
      </td>
    </tr>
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
    <span>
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
      <input type="time" value={start} onChange={(event) => setStart(event.target.value)} />
      <select value={pickup} onChange={(event) => setPickup(event.target.value)}>
        {PLACES.map((p) => (
          <option key={p} value={p}>
            {PLACE_LABELS[p]}
          </option>
        ))}
      </select>
      <button disabled={busy} onClick={() => void handleAdd()}>
        הוסף שיעור ל-<StudentName id={studentId} names={studentNames} />
      </button>
    </span>
  )
}

function ReviewScreen({ studentNames }: ReviewScreenProps) {
  const [review, setReview] = useState<ReviewData | null>(null)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [resolving, setResolving] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState('')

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

  return (
    <section>
      <h2>סידור השיעורים</h2>
      <p>
        {review.partial && 'תוצאה חלקית (השיבוץ עדיין רץ) · '}
        {review.scheduled_count} שיעורים משובצים, {review.unscheduled_count} לא משובצים · סטטוס:{' '}
        {review.status === 'OPTIMAL' ? 'אופטימלי' : 'חלקי'}
      </p>
      {actionError && <p role="alert">{actionError}</p>}
      {exportError && <p role="alert">לא ניתן לייצא: {exportError}</p>}

      <button onClick={() => void handleResolve()} disabled={resolving}>
        שבץ מחדש (שומר על שיעורים נעולים)
      </button>
      <button onClick={() => void handleExport()} disabled={exporting}>
        {exporting ? 'מייצא…' : 'ייצוא ללוח זמנים'}
      </button>

      {[...byDay.entries()]
        .sort(([a], [b]) => a - b)
        .map(([day, entries]) => (
          <div key={day}>
            <h3>יום {DAY_LABELS[day]}</h3>
            <table>
              <thead>
                <tr>
                  <th>תלמיד</th>
                  <th>שעות</th>
                  <th>סוג</th>
                  <th>איסוף ← הורדה</th>
                  <th>חיבור</th>
                  <th>נעילה</th>
                  <th>הזזה</th>
                  <th>החלפה</th>
                  <th>מחיקה</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <LessonRow
                    key={entry.index}
                    entry={entry}
                    allLessons={indexed}
                    studentNames={studentNames}
                    onChanged={setReview}
                    onError={setActionError}
                  />
                ))}
              </tbody>
            </table>
          </div>
        ))}

      {review.unscheduled.length > 0 && (
        <section>
          <h3>תלמידים ללא שיעור ({review.unscheduled.length})</h3>
          <ul>
            {review.unscheduled.map((item) => (
              <li key={item.student_id}>
                <StudentName id={item.student_id} names={studentNames} /> --{' '}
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
