import { useState } from 'react'
import {
  isError,
  setLessonTypeMode,
  toggleWindow,
  type LessonTypeMode,
  type RequestsList,
  type RequestWindow,
  type StudentRequest,
} from '../api'
import { DAY_LABELS, PLACE_LABELS } from '../labels'
import StudentName from '../StudentName'
import TimeRange from '../TimeRange'

const LESSON_TYPE_MODE_LABELS: Record<LessonTypeMode, string> = {
  AUTO: 'אוטומטי',
  STANDARD_ONLY: 'רק שיעור וחצי',
  DOUBLE_ONLY: 'רק שיעור כפול',
}

interface RequestsScreenProps {
  requests: RequestsList
  onChange: (updated: StudentRequest) => void
  onContinue: () => void
}

// One line per day that has at least one enabled window, e.g. "יום א 15:00–17:00, 18:00–19:00".
function AvailabilitySummary({ windows }: { windows: RequestWindow[] }) {
  const enabled = windows.filter((w) => w.enabled)
  if (enabled.length === 0) return <em>אין חלונות פעילים</em>

  const byDay = new Map<number, RequestWindow[]>()
  for (const w of enabled) {
    byDay.set(w.day, [...(byDay.get(w.day) ?? []), w])
  }

  return (
    <>
      {[...byDay.entries()]
        .sort(([a], [b]) => a - b)
        .map(([day, dayWindows], i) => (
          <span key={day}>
            {i > 0 && '; '}
            {DAY_LABELS[day]}{' '}
            {dayWindows.map((w, j) => (
              <span key={w.index}>
                {j > 0 && ', '}
                <TimeRange start={w.start} end={w.end} />
              </span>
            ))}
          </span>
        ))}
    </>
  )
}

function WindowToggleList({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [error, setError] = useState('')

  async function handleToggle(index: number, enabled: boolean) {
    setError('')
    const result = await toggleWindow(student.id, index, enabled)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChange(result)
    }
  }

  return (
    <ul>
      {student.windows.map((window) => (
        <li key={window.index}>
          <label>
            <input
              type="checkbox"
              checked={window.enabled}
              onChange={(event) => void handleToggle(window.index, event.target.checked)}
            />
            {' '}
            {DAY_LABELS[window.day]} <TimeRange start={window.start} end={window.end} /> (
            {window.places.map((p) => PLACE_LABELS[p] ?? p).join(', ')})
          </label>
        </li>
      ))}
      {error && <p role="alert">{error}</p>}
    </ul>
  )
}

function LessonTypeModeSelect({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function handleChange(mode: LessonTypeMode) {
    setBusy(true)
    setError('')
    const result = await setLessonTypeMode(student.id, mode)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChange(result)
    }
    setBusy(false)
  }

  return (
    <span>
      {Object.entries(LESSON_TYPE_MODE_LABELS).map(([mode, label]) => (
        <button
          key={mode}
          type="button"
          disabled={busy}
          aria-pressed={student.lesson_type_mode === mode}
          className={student.lesson_type_mode === mode ? 'lesson-type-mode-active' : undefined}
          onClick={() => void handleChange(mode as LessonTypeMode)}
        >
          {label}
        </button>
      ))}
      {error && <span role="alert">{error}</span>}
    </span>
  )
}

function StudentRow({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const hasRequest = Boolean(student.special_requests)

  return (
    <>
      <tr className={hasRequest ? 'requests-row-highlighted' : undefined}>
        <td>
          <button onClick={() => setExpanded((v) => !v)} aria-expanded={expanded}>
            {expanded ? '▾' : '▸'}
          </button>
        </td>
        <td>
          <StudentName id={student.id} names={{ [student.id]: student.name }} />
        </td>
        <td>{student.special_requests ?? ''}</td>
        <td>
          <AvailabilitySummary windows={student.windows} />
        </td>
        <td>
          <LessonTypeModeSelect student={student} onChange={onChange} />
        </td>
      </tr>
      {expanded && (
        <tr>
          <td></td>
          <td colSpan={4}>
            <WindowToggleList student={student} onChange={onChange} />
          </td>
        </tr>
      )}
    </>
  )
}

function RequestsScreen({ requests, onChange, onContinue }: RequestsScreenProps) {
  const [onlyWithRequests, setOnlyWithRequests] = useState(false)

  const students = onlyWithRequests
    ? requests.students.filter((s) => s.special_requests)
    : requests.students

  return (
    <section>
      <h2>בקשות לשיעורים</h2>
      <label>
        <input
          type="checkbox"
          checked={onlyWithRequests}
          onChange={(event) => setOnlyWithRequests(event.target.checked)}
        />
        {' '}הצג רק תלמידים עם בקשה מיוחדת
      </label>
      <table>
        <thead>
          <tr>
            <th></th>
            <th>תלמיד</th>
            <th>בקשה מיוחדת</th>
            <th>זמינות</th>
            <th>סוג שיעור</th>
          </tr>
        </thead>
        <tbody>
          {students.map((student) => (
            <StudentRow key={student.id} student={student} onChange={onChange} />
          ))}
        </tbody>
      </table>
      <button onClick={onContinue}>המשך לשעות עבודה</button>
    </section>
  )
}

export default RequestsScreen
