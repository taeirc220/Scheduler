import { useEffect, useState } from 'react'
import {
  confirmWorkingHours,
  getWorkingHours,
  isError,
  setWorkingHours,
  type WorkingHoursRange,
} from '../api'
import { DAY_LABELS, minutesToTimeInput, timeInputToMinutes } from '../labels'

interface WorkingHoursScreenProps {
  onConfirmed: () => void
}

type DayRanges = Record<number, WorkingHoursRange[]>

function toDayRanges(workingHours: Record<string, WorkingHoursRange[]>): DayRanges {
  const result: DayRanges = {}
  for (let day = 0; day < DAY_LABELS.length; day++) {
    result[day] = workingHours[String(day)] ?? []
  }
  return result
}

function WorkingHoursScreen({ onConfirmed }: WorkingHoursScreenProps) {
  const [days, setDays] = useState<DayRanges | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)

  useEffect(() => {
    void getWorkingHours().then((summary) => {
      setDays(toDayRanges(summary.working_hours))
      setConfirmed(summary.confirmed)
    })
  }, [])

  async function save(updated: DayRanges) {
    setError('')
    setDays(updated) // optimistic -- this is the instructor's own input, not a server-derived value
    setConfirmed(false)
    const result = await setWorkingHours(updated)
    if (isError(result)) {
      setError(result.error)
    }
  }

  function updateRange(day: number, index: number, field: 'start' | 'end', value: string) {
    if (days === null) return
    const minutes = timeInputToMinutes(value)
    const ranges = days[day].map((r, i) => (i === index ? { ...r, [field]: minutes } : r))
    void save({ ...days, [day]: ranges })
  }

  function addRange(day: number) {
    if (days === null) return
    const ranges = [...days[day], { start: 8 * 60, end: 16 * 60 }]
    void save({ ...days, [day]: ranges })
  }

  function removeRange(day: number, index: number) {
    if (days === null) return
    const ranges = days[day].filter((_, i) => i !== index)
    void save({ ...days, [day]: ranges })
  }

  async function handleConfirm() {
    setConfirming(true)
    setError('')
    const summary = await confirmWorkingHours()
    setConfirmed(summary.confirmed)
    setConfirming(false)
    onConfirmed()
  }

  if (days === null) return <p role="status">טוען שעות עבודה…</p>

  return (
    <section>
      <h2>שעות עבודה השבוע</h2>
      <p>יום ללא טווח שעות הוא יום חופש. יש לאשר את השעות לפני ביצוע השיבוץ.</p>
      {DAY_LABELS.map((label, day) => (
        <div key={day}>
          <strong>יום {label}</strong>
          <ul>
            {days[day].map((range, index) => (
              <li key={index}>
                <input
                  type="time"
                  value={minutesToTimeInput(range.start)}
                  onChange={(event) => updateRange(day, index, 'start', event.target.value)}
                />
                {' – '}
                <input
                  type="time"
                  value={minutesToTimeInput(range.end)}
                  onChange={(event) => updateRange(day, index, 'end', event.target.value)}
                />
                <button onClick={() => removeRange(day, index)}>הסר</button>
              </li>
            ))}
          </ul>
          <button onClick={() => addRange(day)}>הוסף טווח שעות</button>
        </div>
      ))}

      {error && <p role="alert">{error}</p>}

      <button onClick={() => void handleConfirm()} disabled={confirming}>
        {confirmed ? 'השעות אושרו — להמשיך' : 'אשר שעות עבודה'}
      </button>
    </section>
  )
}

export default WorkingHoursScreen
