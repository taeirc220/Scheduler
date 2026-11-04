import { useState } from 'react'
import UploadScreen from './screens/UploadScreen'
import type { ValidationSummary } from './api'

function App() {
  const [summary, setSummary] = useState<ValidationSummary | null>(null)

  return (
    <main>
      <h1>שיבוץ שיעורי נהיגה</h1>
      {summary === null ? (
        <UploadScreen onUploaded={setSummary} />
      ) : (
        <p role="status">
          הקובץ נותח: {summary.student_count} תלמידים, {summary.window_count} חלונות זמינות,{' '}
          {summary.issues.length} בעיות. (מסך הבדיקה מגיע בשלב הבא)
        </p>
      )}
    </main>
  )
}

export default App
