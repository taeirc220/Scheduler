import { useState } from 'react'
import UploadScreen from './screens/UploadScreen'
import ValidationScreen from './screens/ValidationScreen'
import type { ValidationSummary } from './api'

function App() {
  const [summary, setSummary] = useState<ValidationSummary | null>(null)
  const [acknowledged, setAcknowledged] = useState(false)

  return (
    <main>
      <h1>שיבוץ שיעורי נהיגה</h1>
      {summary === null && <UploadScreen onUploaded={setSummary} />}
      {summary !== null && !acknowledged && (
        <ValidationScreen
          summary={summary}
          onAcknowledged={(updated) => {
            setSummary(updated)
            setAcknowledged(true)
          }}
        />
      )}
      {summary !== null && acknowledged && (
        <p role="status">
          הרשימה אושרה עבור {summary.student_count} תלמידים. (מסך הבקשות מגיע בשלב הבא)
        </p>
      )}
    </main>
  )
}

export default App
