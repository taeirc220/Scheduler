import { useEffect, useState } from 'react'
import {
  addDrivingTest,
  confirmDrivingTests,
  getDrivingTests,
  isError,
  removeDrivingTest,
  type DrivingTest,
  type StudentRequest,
} from '../api'
import { DAY_LABELS, minutesToTimeInput, studentLabel, timeInputToMinutes } from '../labels'
import { ruleIssueLabel } from '../ruleIssueLabels'
import TimeRange from '../TimeRange'

interface DrivingTestsScreenProps {
  students: StudentRequest[]
  onContinue: () => void
}

const NO_SECOND_STUDENT = ''

function DrivingTestsScreen({ students, onContinue }: DrivingTestsScreenProps) {
  const [tests, setTests] = useState<DrivingTest[] | null>(null)
  const [loadError, setLoadError] = useState('')
  const [day, setDay] = useState(0)
  const [testStart, setTestStart] = useState('14:00')
  const [firstStudent, setFirstStudent] = useState(students[0]?.id ?? '')
  const [secondStudent, setSecondStudent] = useState(NO_SECOND_STUDENT)
  const [addError, setAddError] = useState('')
  const [busy, setBusy] = useState(false)

  const studentNames: Record<string, string> = Object.fromEntries(
    students.map((s) => [s.id, s.name]),
  )

  useEffect(() => {
    getDrivingTests()
      .then((result) => {
        if (isError(result)) {
          setLoadError(result.error)
        } else {
          setTests(result.tests)
        }
      })
      .catch(() => setLoadError('תקלת תקשורת עם השרת'))
  }, [])

  async function handleAdd() {
    if (!firstStudent) return
    setBusy(true)
    setAddError('')
    const studentIds = secondStudent ? [firstStudent, secondStudent] : [firstStudent]
    const result = await addDrivingTest(day, timeInputToMinutes(testStart), studentIds)
    if (isError(result)) {
      setAddError(result.error)
    } else {
      setTests(result.tests)
      setSecondStudent(NO_SECOND_STUDENT)
    }
    setBusy(false)
  }

  async function handleRemove(index: number) {
    setAddError('')
    const result = await removeDrivingTest(index)
    if (isError(result)) {
      setAddError(result.error)
    } else {
      setTests(result.tests)
    }
  }

  async function handleContinue() {
    setBusy(true)
    setAddError('')
    const result = await confirmDrivingTests()
    setBusy(false)
    if (isError(result)) {
      setAddError(result.error)
    } else {
      onContinue()
    }
  }

  if (loadError) {
    return <p role="alert">לא ניתן לטעון את רשימת הטסטים: {loadError}</p>
  }
  if (tests === null) return <p role="status">טוען טסטים…</p>

  const otherStudents = students.filter((s) => s.id !== firstStudent)

  return (
    <section>
      <h2>טסטים השבוע</h2>
      <p>
        לפני תחילת האיסוף נוסע התלמיד/ה בשיעורים (40 דק&apos; לכל תלמיד/ה), אחריהם הטסט עצמו,
        ולבסוף 5 דק&apos; חזרה לקניון. המערכת מחשבת את החלון החסום ומראה אותו למטה.
      </p>

      {tests.length > 0 && (
        <ul>
          {tests.map((test) => (
            <li key={test.index}>
              יום {DAY_LABELS[test.day]}{' '}
              <TimeRange start={test.block_start} end={test.block_end} /> --{' '}
              {test.student_ids.map((id) => studentLabel(id, studentNames[id])).join(', ')}
              {' '}(טסט ב-<span dir="ltr">{minutesToTimeInput(test.test_start)}</span>)
              {test.warnings.length > 0 && (
                <ul>
                  {test.warnings.map((warning, i) => (
                    <li key={i} role="alert">
                      {ruleIssueLabel(warning.code)}
                      {warning.student_id && (
                        <> ({studentLabel(warning.student_id, studentNames[warning.student_id])})</>
                      )}
                    </li>
                  ))}
                </ul>
              )}
              <button onClick={() => void handleRemove(test.index)}>הסר</button>
            </li>
          ))}
        </ul>
      )}

      <p>
        <label>
          יום{' '}
          <select value={day} onChange={(event) => setDay(Number(event.target.value))}>
            {DAY_LABELS.map((label, d) => (
              <option key={d} value={d}>
                {label}
              </option>
            ))}
          </select>
        </label>
        {' '}
        <label>
          שעת הטסט{' '}
          <input
            type="time"
            dir="ltr"
            value={testStart}
            onChange={(event) => setTestStart(event.target.value)}
          />
        </label>
      </p>
      <p>
        <label>
          תלמיד/ה{' '}
          <select value={firstStudent} onChange={(event) => setFirstStudent(event.target.value)}>
            {students.map((s) => (
              <option key={s.id} value={s.id}>
                {studentLabel(s.id, s.name)}
              </option>
            ))}
          </select>
        </label>
        {' '}
        <label>
          תלמיד/ה שני/ה (אופציונלי){' '}
          <select
            value={secondStudent}
            onChange={(event) => setSecondStudent(event.target.value)}
          >
            <option value={NO_SECOND_STUDENT}>-- ללא --</option>
            {otherStudents.map((s) => (
              <option key={s.id} value={s.id}>
                {studentLabel(s.id, s.name)}
              </option>
            ))}
          </select>
        </label>
        {' '}
        <button disabled={busy || !firstStudent} onClick={() => void handleAdd()}>
          הוסף טסט
        </button>
      </p>
      {addError && <p role="alert">{addError}</p>}

      <button disabled={busy} onClick={() => void handleContinue()}>
        {tests.length === 0 ? 'אין טסטים השבוע' : 'אישור והמשך'}
      </button>
    </section>
  )
}

export default DrivingTestsScreen
