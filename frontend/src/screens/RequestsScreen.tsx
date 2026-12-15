import { useState } from 'react'
import {
  deleteLesson,
  isError,
  setLessonTypeMode,
  setMaxSessionsPerWeek,
  setMustSchedule,
  setRemoved,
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
  STANDARD_ONLY: 'רק שיעור וחצי',
  TRANSITIONING: 'מעבר לכפול',
  DOUBLE_ONLY: 'רק שיעור כפול',
}

interface RequestsScreenProps {
  requests: RequestsList
  onChange: (updated: StudentRequest) => void
  onContinue: () => void
  onBack: () => void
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
    <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 4 }}>
      {student.windows.map((window) => (
        <li key={window.index}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
            <input
              type="checkbox"
              checked={window.enabled}
              onChange={(event) => void handleToggle(window.index, event.target.checked)}
            />
            {DAY_LABELS[window.day]} <TimeRange start={window.start} end={window.end} /> (
            {window.places.map((p) => PLACE_LABELS[p] ?? p).join(', ')})
          </label>
        </li>
      ))}
      {error && <p role="alert" className="banner banner-danger">{error}</p>}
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
    <span style={{ display: 'inline-flex', flexDirection: 'column', gap: 4 }}>
      <span style={{ display: 'inline-flex', gap: 4 }}>
        {Object.entries(LESSON_TYPE_MODE_LABELS).map(([mode, label]) => (
          <button
            key={mode}
            type="button"
            disabled={busy}
            aria-pressed={student.lesson_type_mode === mode}
            className={`btn btn-sm ${
              student.lesson_type_mode === mode ? 'lesson-type-mode-active' : 'btn-secondary'
            }`}
            onClick={() => void handleChange(mode as LessonTypeMode)}
          >
            {label}
          </button>
        ))}
      </span>
      {!student.lesson_type_confirmed && (
        <span style={{ fontSize: 12, color: 'var(--color-warning)' }}>
          לא אושר -- נקבע כברירת מחדל, יש לאשר
        </span>
      )}
      {student.lesson_type_mode === 'TRANSITIONING' && student.max_sessions_per_week === 1 && (
        <span style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>
          עם מקסימום מפגש אחד, התלמיד/ה יקבל/תקבל שיעור וחצי אחד בלבד
        </span>
      )}
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </span>
  )
}

function MustScheduleToggle({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function handleToggle(checked: boolean) {
    setBusy(true)
    setError('')
    const result = await setMustSchedule(student.id, checked)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChange(result)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
      <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontWeight: 400 }}>
        <input
          type="checkbox"
          disabled={busy}
          checked={student.must_schedule}
          onChange={(event) => void handleToggle(event.target.checked)}
        />
        חובה לשבץ
      </label>
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </span>
  )
}

// TRANSITIONING needs a real "later day" for its DOUBLE lesson (SPEC §6.3, added 2026-11-27) --
// mirrors the backend's own TRANSITIONING_MIN_SESSIONS_PER_WEEK.
const TRANSITIONING_MIN_SESSIONS_PER_WEEK = 2

function MaxSessionsInput({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [draft, setDraft] = useState(String(student.max_sessions_per_week))
  const [lastSeenValue, setLastSeenValue] = useState(student.max_sessions_per_week)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const isTransitioning = student.lesson_type_mode === 'TRANSITIONING'
  const minAllowed = isTransitioning ? TRANSITIONING_MIN_SESSIONS_PER_WEEK : 1

  // Keeps the shown value in sync when something else changes it externally (e.g. switching to
  // TRANSITIONING auto-raises it on the server) -- adjusted during render, not in an effect,
  // since this is just resetting derived display state from its source of truth (the prop).
  if (student.max_sessions_per_week !== lastSeenValue) {
    setLastSeenValue(student.max_sessions_per_week)
    setDraft(String(student.max_sessions_per_week))
  }

  async function commit() {
    const parsed = Number(draft)
    if (!Number.isInteger(parsed) || parsed < minAllowed) {
      setDraft(String(student.max_sessions_per_week))
      return
    }
    if (parsed === student.max_sessions_per_week) return
    setBusy(true)
    setError('')
    const result = await setMaxSessionsPerWeek(student.id, parsed)
    if (isError(result)) {
      setError(
        result.error === 'MAX_SESSIONS_BELOW_TRANSITIONING_MINIMUM'
          ? 'מעבר לכפול דורש מקסימום של 2 מפגשים לפחות'
          : result.error,
      )
      setDraft(String(student.max_sessions_per_week))
    } else {
      onChange(result)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', flexDirection: 'column', gap: 4 }}>
      <input
        type="number" min={minAllowed} step={1} disabled={busy} value={draft}
        style={{ width: 56 }}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={() => void commit()}
      />
      {isTransitioning && (
        <span style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>
          מעבר לכפול דורש מקסימום של 2 מפגשים לפחות
        </span>
      )}
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </span>
  )
}

// "הסר"/"החזר" (SPEC §2/§7/§8, added 2026-12-16): an explicit whole-student removal for this
// week, confirmed first, and -- if the student already has a lesson in the current (now
// outdated) schedule -- offering to delete it too and free the slot.
function RemoveToggle({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function handleRemove() {
    if (!window.confirm(`להסיר את ${student.name} מהשבוע הזה?`)) return
    setBusy(true)
    setError('')
    const result = await setRemoved(student.id, true)
    if (isError(result)) {
      setError(result.error)
      setBusy(false)
      return
    }
    if (
      result.current_lesson_index !== null
      && window.confirm('התלמיד/ה כבר משובץ/ת השבוע -- להסיר גם את השיעור הזה ולפנות את הזמן?')
    ) {
      const deleteResult = await deleteLesson(result.current_lesson_index)
      if (isError(deleteResult)) setError(deleteResult.error)
    }
    onChange(result)
    setBusy(false)
  }

  async function handleUndo() {
    setBusy(true)
    setError('')
    const result = await setRemoved(student.id, false)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChange(result)
    }
    setBusy(false)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
      {student.removed ? (
        <button
          type="button" className="btn btn-secondary btn-sm" disabled={busy}
          onClick={() => void handleUndo()}
        >
          החזר
        </button>
      ) : (
        <button
          type="button" className="btn btn-danger btn-sm" disabled={busy}
          onClick={() => void handleRemove()}
        >
          הסר
        </button>
      )}
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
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
  const needsConfirmation = !student.lesson_type_confirmed

  return (
    <>
      <tr
        className={hasRequest || needsConfirmation ? 'requests-row-highlighted' : undefined}
        style={student.removed ? { opacity: 0.55 } : undefined}
      >
        <td>
          <button type="button" className="btn btn-text btn-sm" onClick={() => setExpanded((v) => !v)} aria-expanded={expanded}>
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
        <td>
          <MustScheduleToggle student={student} onChange={onChange} />
        </td>
        <td>
          <MaxSessionsInput student={student} onChange={onChange} />
        </td>
        <td>
          <RemoveToggle student={student} onChange={onChange} />
        </td>
      </tr>
      {expanded && (
        <tr>
          <td></td>
          <td colSpan={7}>
            <WindowToggleList student={student} onChange={onChange} />
          </td>
        </tr>
      )}
    </>
  )
}

function RequestsScreen({ requests, onChange, onContinue, onBack }: RequestsScreenProps) {
  const [onlyWithRequests, setOnlyWithRequests] = useState(false)

  const students = onlyWithRequests
    ? requests.students.filter((s) => s.special_requests)
    : requests.students

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>בקשות לשיעורים</h2>
      <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
        <input
          type="checkbox"
          checked={onlyWithRequests}
          onChange={(event) => setOnlyWithRequests(event.target.checked)}
        />
        הצג רק תלמידים עם בקשה מיוחדת
      </label>
      <table className="app-table">
        <thead>
          <tr>
            <th></th>
            <th>תלמיד</th>
            <th>בקשה מיוחדת</th>
            <th>זמינות</th>
            <th>סוג שיעור</th>
            <th>חובה לשבץ</th>
            <th>מקסימום מפגשים השבוע</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {students.map((student) => (
            <StudentRow key={student.id} student={student} onChange={onChange} />
          ))}
        </tbody>
      </table>
      <div style={{ display: 'flex', gap: 10 }}>
        <button type="button" className="btn btn-primary" onClick={onContinue}>
          המשך לשעות עבודה
        </button>
        <button type="button" className="btn btn-secondary" onClick={onBack}>
          חזור
        </button>
      </div>
    </section>
  )
}

export default RequestsScreen
