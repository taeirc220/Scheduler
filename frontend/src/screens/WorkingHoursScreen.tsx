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

/** Keeps a local draft while the instructor edits, and only calls `save` on blur (SPEC §2:
 * a per-keystroke save against a value bound straight to the reloaded server state made the
 * field reset mid-typing -- the browser's native time input only reports a complete "HH:MM"
 * once every segment is filled, so every incomplete keystroke used to send a NaN that the
 * backend rejected, snapping the field back to its old value). An incomplete `event.target.value`
 * (`""`) is ignored outright, never turned into NaN. A locally-invalid combination (latest
 * before earliest) is caught before even calling `save`, so the typed value is never discarded
 * for it either. */
function DayHoursInputs({
  hours, save,
}: {
  hours: DayHours
  save: (hours: DayHours) => Promise<string | null>
}) {
  const [draft, setDraft] = useState(hours)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  async function commit() {
    if (draft.latest_start < draft.earliest_start) {
      setError('שעת ההתחלה האחרונה צריכה להיות אחרי שעת ההתחלה הראשונה')
      return
    }
    setError('')
    setSaving(true)
    const message = await save(draft)
    setSaving(false)
    if (message) setError(message)
  }

  return (
    <span>
      משעה{' '}
      <input
        type="time"
        dir="ltr"
        disabled={saving}
        value={minutesToTimeInput(draft.earliest_start)}
        onChange={(event) => {
          if (!event.target.value) return // incomplete while typing -- not NaN, not a reset
          const value = event.target.value
          setDraft((prev) => ({ ...prev, earliest_start: timeInputToMinutes(value) }))
        }}
        onBlur={() => void commit()}
      />
      {' '}שיעור אחרון לא יאוחר מ-{' '}
      <input
        type="time"
        dir="ltr"
        disabled={saving}
        value={minutesToTimeInput(draft.latest_start)}
        onChange={(event) => {
          if (!event.target.value) return
          const value = event.target.value
          setDraft((prev) => ({ ...prev, latest_start: timeInputToMinutes(value) }))
        }}
        onBlur={() => void commit()}
      />
      {error && <span role="alert"> {error}</span>}
    </span>
  )
}

/** Same local-draft-until-blur pattern as `DayHoursInputs`, for one blocked range. */
function BlockedRangeInputs({
  range, onSave, onRemove,
}: {
  range: WorkingHoursRange
  onSave: (range: WorkingHoursRange) => Promise<string | null>
  onRemove: () => void
}) {
  const [draft, setDraft] = useState(range)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  async function commit() {
    if (draft.end <= draft.start) {
      setError('שעת הסיום צריכה להיות אחרי שעת ההתחלה')
      return
    }
    setError('')
    setSaving(true)
    const message = await onSave(draft)
    setSaving(false)
    if (message) setError(message)
  }

  return (
    <li>
      שעות חסומות:{' '}
      <input
        type="time"
        dir="ltr"
        disabled={saving}
        value={minutesToTimeInput(draft.start)}
        onChange={(event) => {
          if (!event.target.value) return
          const value = event.target.value
          setDraft((prev) => ({ ...prev, start: timeInputToMinutes(value) }))
        }}
        onBlur={() => void commit()}
      />
      {' – '}
      <input
        type="time"
        dir="ltr"
        disabled={saving}
        value={minutesToTimeInput(draft.end)}
        onChange={(event) => {
          if (!event.target.value) return
          const value = event.target.value
          setDraft((prev) => ({ ...prev, end: timeInputToMinutes(value) }))
        }}
        onBlur={() => void commit()}
      />
      <button onClick={onRemove}>הסר</button>
      {error && <span role="alert"> {error}</span>}
    </li>
  )
}

/** The week-start date: a native date picker only ever reports a complete ISO date (or ""),
 * so there's no NaN-on-partial-input risk here the way there is for time -- but the field still
 * keeps its own draft and its own inline error, for the same "never overwrite what the
 * instructor just picked with reloaded state" reason. */
function WeekStartInput({
  weekStart, onChange,
}: {
  weekStart: string
  onChange: (value: string) => Promise<string | null>
}) {
  const [draft, setDraft] = useState(weekStart)
  const [error, setError] = useState('')

  return (
    <label>
      תחילת השבוע (יום ראשון):{' '}
      <input
        type="date"
        dir="ltr"
        value={draft}
        onChange={(event) => {
          const value = event.target.value
          setDraft(value)
          if (!value) return
          setError('')
          void onChange(value).then((message) => setError(message ?? ''))
        }}
      />
      {error && <span role="alert"> {error}</span>}
    </label>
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

  async function saveBlocks(updated: DayRanges): Promise<string | null> {
    try {
      const result = await setBlockedRanges(updated)
      if (isError(result)) return result.error
      setBlocks(updated)
      setSummary(result)
      return null
    } catch {
      return 'תקלת תקשורת עם השרת'
    }
  }

  function addBlock(day: number) {
    if (blocks === null) return
    const ranges = [...blocks[day], { start: 12 * 60, end: 13 * 60 }]
    void saveBlocks({ ...blocks, [day]: ranges }).then((message) => {
      if (message) setError(message)
    })
  }

  function removeBlock(day: number, index: number) {
    if (blocks === null) return
    const ranges = blocks[day].filter((_, i) => i !== index)
    void saveBlocks({ ...blocks, [day]: ranges }).then((message) => {
      if (message) setError(message)
    })
  }

  async function saveBlockRange(
    day: number, index: number, range: WorkingHoursRange,
  ): Promise<string | null> {
    if (blocks === null) return null
    const ranges = blocks[day].map((r, i) => (i === index ? range : r))
    return saveBlocks({ ...blocks, [day]: ranges })
  }

  async function saveDayHours(day: number, hours: DayHours): Promise<string | null> {
    try {
      const result = await setDayHours(day, hours)
      if (isError(result)) return result.error
      setSummary(result)
      return null
    } catch {
      return 'תקלת תקשורת עם השרת'
    }
  }

  async function saveFridayHours(hours: DayHours): Promise<string | null> {
    try {
      const result = await setFriday(true, hours)
      if (isError(result)) return result.error
      setFridayHoursState(hours)
      setSummary(result)
      return null
    } catch {
      return 'תקלת תקשורת עם השרת'
    }
  }

  async function handleFridayToggle(enabled: boolean) {
    setError('')
    try {
      const result = await setFriday(enabled, fridayHours)
      if (isError(result)) {
        setError(result.error)
      } else {
        setSummary(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  async function handleWeekStartChange(value: string): Promise<string | null> {
    const snapped = snapToSunday(value)
    try {
      const result = await setWeekStart(snapped)
      if (isError(result)) return result.error
      setSummary(result)
      return null
    } catch {
      return 'תקלת תקשורת עם השרת'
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
        <WeekStartInput weekStart={summary.week_start} onChange={handleWeekStartChange} />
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
              save={(hours) => saveDayHours(day, hours)}
            />
          </p>
          <ul>
            {blocks[day].map((range, index) => (
              <BlockedRangeInputs
                key={index}
                range={range}
                onSave={(updated) => saveBlockRange(day, index, updated)}
                onRemove={() => removeBlock(day, index)}
              />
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
              onChange={(event) => void handleFridayToggle(event.target.checked)}
            />
            {' '}עבודה ביום שישי
          </label>
        </p>
        {summary.friday_enabled && (
          <>
            <p>
              <DayHoursInputs hours={fridayHours} save={saveFridayHours} />
            </p>
            <ul>
              {blocks[FRIDAY].map((range, index) => (
                <BlockedRangeInputs
                  key={index}
                  range={range}
                  onSave={(updated) => saveBlockRange(FRIDAY, index, updated)}
                  onRemove={() => removeBlock(FRIDAY, index)}
                />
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
