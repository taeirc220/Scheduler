import { useEffect, useState } from 'react'
import {
  confirmWorkingHours,
  getWorkingHours,
  isError,
  setBlockedRanges,
  setFriday,
  setWeekStart,
  type WorkingHoursRange,
  type WorkingHoursSummary,
} from '../api'
import { DAY_LABELS, minutesToTimeInput, timeInputToMinutes } from '../labels'
import TimeRange from '../TimeRange'

interface WorkingHoursScreenProps {
  onConfirmed: () => void
}

type DayRanges = Record<number, WorkingHoursRange[]>

const FRIDAY = 5

function toDayRanges(ranges: Record<string, WorkingHoursRange[]>): DayRanges {
  const result: DayRanges = {}
  for (let day = 0; day < DAY_LABELS.length; day++) {
    result[day] = ranges[String(day)] ?? []
  }
  return result
}

/** SPEC §2 step 5: the week-start date picker must always land on a Sunday -- a plain
 * `<input type="date">` has no day-of-week restriction, so any pick is snapped to its own
 * week's Sunday here instead of relying on the backend's rejection (that stays as a safety
 * net, not the primary UX). */
function snapToSunday(iso: string): string {
  const picked = new Date(`${iso}T00:00:00`)
  picked.setDate(picked.getDate() - picked.getDay())
  return picked.toISOString().slice(0, 10)
}

function RangesDisplay({ ranges }: { ranges: WorkingHoursRange[] }) {
  if (ranges.length === 0) return <em>יום חופש</em>
  return (
    <>
      {ranges.map((r, i) => (
        <span key={i}>
          {i > 0 && ', '}
          <TimeRange start={r.start} end={r.end} />
        </span>
      ))}
    </>
  )
}

function WorkingHoursScreen({ onConfirmed }: WorkingHoursScreenProps) {
  const [summary, setSummary] = useState<WorkingHoursSummary | null>(null)
  const [blocks, setBlocks] = useState<DayRanges | null>(null)
  const [fridayHours, setFridayHours] = useState<WorkingHoursRange[]>([])
  const [loadError, setLoadError] = useState('')
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)

  useEffect(() => {
    getWorkingHours()
      .then((result) => {
        if (isError(result)) {
          setLoadError(result.error)
          return
        }
        setSummary(result)
        setBlocks(toDayRanges(result.blocks))
        setFridayHours(result.friday_hours)
      })
      .catch(() => setLoadError('תקלת תקשורת עם השרת'))
  }, [])

  async function saveBlocks(updated: DayRanges) {
    setError('')
    setBlocks(updated) // optimistic -- this is the instructor's own input
    try {
      const result = await setBlockedRanges(updated)
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  function updateBlock(day: number, index: number, field: 'start' | 'end', value: string) {
    if (blocks === null) return
    const minutes = timeInputToMinutes(value)
    const ranges = blocks[day].map((r, i) => (i === index ? { ...r, [field]: minutes } : r))
    void saveBlocks({ ...blocks, [day]: ranges })
  }

  function addBlock(day: number) {
    if (blocks === null) return
    const ranges = [...blocks[day], { start: 12 * 60, end: 13 * 60 }]
    void saveBlocks({ ...blocks, [day]: ranges })
  }

  function removeBlock(day: number, index: number) {
    if (blocks === null) return
    const ranges = blocks[day].filter((_, i) => i !== index)
    void saveBlocks({ ...blocks, [day]: ranges })
  }

  async function saveFriday(enabled: boolean, hours: WorkingHoursRange[]) {
    setError('')
    setFridayHours(hours) // optimistic
    try {
      const result = await setFriday(enabled, hours)
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  function updateFridayRange(index: number, field: 'start' | 'end', value: string) {
    const minutes = timeInputToMinutes(value)
    const hours = fridayHours.map((r, i) => (i === index ? { ...r, [field]: minutes } : r))
    void saveFriday(true, hours)
  }

  function addFridayRange() {
    const hours = [...fridayHours, { start: 8 * 60, end: 16 * 60 }]
    void saveFriday(true, hours)
  }

  function removeFridayRange(index: number) {
    const hours = fridayHours.filter((_, i) => i !== index)
    void saveFriday(true, hours)
  }

  async function handleWeekStartChange(value: string) {
    if (!value) return
    setError('')
    const snapped = snapToSunday(value)
    try {
      const result = await setWeekStart(snapped)
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  async function handleConfirm() {
    setConfirming(true)
    setError('')
    try {
      const result = await confirmWorkingHours()
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
        onConfirmed()
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    } finally {
      setConfirming(false)
    }
  }

  if (loadError) {
    return <p role="alert">לא ניתן לטעון את שעות העבודה: {loadError}</p>
  }
  if (summary === null || blocks === null) return <p role="status">טוען שעות עבודה…</p>

  const effective = toDayRanges(summary.working_hours)

  return (
    <section>
      <h2>שעות עבודה השבוע</h2>
      <p>
        <label>
          תחילת השבוע (יום ראשון):{' '}
          <input
            type="date"
            value={summary.week_start}
            onChange={(event) => void handleWeekStartChange(event.target.value)}
          />
        </label>
      </p>
      <p>
        שעות העבודה שלך בימים א׳-ה׳ הן {' '}
        <TimeRange
          start={summary.defaults['0']?.[0]?.start ?? 0}
          end={summary.defaults['0']?.[0]?.end ?? 0}
        />{' '}
        כברירת מחדל. ביום שישי אין עבודה, אלא אם מופעל למטה. הזן כאן רק שעות חסומות לשבוע הזה —
        הן מתאפסות בכל שבוע. יש לאשר את השעות לפני ביצוע השיבוץ.
      </p>

      {DAY_LABELS.slice(0, FRIDAY).map((label, day) => (
        <div key={day}>
          <strong>יום {label}</strong>
          <ul>
            {blocks[day].map((range, index) => (
              <li key={index}>
                שעות חסומות:{' '}
                <input
                  type="time"
                  value={minutesToTimeInput(range.start)}
                  onChange={(event) => updateBlock(day, index, 'start', event.target.value)}
                />
                {' – '}
                <input
                  type="time"
                  value={minutesToTimeInput(range.end)}
                  onChange={(event) => updateBlock(day, index, 'end', event.target.value)}
                />
                <button onClick={() => removeBlock(day, index)}>הסר</button>
              </li>
            ))}
          </ul>
          <button onClick={() => addBlock(day)}>הוסף שעות חסומות</button>
        </div>
      ))}

      <div>
        <strong>יום {DAY_LABELS[FRIDAY]}</strong>
        <p>
          <label>
            <input
              type="checkbox"
              checked={summary.friday_enabled}
              onChange={(event) => void saveFriday(event.target.checked, fridayHours)}
            />
            {' '}עבודה ביום שישי
          </label>
        </p>
        {summary.friday_enabled && (
          <>
            <ul>
              {fridayHours.map((range, index) => (
                <li key={index}>
                  <input
                    type="time"
                    value={minutesToTimeInput(range.start)}
                    onChange={(event) => updateFridayRange(index, 'start', event.target.value)}
                  />
                  {' – '}
                  <input
                    type="time"
                    value={minutesToTimeInput(range.end)}
                    onChange={(event) => updateFridayRange(index, 'end', event.target.value)}
                  />
                  <button onClick={() => removeFridayRange(index)}>הסר</button>
                </li>
              ))}
            </ul>
            <button onClick={addFridayRange}>הוסף טווח שעות</button>
            <ul>
              {blocks[FRIDAY].map((range, index) => (
                <li key={index}>
                  שעות חסומות:{' '}
                  <input
                    type="time"
                    value={minutesToTimeInput(range.start)}
                    onChange={(event) => updateBlock(FRIDAY, index, 'start', event.target.value)}
                  />
                  {' – '}
                  <input
                    type="time"
                    value={minutesToTimeInput(range.end)}
                    onChange={(event) => updateBlock(FRIDAY, index, 'end', event.target.value)}
                  />
                  <button onClick={() => removeBlock(FRIDAY, index)}>הסר</button>
                </li>
              ))}
            </ul>
            <button onClick={() => addBlock(FRIDAY)}>הוסף שעות חסומות</button>
          </>
        )}
      </div>

      <h3>שעות העבודה בפועل השבוע</h3>
      <ul>
        {DAY_LABELS.map((label, day) => (
          <li key={day}>
            יום {label}: <RangesDisplay ranges={effective[day]} />
          </li>
        ))}
      </ul>

      {error && <p role="alert">{error}</p>}

      <button onClick={() => void handleConfirm()} disabled={confirming}>
        {summary.confirmed ? 'השעות אושרו — להמשיך' : 'אשר שעות עבודה'}
      </button>
    </section>
  )
}

export default WorkingHoursScreen
