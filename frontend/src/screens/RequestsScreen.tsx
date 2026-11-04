import { useState } from 'react'
import { isError, setRequests, toggleWindow, type RequestsList, type StudentRequest } from '../api'
import { DAY_LABELS, LESSON_TYPE_LABELS, PLACE_LABELS, formatTime } from '../labels'
import StudentName from '../StudentName'

interface RequestsScreenProps {
  requests: RequestsList
  onChange: (updated: StudentRequest) => void
  onContinue: () => void
}

const LESSON_TYPES = Object.keys(LESSON_TYPE_LABELS)

function StudentRequestCard({
  student,
  onChange,
}: {
  student: StudentRequest
  onChange: (updated: StudentRequest) => void
}) {
  const [error, setError] = useState('')

  async function updateLessonTypes(lessonTypes: string[]) {
    setError('')
    const result = await setRequests(student.id, lessonTypes)
    if (isError(result)) {
      setError(result.error)
    } else {
      onChange(result)
    }
  }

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
    <div>
      <h4>
        <StudentName id={student.id} names={{ [student.id]: student.name }} />
      </h4>
      {student.special_requests && (
        <p>
          <em>בקשה מיוחדת: {student.special_requests}</em>
        </p>
      )}

      <div>
        <strong>מספר שיעורים וסוג:</strong>
        <ul>
          {student.lesson_types.map((type, index) => (
            <li key={index}>
              <select
                value={type}
                onChange={(event) => {
                  const updated = [...student.lesson_types]
                  updated[index] = event.target.value
                  void updateLessonTypes(updated)
                }}
              >
                {LESSON_TYPES.map((t) => (
                  <option key={t} value={t}>
                    {LESSON_TYPE_LABELS[t]}
                  </option>
                ))}
              </select>
              <button
                onClick={() => {
                  const updated = student.lesson_types.filter((_, i) => i !== index)
                  void updateLessonTypes(updated)
                }}
              >
                הסר
              </button>
            </li>
          ))}
        </ul>
        <button
          disabled={student.lesson_types.length >= 3}
          onClick={() => void updateLessonTypes([...student.lesson_types, 'STANDARD'])}
        >
          הוסף שיעור
        </button>
      </div>

      <div>
        <strong>חלונות זמינות:</strong>
        <ul>
          {student.windows.map((window) => (
            <li key={window.index}>
              <label>
                <input
                  type="checkbox"
                  checked={window.enabled}
                  onChange={(event) => void handleToggle(window.index, event.target.checked)}
                />
                יום {DAY_LABELS[window.day]} {formatTime(window.start)}–{formatTime(window.end)} (
                {window.places.map((p) => PLACE_LABELS[p] ?? p).join(', ')})
              </label>
            </li>
          ))}
        </ul>
      </div>

      {error && <p role="alert">{error}</p>}
    </div>
  )
}

function RequestsScreen({ requests, onChange, onContinue }: RequestsScreenProps) {
  return (
    <section>
      <h2>בקשות לשיעורים</h2>
      <p>עבור כל תלמיד: מספר השיעורים וסוגם, בקשות מיוחדות, והפעלה/כיבוי של חלונות זמינות.</p>
      {requests.students.map((student) => (
        <StudentRequestCard key={student.id} student={student} onChange={onChange} />
      ))}
      <button onClick={onContinue}>המשך לשעות עבודה</button>
    </section>
  )
}

export default RequestsScreen
