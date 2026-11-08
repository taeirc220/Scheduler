import { useEffect, useState } from 'react'
import { getSolveStatus, isError, startSolve, type SolveStatus } from '../api'
import { solveErrorMessage } from '../solveErrorLabels'

interface SolveScreenProps {
  onDone: () => void
}

const POLL_INTERVAL_MS = 500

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
      <section>
        <h2>שיבוץ</h2>
        <p role="alert">לא ניתן לבצע את השיבוץ: {error}</p>
        <button onClick={() => void handleSolve()}>ניסיון חוזר</button>
      </section>
    )
  }

  if (status === null) {
    return (
      <section>
        <h2>שיבוץ</h2>
        <p>ההגדרות אושרו. לחיצה על הכפתור תתחיל את תהליך השיבוץ.</p>
        <button onClick={() => void handleSolve()}>בצע שיבוץ</button>
      </section>
    )
  }

  if (status.status === 'error') {
    return (
      <section>
        <h2>שיבוץ</h2>
        <p role="alert">{solveErrorMessage(status.error ?? '')}</p>
        <button onClick={() => void handleSolve()}>ניסיון חוזר</button>
      </section>
    )
  }

  return (
    <section>
      <h2>שיבוץ</h2>
      <p role="status">
        מבצע שיבוץ… {status.elapsed_seconds !== null && `(${status.elapsed_seconds.toFixed(0)} שניות)`}
      </p>
    </section>
  )
}

export default SolveScreen
