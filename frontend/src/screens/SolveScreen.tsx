import { useEffect, useState } from 'react'
import { getSolveStatus, isError, startSolve, type SolveStatus } from '../api'
import { ClockIcon, WarningIcon } from '../Icon'
import { solveErrorMessage } from '../solveErrorLabels'

interface SolveScreenProps {
  onDone: () => void
}

const POLL_INTERVAL_MS = 500

function ProgressBar({ elapsedSeconds, ceilingSeconds }: { elapsedSeconds: number | null; ceilingSeconds: number }) {
  const fraction = elapsedSeconds === null ? 0 : Math.min(1, elapsedSeconds / ceilingSeconds)
  return (
    <div
      style={{
        height: 8, borderRadius: 4, background: 'var(--color-border)', overflow: 'hidden',
      }}
    >
      <div
        style={{
          height: '100%', width: `${Math.max(4, fraction * 100)}%`,
          background: 'var(--color-primary)', transition: 'width 0.5s ease',
        }}
      />
    </div>
  )
}

function SolveScreen({ onDone }: SolveScreenProps) {
  const [status, setStatus] = useState<SolveStatus | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (status?.status === 'running') {
      const timer = setInterval(() => {
        getSolveStatus()
          .then((result) => setStatus(result))
          .catch(() => setError('תקלת תקשורת עם השרת'))
      }, POLL_INTERVAL_MS)
      return () => clearInterval(timer)
    }
    if (status?.status === 'done') {
      onDone()
    }
    return undefined
  }, [status, onDone])

  async function handleSolve() {
    setError('')
    try {
      const result = await startSolve()
      if (isError(result)) {
        setError(result.error)
      } else {
        setStatus(result)
      }
    } catch {
      setError('תקלת תקשורת עם השרת')
    }
  }

  if (error) {
    return (
      <section className="card" style={{ maxWidth: 560, display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>שיבוץ</h2>
        <p role="alert" className="banner banner-danger">
          <WarningIcon />
          לא ניתן לבצע את השיבוץ: {error}
        </p>
        <div>
          <button type="button" className="btn btn-primary" onClick={() => void handleSolve()}>ניסיון חוזר</button>
        </div>
      </section>
    )
  }

  if (status === null) {
    return (
      <section className="card" style={{ maxWidth: 560, display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>שיבוץ</h2>
        <p style={{ color: 'var(--color-text-muted)' }}>
          ההגדרות אושרו. השיבוץ עשוי לקחת כ-8 דקות על שבוע אמיתי -- אפשר להשאיר אותו רץ ולחזור
          מאוחר יותר, אין צורך להישאר על המסך הזה.
        </p>
        <div>
          <button type="button" className="btn btn-primary" onClick={() => void handleSolve()}>בצע שיבוץ</button>
        </div>
      </section>
    )
  }

  if (status.status === 'error') {
    return (
      <section className="card" style={{ maxWidth: 560, display: 'flex', flexDirection: 'column', gap: 14 }}>
        <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>שיבוץ</h2>
        <p role="alert" className="banner banner-danger">
          <WarningIcon />
          {solveErrorMessage(status.error ?? '')}
        </p>
        <div>
          <button type="button" className="btn btn-primary" onClick={() => void handleSolve()}>ניסיון חוזר</button>
        </div>
      </section>
    )
  }

  return (
    <section className="card" style={{ maxWidth: 560, display: 'flex', flexDirection: 'column', gap: 14 }}>
      <h2 style={{ fontSize: 22, fontWeight: 700, margin: 0 }}>שיבוץ</h2>
      <p role="status" style={{ display: 'flex', alignItems: 'center', gap: 8, margin: 0 }}>
        <ClockIcon />
        מבצע שיבוץ… זה יכול לקחת כ-8 דקות על שבוע אמיתי, אפשר להשאיר את הדף הזה פתוח ברקע.
      </p>
      <ProgressBar elapsedSeconds={status.elapsed_seconds} ceilingSeconds={status.ceiling_seconds} />
      {status.elapsed_seconds !== null && (
        <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
          {status.elapsed_seconds.toFixed(0)} שניות
        </p>
      )}
    </section>
  )
}

export default SolveScreen
