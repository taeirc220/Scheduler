import { useEffect, useState } from 'react'

type BackendStatus = 'checking' | 'ok' | 'down'

function App() {
  const [status, setStatus] = useState<BackendStatus>('checking')

  useEffect(() => {
    fetch('/api/health')
      .then((response) => setStatus(response.ok ? 'ok' : 'down'))
      .catch(() => setStatus('down'))
  }, [])

  const label = {
    checking: 'בודק חיבור לשרת…',
    ok: 'השרת פעיל',
    down: 'אין חיבור לשרת',
  }[status]

  return (
    <main>
      <h1>שיבוץ שיעורי נהיגה</h1>
      <p role="status">{label}</p>
    </main>
  )
}

export default App
