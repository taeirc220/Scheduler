import { useEffect, useRef, useState } from 'react'
import {
  confirmWorkingHours,
  getDayCancelImpact,
  getWorkingHours,
  isError,
  setBlockedRanges,
  setDayCancelled,
  setDayHours,
  setFriday,
  setWeekStart,
  type DayCancelImpact,
  type DayHours,
  type WeekLockReport,
  type WorkingHoursRange,
  type WorkingHoursSummary,
} from '../api'
import { DAY_LABELS, minutesToTimeInput, timeInputToMinutes } from '../labels'
import TimeRange from '../TimeRange'

interface WorkingHoursScreenProps {
  onConfirmed: () => void
  onBack: () => void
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

/** H6 (redefined 2026-11-14): a lesson must START at or after earliest_start AND END at or
 * before latest_end -- so the effective display shows both bounds, plus any blocked ranges. */
function DayHoursDisplay({ hours, blocked }: { hours: DayHours | null; blocked: WorkingHoursRange[] }) {
  if (hours === null) return <em>יום חופש</em>
  return (
    <>
      שיעור ראשון מתחיל לא לפני {minutesToTimeInput(hours.earliest_start)}, שיעור אחרון מסתיים
      לא אחרי {minutesToTimeInput(hours.latest_end)}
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
  hours, save, registerPending,
}: {
  hours: DayHours
  save: (hours: DayHours) => Promise<string | null>
  registerPending: (pending: Promise<unknown>) => void
}) {
  const [draft, setDraft] = useState(hours)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  async function commit() {
    if (draft.latest_end < draft.earliest_start) {
      setError('שעת הסיום האחרונה צריכה להיות אחרי שעת ההתחלה הראשונה')
      return
    }
    setError('')
    setSaving(true)
    // Registered *before* awaiting, so a blur this same tick (confirm flushing the active
    // field, see handleConfirm) can await it instead of racing it (instructor report,
    // 2026-11-18: a field's own save and a confirm click fired close together with no ordering
    // guarantee between the two requests, so confirm could reach the server first and lock in
    // whichever hours happened to still be saved at that moment).
    const pending = save(draft)
    registerPending(pending)
    const message = await pending
    setSaving(false)
    if (message) setError(message)
  }

  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
      שיעור ראשון מתחיל לא לפני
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
      שיעור אחרון מסתיים לא אחרי
      <input
        type="time"
        dir="ltr"
        disabled={saving}
        value={minutesToTimeInput(draft.latest_end)}
        onChange={(event) => {
          if (!event.target.value) return
          const value = event.target.value
          setDraft((prev) => ({ ...prev, latest_end: timeInputToMinutes(value) }))
        }}
        onBlur={() => void commit()}
      />
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </span>
  )
}

/** Same local-draft-until-blur pattern as `DayHoursInputs`, for one blocked range. */
function BlockedRangeInputs({
  range, onSave, onRemove, registerPending,
}: {
  range: WorkingHoursRange
  onSave: (range: WorkingHoursRange) => Promise<string | null>
  onRemove: () => void
  registerPending: (pending: Promise<unknown>) => void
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
    const pending = onSave(draft)
    registerPending(pending)
    const message = await pending
    setSaving(false)
    if (message) setError(message)
  }

  return (
    <li style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
      שעות חסומות:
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
      <button type="button" className="btn btn-danger btn-sm" onClick={onRemove}>הסר</button>
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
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
    <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      תחילת השבוע (יום ראשון):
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
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </label>
  )
}

/** "נעל יום והמשך" (SPEC §2/§8, added 2026-12-16): shown once, right after this run's own week
 * start matches a locked week already saved to disk -- which locked students re-attached
 * cleanly, which need a second look (their own availability changed since), and which couldn't
 * be restored at all (missing from this upload, with no address left to re-geocode). */
function WeekLockReportBanner({ report }: { report: WeekLockReport }) {
  if (
    report.matched.length === 0 && report.missing_restored.length === 0 &&
    report.missing_unrestorable.length === 0
  ) {
    return null
  }
  return (
    <div className="banner banner-info" style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      <strong>שוחזרו ימים נעולים משבוע קודם:</strong>
      {report.matched.length > 0 && (
        <span>שוחזרו: {report.matched.join(', ')}</span>
      )}
      {report.availability_changed.length > 0 && (
        <span>
          שימו לב -- הזמינות שהוגשה עכשיו שונה ממה שהיה נעול (השיעור הנעול נשמר בכל זאת):{' '}
          {report.availability_changed.join(', ')}
        </span>
      )}
      {report.missing_restored.length > 0 && (
        <span>
          לא הוגשו השבוע אך שוחזרו (קניון/בית ספר, לא דורש כתובת): {report.missing_restored.join(', ')}
        </span>
      )}
      {report.missing_unrestorable.length > 0 && (
        <span>
          לא ניתן היה לשחזר -- לא הוגשו השבוע ואין כתובת לשחזור הבית:{' '}
          {report.missing_unrestorable.join(', ')}
        </span>
      )}
    </div>
  )
}

/** Google Routes matrix usage this month (SPEC §9, added 2026-12-20, instructor report: a
 * billing overage with no local visibility into it until the bill arrived) -- a small,
 * read-only counter, no action attached; turns to a warning style past 80% of the free cap. */
function MatrixUsageCounter({ usage }: { usage: { elements: number; cap: number } }) {
  const overWarnThreshold = usage.elements >= usage.cap * 0.8
  return (
    <p
      className={overWarnThreshold ? 'banner banner-warning' : 'banner banner-info'}
      style={{ fontSize: '0.9em' }}
    >
      שימוש החודש במפות הנסיעה (Google Routes): {usage.elements.toLocaleString('he-IL')} /{' '}
      {usage.cap.toLocaleString('he-IL')}
    </p>
  )
}

/** "לא עובד ביום הזה" (SPEC §2/§5.1, added 2026-12-16): checking it first asks the backend
 * what's currently on that day (lessons, driving tests, internal tests) and, if there's
 * anything, shows it and waits for an explicit second click before applying -- "never silently
 * drop them." An empty impact applies immediately. Restoring (unchecking) is always immediate,
 * "one click." */
function CancelDayToggle({
  day, cancelled, onChanged,
}: {
  day: number
  cancelled: boolean
  onChanged: (summary: WorkingHoursSummary) => void
}) {
  const [checking, setChecking] = useState(false)
  const [impact, setImpact] = useState<DayCancelImpact | null>(null)
  const [error, setError] = useState('')

  async function apply(value: boolean) {
    setError('')
    try {
      const result = await setDayCancelled(day, value)
      if (isError(result)) {
        setError(result.error)
        return
      }
      onChanged(result)
      setImpact(null)
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  async function handleToggle(value: boolean) {
    if (!value) {
      void apply(false)
      return
    }
    setError('')
    setChecking(true)
    try {
      const result = await getDayCancelImpact(day)
      if (isError(result)) {
        setError(result.error)
        return
      }
      if (
        result.lessons.length === 0 &&
        result.driving_tests.length === 0 &&
        result.internal_tests.length === 0
      ) {
        await apply(true)
      } else {
        setImpact(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    } finally {
      setChecking(false)
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
        <input
          type="checkbox"
          checked={cancelled}
          disabled={checking}
          onChange={(event) => void handleToggle(event.target.checked)}
        />
        לא עובד ביום הזה
      </label>
      {impact && (
        <div className="banner banner-warning" style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <strong>ביטול היום ישפיע על:</strong>
          <ul style={{ margin: 0, paddingInlineStart: 18 }}>
            {impact.lessons.map((lesson) => (
              <li key={`lesson-${lesson.student_id}`}>
                שיעור של {lesson.name}{lesson.overridden ? ' (נערך ידנית)' : ''}
              </li>
            ))}
            {impact.driving_tests.map((test) => (
              <li key={`dt-${test.index}`}>
                טסט נהיגה: {test.student_names.join(', ')} ({minutesToTimeInput(test.test_start)})
              </li>
            ))}
            {impact.internal_tests.map((test) => (
              <li key={`it-${test.student_id}`}>טסט פנימי: {test.name}</li>
            ))}
          </ul>
          <div style={{ display: 'flex', gap: 10 }}>
            <button type="button" className="btn btn-danger btn-sm" onClick={() => void apply(true)}>
              בטל את היום בכל זאת
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => setImpact(null)}>
              ביטול
            </button>
          </div>
        </div>
      )}
      {error && <span role="alert" style={{ color: 'var(--color-danger)', fontSize: 13 }}>{error}</span>}
    </div>
  )
}

function WorkingHoursScreen({ onConfirmed, onBack }: WorkingHoursScreenProps) {
  const [summary, setSummary] = useState<WorkingHoursSummary | null>(null)
  const [blocks, setBlocks] = useState<DayRanges | null>(null)
  const [fridayHours, setFridayHoursState] = useState<DayHours>({
    earliest_start: 7 * 60, latest_end: 20 * 60,
  })
  const [loadError, setLoadError] = useState('')
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)
  // Every field's own save, registered the moment it starts (DayHoursInputs/BlockedRangeInputs'
  // own `commit`) and awaited by handleConfirm before it sends the confirm request itself --
  // so confirm can never race a field's own in-flight save (see handleConfirm).
  const pendingSavesRef = useRef<Promise<unknown>[]>([])
  const registerPending = (pending: Promise<unknown>) => {
    pendingSavesRef.current.push(pending)
  }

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
      // Flush whatever field the instructor is still actively editing -- blur fires its own
      // commit() synchronously (registering its save below, before this function's own next
      // line runs), so a value just typed and not yet tabbed/clicked away from is never lost
      // to -- or raced by -- the confirm request about to follow (instructor report,
      // 2026-11-18: narrowing Sunday's hours right before confirming could still solve against
      // the old, wider hours).
      (document.activeElement as HTMLElement | null)?.blur()
      await Promise.all(pendingSavesRef.current)
      pendingSavesRef.current = []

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
    return <p role="alert" className="banner banner-danger">לא ניתן לטעון את שעות העבודה: {loadError}</p>
  }
  if (summary === null || blocks === null) return <p role="status">טוען שעות עבודה…</p>

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      <div>
        <h2 style={{ fontSize: 22, fontWeight: 700 }}>שעות עבודה השבוע</h2>
        <p style={{ color: 'var(--color-text-muted)' }}>
          לכל יום: השיעור הראשון לא מתחיל לפני שעה מסוימת, והשיעור האחרון לא מסתיים אחרי שעה
          מסוימת. ביום שישי אין עבודה, אלא אם מופעל למטה. שעות חסומות (כמו הפסקת צהריים)
          מתאפסות בכל שבוע. יש לאשר את השעות לפני ביצוע השיבוץ.
        </p>
      </div>

      <div className="card">
        <WeekStartInput weekStart={summary.week_start} onChange={handleWeekStartChange} />
      </div>

      {summary.week_lock_report && <WeekLockReportBanner report={summary.week_lock_report} />}

      <MatrixUsageCounter usage={summary.matrix_usage} />

      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {DAY_LABELS.slice(0, FRIDAY).map((label, day) => {
          const cancelled = summary.cancelled_days.includes(day)
          return (
            <div key={day} className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <strong>יום {label}</strong>
              <CancelDayToggle day={day} cancelled={cancelled} onChanged={setSummary} />
              {cancelled ? (
                <em>היום בוטל השבוע</em>
              ) : (
                <>
                  <DayHoursInputs
                    hours={summary.defaults[String(day)] ?? { earliest_start: 0, latest_end: 0 }}
                    save={(hours) => saveDayHours(day, hours)}
                    registerPending={registerPending}
                  />
                  <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {blocks[day].map((range, index) => (
                      <BlockedRangeInputs
                        key={index}
                        range={range}
                        onSave={(updated) => saveBlockRange(day, index, updated)}
                        onRemove={() => removeBlock(day, index)}
                        registerPending={registerPending}
                      />
                    ))}
                  </ul>
                  <div>
                    <button type="button" className="btn btn-secondary btn-sm" onClick={() => addBlock(day)}>
                      הוסף שעות חסומות
                    </button>
                  </div>
                </>
              )}
            </div>
          )
        })}

        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <strong>יום {DAY_LABELS[FRIDAY]}</strong>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
            <input
              type="checkbox"
              checked={summary.friday_enabled}
              onChange={(event) => void handleFridayToggle(event.target.checked)}
            />
            עבודה ביום שישי
          </label>
          {summary.friday_enabled && (
            <>
              <CancelDayToggle
                day={FRIDAY}
                cancelled={summary.cancelled_days.includes(FRIDAY)}
                onChanged={setSummary}
              />
              {summary.cancelled_days.includes(FRIDAY) ? (
                <em>היום בוטל השבוע</em>
              ) : (
                <>
                  <DayHoursInputs
                    hours={fridayHours} save={saveFridayHours} registerPending={registerPending}
                  />
                  <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {blocks[FRIDAY].map((range, index) => (
                      <BlockedRangeInputs
                        key={index}
                        range={range}
                        onSave={(updated) => saveBlockRange(FRIDAY, index, updated)}
                        onRemove={() => removeBlock(FRIDAY, index)}
                        registerPending={registerPending}
                      />
                    ))}
                  </ul>
                  <div>
                    <button type="button" className="btn btn-secondary btn-sm" onClick={() => addBlock(FRIDAY)}>
                      הוסף שעות חסומות
                    </button>
                  </div>
                </>
              )}
            </>
          )}
        </div>
      </div>

      <div className="card">
        <h3 style={{ margin: '0 0 10px', fontSize: 15 }}>שעות העבודה בפועל השבוע</h3>
        <table className="app-table">
          <tbody>
            {DAY_LABELS.map((label, day) => {
              const effective = summary.working_hours[String(day)] ?? null
              return (
                <tr key={day}>
                  <td style={{ fontWeight: 600 }}>יום {label}</td>
                  <td><DayHoursDisplay hours={effective} blocked={effective?.blocked ?? []} /></td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      {error && <p role="alert" className="banner banner-danger">{error}</p>}

      <div style={{ display: 'flex', gap: 10 }}>
        <button type="button" className="btn btn-primary" onClick={() => void handleConfirm()} disabled={confirming}>
          {summary.confirmed ? 'השעות אושרו -- להמשיך' : 'אשר שעות עבודה'}
        </button>
        <button type="button" className="btn btn-secondary" disabled={confirming} onClick={onBack}>
          חזור
        </button>
      </div>
    </section>
  )
}

export default WorkingHoursScreen
