import { useRef, useState } from 'react'
import { uploadFile, type ValidationSummary } from '../api'

interface UploadScreenProps {
  onUploaded: (summary: ValidationSummary) => void
}

function UploadScreen({ onUploaded }: UploadScreenProps) {
  const [status, setStatus] = useState<'idle' | 'uploading' | 'error'>('idle')
  const [errorMessage, setErrorMessage] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)

  async function handleFile(file: File) {
    setStatus('uploading')
    setErrorMessage('')
    try {
      const summary = await uploadFile(file)
      onUploaded(summary)
    } catch {
      setStatus('error')
      setErrorMessage('העלאת הקובץ נכשלה. ודא שזהו קובץ Excel תקין ונסה שוב.')
    }
  }

  return (
    <section>
      <h2>העלאת קובץ זמינות</h2>
      <p>בחר את קובץ ה-Excel שהתקבל מהאתר (כפתור ייבוא ומיון).</p>
      <input
        ref={inputRef}
        type="file"
        accept=".xlsx"
        onChange={(event) => {
          const file = event.target.files?.[0]
          if (file) void handleFile(file)
        }}
        disabled={status === 'uploading'}
      />
      {status === 'uploading' && <p role="status">מעלה ומנתח את הקובץ…</p>}
      {status === 'error' && <p role="alert">{errorMessage}</p>}
    </section>
  )
}

export default UploadScreen
