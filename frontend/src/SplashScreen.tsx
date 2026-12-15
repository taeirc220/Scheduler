import { useEffect, useState } from 'react'
import { CrownIcon } from './Icon'

// Fun splash screen (design pass, added 2026-12-15): shown at most once per day, remembered
// by date in localStorage, wrapped in try/catch since a private-mode/disabled localStorage
// must never block the app -- worst case it just shows again.
const STORAGE_KEY = 'scheduler_splash_last_shown_date'
const FADE_MS = 500
const REDUCED_MOTION_MS = 2000

function today(): string {
  return new Date().toDateString()
}

function alreadyShownToday(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEY) === today()
  } catch {
    return false
  }
}

function markShownToday(): void {
  try {
    localStorage.setItem(STORAGE_KEY, today())
  } catch {
    // localStorage unavailable -- nothing to do, the splash just shows again next time
  }
}

function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch {
    return false
  }
}

function SplashScreen() {
  const [visible, setVisible] = useState(() => !alreadyShownToday())
  const [fading, setFading] = useState(false)
  const [reducedMotion] = useState(prefersReducedMotion)

  function finish() {
    setFading((already) => {
      if (already) return already
      markShownToday()
      window.setTimeout(() => setVisible(false), FADE_MS)
      return true
    })
  }

  useEffect(() => {
    if (!visible || !reducedMotion) return undefined
    const timer = window.setTimeout(finish, REDUCED_MOTION_MS)
    return () => window.clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps -- finish is stable enough here
  }, [visible, reducedMotion])

  if (!visible) return null

  return (
    <div
      role="button"
      tabIndex={0}
      aria-label="דלג על מסך הפתיחה"
      onClick={finish}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') finish()
      }}
      style={{
        position: 'fixed', inset: 0, zIndex: 9999, background: '#000', overflow: 'hidden',
        cursor: 'pointer', opacity: fading ? 0 : 1, transition: `opacity ${FADE_MS}ms ease`,
      }}
    >
      {reducedMotion ? (
        <img
          src="/splash/splash_poster.jpg" alt=""
          style={{
            position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover',
          }}
        />
      ) : (
        <video
          autoPlay muted playsInline
          poster="/splash/splash_poster.jpg"
          onEnded={finish}
          onError={finish}
          style={{
            position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover',
          }}
        >
          <source src="/splash/splash.mp4" type="video/mp4" />
        </video>
      )}
      <div
        style={{
          position: 'absolute', top: '50%', insetInlineStart: '50%',
          transform: 'translate(-50%, -50%)', textAlign: 'center', color: '#fff',
          padding: '28px 36px', borderRadius: 18, background: 'rgba(0, 0, 0, 0.38)',
          textShadow: '0 2px 14px rgba(0, 0, 0, 0.7)', maxWidth: '90vw',
        }}
      >
        <div style={{ fontSize: 22, fontWeight: 500, marginBottom: 10 }}>המלך ריי מציג:</div>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 12 }}>
          <CrownIcon size={38} />
          <span style={{ fontSize: 38, fontWeight: 700 }}>מערכת שיעורי נהיגה</span>
        </div>
      </div>
      <button
        type="button"
        onClick={finish}
        style={{
          position: 'absolute', bottom: 24, insetInlineEnd: 24, zIndex: 1,
          padding: '8px 20px', borderRadius: 999, border: '1px solid rgba(255, 255, 255, 0.5)',
          background: 'rgba(0, 0, 0, 0.45)', color: '#fff', fontSize: 14, cursor: 'pointer',
        }}
      >
        דלג
      </button>
    </div>
  )
}

export default SplashScreen
