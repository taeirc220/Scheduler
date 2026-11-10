import { useEffect, useState } from 'react'
import {
  confirmWorkingHours,
  getWorkingHours,
  isError,
  setBlockedRanges,
  setDayHours,
  setFriday,
  setWeekStart,
  type DayHours,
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
 * net, not the primary UX).
 *
 * Stays entirely in local-calendar terms: `Date`'s `get*`/`set*` accessors and constructor-by-
 * parts all operate on the browser's local timezone, matching what the date picker itself shows.
 * Going through `toISOString()` (always UTC) would shift the date backward by a day for any
 * timezone ahead of UTC at midnight (e.g. Israel, UTC+2/+3) -- the bug that made 01/11 silently
 * submit 31/10 (a Saturday) and get rejected. */
function snapToSunday(iso: string): string {
  const [year, month, day] = iso.split('-').map(Number)
  const picked = new Date(year, month - 1, day)
  picked.setDate(picked.getDate() - picked.getDay())
  const y = picked.getFullYear()
  const m = String(picked.getMonth() + 1).padStart(2, '0')
  const d = String(picked.getDate()).padStart(2, '0')
  return `${y}-${m}-${d}`
}

/** H6 (redefined 2026-11-10): a lesson must START inside [earliest_start, latest_start] for
 * the day, but may END later -- so the effective display is "from X, last lesson starts by Y"
 * plus any blocked ranges, not a single closed interval. */
function DayHoursDisplay({ hours, blocked }: { hours: DayHours | null; blocked: WorkingHoursRange[] }) {
  if (hours === null) return <em>יום חופש</em>
  return (
    <>
      משעה {minutesToTimeInput(hours.earliest_start)}, שיעור אחרון מתחיל לא יאוחר מ-
      {minutesToTimeInput(hours.latest_start)}
      {blocked.length > 0 && (
        <>
          {' '}· חסום:{' '}
          {blocked.map((r, i) => (
            <span key={i}>
              {i > 0 && ', '}
              <TimeRange start={r.start} end={r.end} />
            </span>
          ))}
        </>
      )}
    </>
  )
}

function DayHoursInputs({
  hours, onChange,
}: {
  hours: DayHours
  onChange: (hours: DayHours) => void
}) {
  return (
    <span>
      משעה{' '}
      <input
        type="time"
        value={minutesToTimeInput(hours.earliest_start)}
        onChange={(event) => onChange({
          ...hours, earliest_start: timeInputToMinutes(event.target.value),
        })}
      />
      {' '}שיעור אחרון לא יאוחר מ-{' '}
      <input
        type="time"
        value={minutesToTimeInput(hours.latest_start)}
        onChange={(event) => onChange({
          ...hours, latest_start: timeInputToMinutes(event.target.value),
        })}
      />
    </span>
  )
}

function WorkingHoursScreen({ onConfirmed }: WorkingHoursScreenProps) {
  const [summary, setSummary] = useState<WorkingHoursSummary | null>(null)
  const [blocks, setBlocks] = useState<DayRanges | null>(null)
  const [fridayHours, setFridayHoursState] = useState<DayHours>({
    earliest_start: 8 * 60, latest_start: 16 * 60,
  })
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
        if (result.friday_hours) setFridayHoursState(result.friday_hours)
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

  async function saveDayHours(day: number, hours: DayHours) {
    setError('')
    try {
      const result = await setDayHours(day, hours)
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  async function saveFriday(enabled: boolean, hours: DayHours) {
    setError('')
    setFridayHoursState(hours) // optimistic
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
        לכל יום: משעה מסוימת ועד לשעת התחלה אחרונה לשיעור (שיעור יכול להסתיים מאוחר יותר).
        ביום שישי אין עבודה, אלא אם מופעל למטה. שעות חסומות (כמו הפסקת צהריים) מתאפסות בכל שבוע.
        יש לאשר את השעות לפני ביצוע השיבוץ.
      </p>

      {DAY_LABELS.slice(0, FRIDAY).map((label, day) => (
        <div key={day}>
          <strong>יום {label}</strong>
          <p>
            <DayHoursInputs
              hours={summary.defaults[String(day)] ?? { earliest_start: 0, latest_start: 0 }}
              onChange={(hours) => void saveDayHours(day, hours)}
            />
          </p>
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
            <p>
              <DayHoursInputs
                hours={fridayHours}
                onChange={(hours) => void saveFriday(true, hours)}
              />
            </p>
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

      <h3>שעות העבודה בפועל השבוע</h3>
      <ul>
        {DAY_LABELS.map((label, day) => {
          const effective = summary.working_hours[String(day)] ?? null
          return (
            <li key={day}>
              יום {label}:{' '}
              <DayHoursDisplay hours={effective} blocked={effective?.blocked ?? []} />
            </li>
          )
        })}
      </ul>

      {error && <p role="alert">{error}</p>}

      <button onClick={() => void handleConfirm()} disabled={confirming}>
        {summary.confirmed ? 'השעות אושרו — להמשיך' : 'אשר שעות עבודה'}
      </button>
    </section>
  )
}

export default WorkingHoursScreen
