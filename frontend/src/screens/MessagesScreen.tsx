import { useEffect, useState } from 'react'
import { getMessages, isError, setMessageSent, type MessageEntry, type MessagesSummary } from '../api'

interface MessagesScreenProps {
  onBack: () => void
}

function MessageRow({
  entry, onChanged, onError,
}: {
  entry: MessageEntry
  onChanged: (summary: MessagesSummary) => void
  onError: (message: string) => void
}) {
  const [copied, setCopied] = useState(false)
  const [busy, setBusy] = useState(false)

  async function handleToggleSent(sent: boolean) {
    setBusy(true)
    onError('')
    try {
      const result = await setMessageSent(entry.student_id, sent)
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

  useEffect(() => {
    getMessages()
      .then((result) => {
        if (isError(result)) {
          setLoadError(result.error)
        } else {
          setSummary(result)
        }
      })
      .catch(() => setLoadError('תקלת תקשורת עם השרת'))
  }, [])

  if (loadError) {
    return <p role="alert">לא ניתן לטעון את ההודעות: {loadError}</p>
  }
  if (summary === null) {
    return <p role="status">טוען הודעות…</p>
  }

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>הודעות</h2>
        <p style={{ color: 'var(--color-text-muted)', marginTop: 4 }}>
          {summary.sent_count} מתוך {summary.total} נשלחו
        </p>
      </div>

      {actionError && <p role="alert" className="banner banner-danger">{actionError}</p>}

      <table className="app-table">
        <thead>
          <tr>
            <th>תלמיד/ה</th>
            <th>הודעה</th>
            <th>שליחה</th>
            <th>נשלח</th>
          </tr>
        </thead>
        <tbody>
          {summary.students.map((entry) => (
            <MessageRow
              key={entry.student_id}
              entry={entry}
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
