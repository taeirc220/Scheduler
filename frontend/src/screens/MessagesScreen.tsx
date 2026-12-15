import { useEffect, useRef, useState } from 'react'
import {
  getMessages, getWorkingHours, isError, setMessageSent, type MessageEntry, type MessagesSummary,
} from '../api'

interface MessagesScreenProps {
  onBack: () => void
}

// Sunday-first, matching backend/scheduler/formatting.py's DAY_NAMES and frontend/src/labels.ts's
// DAY_LABELS -- used only to recover a day index from the message text below.
const DAY_NAMES = ['ראשון', 'שני', 'שלישי', 'רביעי', 'חמישי', 'שישי']

const WHATSAPP_DESKTOP_SETTING_KEY = 'scheduler.whatsappDesktopLinks'

function readWhatsappDesktopSetting(): boolean {
  try {
    return localStorage.getItem(WHATSAPP_DESKTOP_SETTING_KEY) === '1'
  } catch {
    return false
  }
}

function writeWhatsappDesktopSetting(value: boolean): void {
  try {
    localStorage.setItem(WHATSAPP_DESKTOP_SETTING_KEY, value ? '1' : '0')
  } catch {
    // e.g. private browsing with storage disabled -- the setting just won't persist
  }
}

// `message` is the Hebrew text built by scheduler/messages.py, which lines up every lesson/test
// as "יום <NAME> (<date>), ..." or "...ביום <NAME> (<date>) ב-..." -- frontend-only ordering (no
// backend change) means recovering the first lesson's day/time by reading that text back out.
// Both line shapes contain the substring "יום <NAME>", so one pattern covers them.
function firstLessonSortKey(message: string): number {
  for (const line of message.split('\n')) {
    const dayMatch = /יום (\S+)/.exec(line)
    if (!dayMatch) continue
    const dayIndex = DAY_NAMES.indexOf(dayMatch[1])
    if (dayIndex === -1) continue
    const timeMatch = /(\d{2}):(\d{2})/.exec(line)
    const minutes = timeMatch ? Number(timeMatch[1]) * 60 + Number(timeMatch[2]) : 0
    return dayIndex * 2000 + minutes
  }
  return Number.MAX_SAFE_INTEGER // no recognizable lesson/test line -- sorts last
}

// Students flagged for resend come first (within a run, that's "round two"); otherwise by first
// lesson of the week, earliest first.
function orderedForSending(students: MessageEntry[]): MessageEntry[] {
  return [...students].sort((a, b) => {
    const aPriority = a.status === 'needs_resend' ? 0 : 1
    const bPriority = b.status === 'needs_resend' ? 0 : 1
    if (aPriority !== bPriority) return aPriority - bPriority
    return firstLessonSortKey(a.message) - firstLessonSortKey(b.message)
  })
}

function toWhatsappDesktopLink(waMeLink: string): string | null {
  const withNumber = /^https:\/\/wa\.me\/(\d+)\?text=(.+)$/.exec(waMeLink)
  if (withNumber) return `whatsapp://send?phone=${withNumber[1]}&text=${withNumber[2]}`
  const withoutNumber = /^https:\/\/wa\.me\/\?text=(.+)$/.exec(waMeLink)
  if (withoutNumber) return `whatsapp://send?text=${withoutNumber[1]}`
  return null
}

// There is no standard, reliable way for a web page to detect whether a custom URL scheme like
// whatsapp:// actually launched an app (frontend-only constraint: no native/Electron shell to ask
// instead). This uses the same heuristic desktop sites use for protocol handoff: if the OS hands
// off to WhatsApp Desktop, this tab loses focus almost immediately; if nothing is registered for
// the scheme, focus never leaves, so after a short wait it falls back to wa.me.
function openWhatsappLink(waMeLink: string, useDesktop: boolean): void {
  if (!useDesktop) {
    window.open(waMeLink, '_blank', 'noopener')
    return
  }
  const desktopLink = toWhatsappDesktopLink(waMeLink)
  if (!desktopLink) {
    window.open(waMeLink, '_blank', 'noopener')
    return
  }
  let handedOff = false
  const onBlur = () => { handedOff = true }
  window.addEventListener('blur', onBlur, { once: true })
  window.location.href = desktopLink
  setTimeout(() => {
    window.removeEventListener('blur', onBlur)
    if (!handedOff) window.open(waMeLink, '_blank', 'noopener')
  }, 1200)
}

function MessageRow({
  entry, selected, onToggleSelected, selectedDays, onChanged, onError,
}: {
  entry: MessageEntry
  selected: boolean
  onToggleSelected: (checked: boolean) => void
  selectedDays: number[]
  onChanged: (summary: MessagesSummary) => void
  onError: (message: string) => void
}) {
  const [copied, setCopied] = useState(false)
  const [busy, setBusy] = useState(false)

  async function handleToggleSent(sent: boolean) {
    setBusy(true)
    onError('')
    try {
      const result = await setMessageSent(entry.student_id, sent, selectedDays)
      if (isError(result)) {
        onError(result.error)
      } else {
        onChanged(result)
      }
    } catch {
      onError('תקלת תקשורת עם השרת')
    } finally {
      setBusy(false)
    }
  }

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(entry.message)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    } catch {
      onError('לא ניתן להעתיק את ההודעה')
    }
  }

  return (
    <tr>
      <td>
        <input
          type="checkbox" checked={selected} aria-label={`לכלול את ${entry.name} בשליחה`}
          onChange={(event) => onToggleSelected(event.target.checked)}
        />
      </td>
      <td style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{entry.name}</td>
      <td>
        <pre style={{
          whiteSpace: 'pre-wrap', fontFamily: 'inherit', margin: 0, maxWidth: 420,
        }}>
          {entry.message}
        </pre>
        {entry.status === 'needs_resend' && (
          <p role="status" className="banner banner-info" style={{ marginTop: 6 }}>
            עודכן - לשלוח שוב
          </p>
        )}
      </td>
      <td style={{ whiteSpace: 'nowrap' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <a
            className="btn btn-primary btn-sm"
            href={entry.whatsapp_link}
            target="_blank"
            rel="noreferrer"
          >
            שלח בוואטסאפ
          </a>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => void handleCopy()}>
            {copied ? 'הועתק!' : 'העתק'}
          </button>
        </div>
      </td>
      <td>
        <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
          <input
            type="checkbox"
            disabled={busy}
            checked={entry.status === 'sent'}
            onChange={(event) => void handleToggleSent(event.target.checked)}
          />
          נשלח
        </label>
      </td>
    </tr>
  )
}

function MessagesScreen({ onBack }: MessagesScreenProps) {
  const [summary, setSummary] = useState<MessagesSummary | null>(null)
  const [loadError, setLoadError] = useState('')
  const [actionError, setActionError] = useState('')
  const [useWhatsappDesktop, setUseWhatsappDesktop] = useState(readWhatsappDesktopSetting)

  // Day filter (SPEC §8, added 2026-12-16): [] means "כל הימים" (every day, the default) --
  // every message then covers only the selected days, and a student with nothing on them is
  // left out of `summary` entirely by the backend. `workingDays` is just which checkboxes to
  // offer; falls back to every day (0-5) if it can't be loaded, so the filter still works.
  const [workingDays, setWorkingDays] = useState<number[]>([0, 1, 2, 3, 4, 5])
  const [selectedDays, setSelectedDays] = useState<number[]>([])
  const selectedDaysKey = [...selectedDays].sort((a, b) => a - b).join(',')

  // Which of the currently listed students to include in "התחל שליחה" (SPEC §8) -- defaults to
  // everyone currently shown, reset whenever the day filter changes the list.
  const [selectedStudentIds, setSelectedStudentIds] = useState<Set<string>>(new Set())

  // The run: a fixed snapshot of student IDs (fixed at "התחל שליחה"/"שלח לשאר" time, so the
  // progress count stays stable even as entries get marked sent), a pointer into it, whether
  // we're still waiting for the instructor to come back from WhatsApp, and whether it's done.
  const [runQueueIds, setRunQueueIds] = useState<string[] | null>(null)
  const [runPosition, setRunPosition] = useState(0)
  const [awaitingReturn, setAwaitingReturn] = useState(false)
  const [runDone, setRunDone] = useState(false)
  const [sendBusy, setSendBusy] = useState(false)

  // Avoids acting on a stray focus event that isn't about returning from a just-opened link
  // (e.g. the very first mount, or a focus change that happens for an unrelated reason).
  const awaitingReturnRef = useRef(awaitingReturn)
  awaitingReturnRef.current = awaitingReturn
  const runQueueIdsRef = useRef(runQueueIds)
  runQueueIdsRef.current = runQueueIds

  useEffect(() => {
    getWorkingHours().then((result) => {
      if (isError(result)) return
      const days = Object.keys(result.working_hours).map(Number).sort((a, b) => a - b)
      if (days.length > 0) setWorkingDays(days)
    })
  }, [])

  useEffect(() => {
    getMessages(selectedDays)
      .then((result) => {
        if (isError(result)) {
          setLoadError(result.error)
        } else {
          setSummary(result)
          setSelectedStudentIds(new Set(result.students.map((s) => s.student_id)))
        }
      })
      .catch(() => setLoadError('תקלת תקשורת עם השרת'))
    // Re-runs only when the selected *set* of days changes, not on every render -- `selectedDays`
    // itself is a fresh array each render, so its sorted/joined key is the real dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedDaysKey])

  useEffect(() => {
    function handleFocus() {
      if (runQueueIdsRef.current !== null && awaitingReturnRef.current) {
        setAwaitingReturn(false)
      }
    }
    window.addEventListener('focus', handleFocus)
    return () => window.removeEventListener('focus', handleFocus)
  }, [])

  function handleToggleWhatsappDesktop(value: boolean) {
    setUseWhatsappDesktop(value)
    writeWhatsappDesktopSetting(value)
  }

  function openAndAwait(entry: MessageEntry) {
    openWhatsappLink(entry.whatsapp_link, useWhatsappDesktop)
    setAwaitingReturn(true)
  }

  function toggleDay(day: number) {
    setSelectedDays((prev) => (
      prev.includes(day) ? prev.filter((d) => d !== day) : [...prev, day].sort((a, b) => a - b)
    ))
  }

  function toggleStudentSelected(studentId: string, checked: boolean) {
    setSelectedStudentIds((prev) => {
      const next = new Set(prev)
      if (checked) next.add(studentId)
      else next.delete(studentId)
      return next
    })
  }

  function selectAllStudents() {
    if (summary === null) return
    setSelectedStudentIds(new Set(summary.students.map((s) => s.student_id)))
  }

  function clearAllStudents() {
    setSelectedStudentIds(new Set())
  }

  function selectUnsentStudents() {
    if (summary === null) return
    setSelectedStudentIds(
      new Set(summary.students.filter((s) => s.status !== 'sent').map((s) => s.student_id)),
    )
  }

  function startRun() {
    if (summary === null) return
    const eligible = summary.students.filter(
      (s) => s.status !== 'sent' && selectedStudentIds.has(s.student_id),
    )
    const queue = orderedForSending(eligible)
    if (queue.length === 0) return
    setRunQueueIds(queue.map((entry) => entry.student_id))
    setRunPosition(0)
    setRunDone(false)
    openAndAwait(queue[0])
  }

  function advanceRun(fromPosition: number) {
    const queueIds = runQueueIds
    if (queueIds === null) return
    const next = fromPosition + 1
    if (next >= queueIds.length) {
      setRunDone(true)
      setAwaitingReturn(false)
      return
    }
    setRunPosition(next)
    const nextEntry = summary?.students.find((s) => s.student_id === queueIds[next]) ?? null
    if (nextEntry) {
      openAndAwait(nextEntry)
    } else {
      // Shouldn't happen (the queue is a snapshot of ids that existed at run start), but don't
      // get stuck waiting on a focus event that will never matter.
      advanceRun(next)
    }
  }

  async function handleSentAndNext() {
    if (runQueueIds === null) return
    const studentId = runQueueIds[runPosition]
    setSendBusy(true)
    setActionError('')
    try {
      const result = await setMessageSent(studentId, true, selectedDays)
      if (isError(result)) {
        setActionError(result.error)
      } else {
        setSummary(result)
        advanceRun(runPosition)
      }
    } catch {
      setActionError('תקלת תקשורת עם השרת')
    } finally {
      setSendBusy(false)
    }
  }

  function handleSkip() {
    advanceRun(runPosition)
  }

  function handleStop() {
    setRunQueueIds(null)
    setRunPosition(0)
    setAwaitingReturn(false)
    setRunDone(false)
  }

  if (loadError) {
    return <p role="alert">לא ניתן לטעון את ההודעות: {loadError}</p>
  }
  if (summary === null) {
    return <p role="status">טוען הודעות…</p>
  }

  const orderedStudents = orderedForSending(summary.students)
  const hasAnySent = summary.students.some((s) => s.status === 'sent')
  const eligibleCount = summary.students.filter(
    (s) => s.status !== 'sent' && selectedStudentIds.has(s.student_id),
  ).length
  const runLabel = hasAnySent ? 'שלח לשאר' : 'התחל שליחה'
  const dayFilterLabel = selectedDays.length === 0
    ? 'כל הימים'
    : [...selectedDays].sort((a, b) => a - b).map((d) => DAY_NAMES[d]).join(', ')

  const running = runQueueIds !== null
  const currentEntry = running
    ? summary.students.find((s) => s.student_id === runQueueIds[runPosition]) ?? null
    : null
  const nextEntry = running && runPosition + 1 < runQueueIds.length
    ? summary.students.find((s) => s.student_id === runQueueIds[runPosition + 1]) ?? null
    : null

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>הודעות</h2>
        <p style={{ color: 'var(--color-text-muted)', marginTop: 4 }}>
          {summary.sent_count} מתוך {summary.total} נשלחו
        </p>
      </div>

      {actionError && <p role="alert" className="banner banner-danger">{actionError}</p>}

      <fieldset style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap', border: 'none', padding: 0, margin: 0 }}>
        <legend style={{ fontWeight: 700, fontSize: 14, padding: 0 }}>ימים לשליחה</legend>
        <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
          <input
            type="checkbox"
            checked={selectedDays.length === 0}
            onChange={() => setSelectedDays([])}
          />
          כל הימים
        </label>
        {workingDays.map((day) => (
          <label key={day} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
            <input
              type="checkbox"
              checked={selectedDays.includes(day)}
              onChange={() => toggleDay(day)}
            />
            {DAY_NAMES[day]}
          </label>
        ))}
      </fieldset>

      <p style={{ margin: 0, color: 'var(--color-text-muted)' }}>
        נשלח עבור: {dayFilterLabel} · {selectedStudentIds.size} תלמידים
      </p>

      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        <button type="button" className="btn btn-secondary btn-sm" onClick={selectAllStudents}>
          בחר הכל
        </button>
        <button type="button" className="btn btn-secondary btn-sm" onClick={clearAllStudents}>
          נקה הכל
        </button>
        <button type="button" className="btn btn-secondary btn-sm" onClick={selectUnsentStudents}>
          בחר רק מי שעוד לא נשלח לו
        </button>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 16, flexWrap: 'wrap' }}>
        <button
          type="button"
          className="btn btn-primary"
          disabled={running || eligibleCount === 0}
          onClick={startRun}
          style={{ fontSize: 18, padding: '10px 24px' }}
        >
          {runLabel}
        </button>
        <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 400 }}>
          <input
            type="checkbox"
            checked={useWhatsappDesktop}
            onChange={(event) => handleToggleWhatsappDesktop(event.target.checked)}
          />
          פתיחת הקישורים באפליקציית WhatsApp Desktop (ולא בדפדפן)
        </label>
      </div>

      {running && runDone && (
        <div className="banner banner-info" style={{ fontSize: 18, padding: 16 }}>
          <p style={{ margin: 0, fontWeight: 700 }}>השליחה הסתיימה</p>
          <button type="button" className="btn btn-secondary" style={{ marginTop: 10 }} onClick={handleStop}>
            סגור
          </button>
        </div>
      )}

      {running && !runDone && currentEntry && (
        <div className="banner banner-info" style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 10 }}>
          <p style={{ margin: 0, color: 'var(--color-text-muted)' }}>
            {runPosition + 1} מתוך {runQueueIds.length}
            {nextEntry && <> · הבא/ה בתור: {nextEntry.name}</>}
          </p>
          {awaitingReturn ? (
            <>
              <p style={{ margin: 0, fontSize: 20, fontWeight: 700 }}>
                נפתחה שיחת וואטסאפ עם {currentEntry.name}
              </p>
              <p style={{ margin: 0, color: 'var(--color-text-muted)' }}>
                חזרו לכאן אחרי השליחה כדי לסמן ולהמשיך לבא/ה בתור
              </p>
              <div>
                <button type="button" className="btn btn-secondary" onClick={handleStop}>
                  עצור
                </button>
              </div>
            </>
          ) : (
            <>
              <p style={{ margin: 0, fontSize: 20, fontWeight: 700 }}>
                {currentEntry.name}
              </p>
              <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={sendBusy}
                  style={{ fontSize: 18, padding: '10px 24px' }}
                  onClick={() => void handleSentAndNext()}
                >
                  נשלח, לבא בתור
                </button>
                <button type="button" className="btn btn-secondary" disabled={sendBusy} onClick={handleSkip}>
                  דלג
                </button>
                <button type="button" className="btn btn-secondary" disabled={sendBusy} onClick={handleStop}>
                  עצור
                </button>
              </div>
            </>
          )}
        </div>
      )}

      <table className="app-table">
        <thead>
          <tr>
            <th></th>
            <th>תלמיד/ה</th>
            <th>הודעה</th>
            <th>שליחה</th>
            <th>נשלח</th>
          </tr>
        </thead>
        <tbody>
          {orderedStudents.map((entry) => (
            <MessageRow
              key={entry.student_id}
              entry={entry}
              selected={selectedStudentIds.has(entry.student_id)}
              onToggleSelected={(checked) => toggleStudentSelected(entry.student_id, checked)}
              selectedDays={selectedDays}
              onChanged={setSummary}
              onError={setActionError}
            />
          ))}
        </tbody>
      </table>

      <div style={{ display: 'flex', gap: 10 }}>
        <button type="button" className="btn btn-secondary" onClick={onBack}>
          חזור לסקירה
        </button>
      </div>
    </section>
  )
}

export default MessagesScreen
