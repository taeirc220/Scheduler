import { useEffect, useState } from 'react'
import { getRequests, isError, type RequestsList, type StudentRequest, type ValidationSummary } from './api'
import DrivingTestsScreen from './screens/DrivingTestsScreen'
import RequestsScreen from './screens/RequestsScreen'
import ReviewScreen from './screens/ReviewScreen'
import SolveScreen from './screens/SolveScreen'
import UploadScreen from './screens/UploadScreen'
import ValidationScreen from './screens/ValidationScreen'
import WorkingHoursScreen from './screens/WorkingHoursScreen'

type Step = 'validation' | 'requests' | 'driving-tests' | 'working-hours' | 'solve' | 'review'

function App() {
  const [summary, setSummary] = useState<ValidationSummary | null>(null)
  const [step, setStep] = useState<Step>('validation')
  const [requests, setRequests] = useState<RequestsList | null>(null)
  const [requestsError, setRequestsError] = useState('')

  // Fetched right after upload (not gated on acknowledging the validation list, SPEC §2 step 2
  // vs step 3 -- this is just a display lookup, not entering the requests screen) so student
  // names are available to show instead of IDs everywhere, including the validation screen.
  useEffect(() => {
    if (summary === null) return
    getRequests()
      .then((result) => {
        if (isError(result)) {
          setRequestsError(result.error)
        } else {
          setRequestsError('')
          setRequests(result)
        }
      })
      .catch(() => setRequestsError('תקלת תקשורת עם השרת'))
  }, [summary])

  const studentNames: Record<string, string> = Object.fromEntries(
    (requests?.students ?? []).map((s) => [s.id, s.name]),
  )

  function handleRequestChange(updated: StudentRequest) {
    setRequests((current) => {
      if (current === null) return current
      return {
        students: current.students.map((s) => (s.id === updated.id ? updated : s)),
      }
    })
  }

  return (
    <main>
      <h1>שיבוץ שיעורי נהיגה</h1>
      {summary === null && (
        <UploadScreen
          onUploaded={(uploaded) => {
            setSummary(uploaded)
            setStep('validation')
          }}
        />
      )}
      {summary !== null && step === 'validation' && (
        <ValidationScreen
          summary={summary}
          studentNames={studentNames}
          onAcknowledged={(updated) => {
            setSummary(updated)
            setStep('requests')
          }}
        />
      )}
      {summary !== null && step === 'requests' && requestsError && (
        <p role="alert">לא ניתן לטעון את רשימת הבקשות: {requestsError}</p>
      )}
      {summary !== null && step === 'requests' && !requestsError && requests === null && (
        <p role="status">טוען בקשות…</p>
      )}
      {summary !== null && step === 'requests' && requests !== null && (
        <RequestsScreen
          requests={requests}
          onChange={handleRequestChange}
          onContinue={() => setStep('driving-tests')}
        />
      )}
      {summary !== null && step === 'driving-tests' && (
        <DrivingTestsScreen
          students={requests?.students ?? []}
          onContinue={() => setStep('working-hours')}
        />
      )}
      {summary !== null && step === 'working-hours' && (
        <WorkingHoursScreen onConfirmed={() => setStep('solve')} />
      )}
      {summary !== null && step === 'solve' && (
        <SolveScreen onDone={() => setStep('review')} />
      )}
      {summary !== null && step === 'review' && (
        <ReviewScreen studentNames={studentNames} students={requests?.students ?? []} />
      )}
    </main>
  )
}

export default App
