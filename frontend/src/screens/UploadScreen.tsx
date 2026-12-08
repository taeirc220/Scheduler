import { useRef, useState } from 'react'
import { uploadFile, type ValidationSummary } from '../api'
import { UploadIcon } from '../Icon'

interface UploadScreenProps {
  onUploaded: (summary: ValidationSummary) => void
}

function UploadScreen({ onUploaded }: UploadScreenProps) {
  const [status, setStatus] = useState<'idle' | 'uploading' | 'error'>('idle')
  const [errorMessage, setErrorMessage] = useState('')
  const [dragOver, setDragOver] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)

  async function handleFile(file: File) {
    setStatus('uploading')
    setErrorMessage('')
    try {
      const summary = await uploadFile(file)
      onUploaded(summary)
    } catch (err) {
      setStatus('error')
      // SPEC §2 step 1 (fixed 2026-12-08, instructor report): the real reason, not one generic
      // message for every cause -- a dead server looks nothing like a corrupt file.
      setErrorMessage(
        err instanceof Error && err.message === 'NETWORK_ERROR'
          ? 'לא ניתן להתחבר לשרת. ודא שהשרת פועל ונסה שוב.'
          : `העלאת הקובץ נכשלה: ${err instanceof Error ? err.message : 'שגיאה לא ידועה'}`,
      )
    }
  }

  const busy = status === 'uploading'

  return (
    <section className="card" style={{ maxWidth: 560 }}>
      <h2 style={{ fontSize: 22, fontWeight: 700, marginTop: 0 }}>העלאת קובץ זמינות</h2>
      <p style={{ color: 'var(--color-text-muted)' }}>
        גרור/י לכאן את קובץ ה-Excel שהתקבל מהאתר (כפתור ייבוא ומיון), או בחר/י אותו מהמחשב.
      </p>

      <div
        role="button"
        tabIndex={0}
        aria-disabled={busy}
        onClick={() => !busy && inputRef.current?.click()}
        onKeyDown={(event) => {
          if (!busy && (event.key === 'Enter' || event.key === ' ')) inputRef.current?.click()
        }}
        onDragOver={(event) => {
          event.preventDefault()
          if (!busy) setDragOver(true)
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(event) => {
          event.preventDefault()
          setDragOver(false)
          const file = event.dataTransfer.files?.[0]
          if (file && !busy) void handleFile(file)
        }}
        style={{
          border: `2px dashed ${dragOver ? 'var(--color-primary)' : 'var(--color-border)'}`,
          borderRadius: 'var(--radius-md)',
          background: dragOver ? 'var(--color-primary-tint)' : 'var(--color-bg)',
          padding: '40px 20px',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          gap: 10,
          cursor: busy ? 'default' : 'pointer',
          opacity: busy ? 0.6 : 1,
        }}
      >
        <UploadIcon size={32} />
        <strong>לחץ/י לבחירת קובץ, או גרור/י אותו לכאן</strong>
        <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>קובץ Excel (.xlsx) בלבד</span>
        <input
          ref={inputRef}
          type="file"
          accept=".xlsx"
          onChange={(event) => {
            const file = event.target.files?.[0]
            if (file) void handleFile(file)
          }}
          disabled={busy}
          style={{ display: 'none' }}
        />
      </div>

      {busy && <p role="status" style={{ marginTop: 16 }}>מעלה ומנתח את הקובץ…</p>}
      {status === 'error' && (
        <p role="alert" className="banner banner-danger" style={{ marginTop: 16 }}>
          {errorMessage}
        </p>
      )}
    </section>
  )
}

export default UploadScreen
