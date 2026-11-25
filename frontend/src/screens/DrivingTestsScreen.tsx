import { useEffect, useState } from 'react'
import {
  addDrivingTest,
  confirmDrivingTests,
  getDrivingTests,
  isError,
  removeDrivingTest,
  type DrivingTest,
  type DrivingTestStudentRef,
  type StudentRequest,
} from '../api'
import { InfoIcon, TrashIcon, WarningIcon } from '../Icon'
import { DAY_LABELS, minutesToTimeInput, studentLabel, timeInputToMinutes } from '../labels'
import { ruleIssueLabel } from '../ruleIssueLabels'
import TimeRange from '../TimeRange'

interface DrivingTestsScreenProps {
  students: StudentRequest[]
  onContinue: () => void
  onBack: () => void
}

// A roster id, or this sentinel meaning "type a free-text name instead" (SPEC §6.5, added
// 2026-11-25 -- a student who already knows their test day often never submits availability).
const FREE_TEXT_OPTION = '__free_text__'
const NO_SECOND_STUDENT = ''

function DrivingTestsScreen({ students, onContinue, onBack }: DrivingTestsScreenProps) {
  const [tests, setTests] = useState<DrivingTest[] | null>(null)
  const [loadError, setLoadError] = useState('')
  const [day, setDay] = useState(0)
  const [testStart, setTestStart] = useState('14:00')
  const [firstStudent, setFirstStudent] = useState(students[0]?.id ?? '')
  const [firstStudentName, setFirstStudentName] = useState('')
  const [secondStudent, setSecondStudent] = useState(NO_SECOND_STUDENT)
  const [secondStudentName, setSecondStudentName] = useState('')
  const [addError, setAddError] = useState('')
  const [busy, setBusy] = useState(false)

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

  function refToStudentRef(
    pickedId: string, freeTextName: string,
  ): DrivingTestStudentRef | null {
    if (pickedId === FREE_TEXT_OPTION) {
      return freeTextName.trim() ? { name: freeTextName.trim() } : null
    }
    return pickedId ? { student_id: pickedId } : null
  }

  async function handleAdd() {
    const first = refToStudentRef(firstStudent, firstStudentName)
    if (first === null) return
    const second = secondStudent ? refToStudentRef(secondStudent, secondStudentName) : null
    setBusy(true)
    setAddError('')
    const refs = second ? [first, second] : [first]
    const result = await addDrivingTest(day, timeInputToMinutes(testStart), refs)
    if (isError(result)) {
      setAddError(result.error)
    } else {
      setTests(result.tests)
      setSecondStudent(NO_SECOND_STUDENT)
      setSecondStudentName('')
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
    return <p role="alert" className="banner banner-danger">לא ניתן לטעון את רשימת הטסטים: {loadError}</p>
  }
  if (tests === null) return <p role="status">טוען טסטים…</p>

  const otherStudents = students.filter((s) => s.id !== firstStudent)

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      <div>
        <h2 style={{ fontSize: 22, fontWeight: 700 }}>טסטים השבוע</h2>
        <p style={{ color: 'var(--color-text-muted)' }}>
          לפני הטסט נוסע/ת כל תלמיד/ה בשיעור של 40 דק&apos;, בזה אחר זה, ואז 10 דק&apos; המתנה
          עד תחילת הטסט. 45 דק&apos; מתחילת הטסט ועד החזרה לקניון. המערכת מחשבת את החלון
          החסום ומראה אותו למטה. אפשר לבחור כל יום ושעה בשבוע, גם אם אף תלמיד/ה לא הציע/ה
          זמינות אז -- הטסט נקבע על ידי משרד הרישוי, לא על ידי התלמידים.
        </p>
      </div>

      {tests.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {tests.map((test) => (
            <div
              key={test.index}
              style={{
                border: '1.5px solid var(--color-double)', borderRadius: 'var(--radius-md)',
                padding: '12px 16px', display: 'flex', flexDirection: 'column', gap: 6,
                background: 'var(--color-double-tint)',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', justifyContent: 'space-between' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <span className="badge badge-double">טסט</span>
                  <strong>
                    {test.student_ids.map((id) => studentLabel(id, test.student_names[id])).join(', ')}
                  </strong>
                  <span style={{ color: 'var(--color-text-muted)' }}>
                    יום {DAY_LABELS[test.day]}, הטסט ב-{minutesToTimeInput(test.test_start)}
                  </span>
                </div>
                <button type="button" className="btn btn-danger btn-sm" onClick={() => void handleRemove(test.index)}>
                  <TrashIcon size={14} />
                  הסר
                </button>
              </div>
              <div style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
                חסום <TimeRange start={test.block_start} end={test.block_end} /> -- איסוף והחזרה בקניון איילון
              </div>
              {test.warnings.length > 0 && (
                <div className="banner banner-info" style={{ padding: '8px 12px', fontSize: 13 }}>
                  <InfoIcon size={14} />
                  <ul style={{ margin: 0, paddingInlineStart: 16 }}>
                    {test.warnings.map((warning, i) => (
                      <li key={i}>
                        {ruleIssueLabel(warning.code)}
                        {warning.student_id && (
                          <> ({studentLabel(warning.student_id, test.student_names[warning.student_id])})</>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <h3 style={{ margin: 0, fontSize: 15 }}>הוספת טסט</h3>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <div>
            <span className="field-label">יום</span>
            <select value={day} onChange={(event) => setDay(Number(event.target.value))}>
              {DAY_LABELS.map((label, d) => (
                <option key={d} value={d}>
                  {label}
                </option>
              ))}
            </select>
          </div>
          <div>
            <span className="field-label">שעת הטסט</span>
            <input
              type="time"
              dir="ltr"
              value={testStart}
              onChange={(event) => setTestStart(event.target.value)}
            />
          </div>
          <div>
            <span className="field-label">תלמיד/ה</span>
            <select value={firstStudent} onChange={(event) => setFirstStudent(event.target.value)}>
              {students.map((s) => (
                <option key={s.id} value={s.id}>
                  {studentLabel(s.id, s.name)}
                </option>
              ))}
              <option value={FREE_TEXT_OPTION}>-- תלמיד/ה שלא ברשימה (הקלדה חופשית) --</option>
            </select>
            {firstStudent === FREE_TEXT_OPTION && (
              <input
                type="text" placeholder="שם התלמיד/ה" value={firstStudentName}
                onChange={(event) => setFirstStudentName(event.target.value)}
                style={{ marginTop: 6 }}
              />
            )}
          </div>
          <div>
            <span className="field-label">תלמיד/ה שני/ה (אופציונלי)</span>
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
              <option value={FREE_TEXT_OPTION}>-- תלמיד/ה שלא ברשימה (הקלדה חופשית) --</option>
            </select>
            {secondStudent === FREE_TEXT_OPTION && (
              <input
                type="text" placeholder="שם התלמיד/ה" value={secondStudentName}
                onChange={(event) => setSecondStudentName(event.target.value)}
                style={{ marginTop: 6 }}
              />
            )}
          </div>
          <button
            type="button" className="btn btn-secondary"
            disabled={busy || refToStudentRef(firstStudent, firstStudentName) === null}
            onClick={() => void handleAdd()}
          >
            הוסף טסט
          </button>
        </div>
        {addError && (
          <p role="alert" className="banner banner-danger">
            <WarningIcon />
            {addError}
          </p>
        )}
      </div>

      <div style={{ display: 'flex', gap: 10 }}>
        <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void handleContinue()}>
          {tests.length === 0 ? 'אין טסטים השבוע -- המשך' : 'אישור והמשך'}
        </button>
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={onBack}>
          חזור
        </button>
      </div>
    </section>
  )
}

export default DrivingTestsScreen
