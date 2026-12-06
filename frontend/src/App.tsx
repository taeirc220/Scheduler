import { useEffect, useState } from 'react'
import { getRequests, isError, type RequestsList, type StudentRequest, type ValidationSummary } from './api'
import DrivingTestsScreen from './screens/DrivingTestsScreen'
import MessagesScreen from './screens/MessagesScreen'
import RequestsScreen from './screens/RequestsScreen'
import ReviewScreen from './screens/ReviewScreen'
import SolveScreen from './screens/SolveScreen'
import UploadScreen from './screens/UploadScreen'
import ValidationScreen from './screens/ValidationScreen'
import WorkingHoursScreen from './screens/WorkingHoursScreen'
import StepIndicator from './StepIndicator'
import type { StepIndex } from './steps'

type Step =
  | 'validation' | 'requests' | 'driving-tests' | 'working-hours' | 'solve' | 'review' | 'messages'

const STEP_INDEX: Record<Step, StepIndex> = {
  validation: 1, requests: 2, 'driving-tests': 3, 'working-hours': 4, solve: 5, review: 6,
  messages: 7,
}
// Reverse of STEP_INDEX, for the step indicator's "go back" clicks -- index 0 (upload) has no
// entry: starting over means a fresh upload, not a step this bar can jump back to.
const STEP_FOR_INDEX: Record<number, Step> = {
  1: 'validation', 2: 'requests', 3: 'driving-tests', 4: 'working-hours', 5: 'solve', 6: 'review',
  7: 'messages',
}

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

  const currentStepIndex: StepIndex = summary === null ? 0 : STEP_INDEX[step]

  return (
    <main>
      <h1 style={{ padding: '24px 24px 0' }}>שיבוץ שיעורי נהיגה</h1>
      <StepIndicator
        current={currentStepIndex}
        onNavigate={(index) => {
          const target = STEP_FOR_INDEX[index]
          if (target) setStep(target)
        }}
      />
      <div style={{ padding: 24 }}>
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
          onBack={() => setStep('validation')}
        />
      )}
      {summary !== null && step === 'driving-tests' && (
        <DrivingTestsScreen
          students={requests?.students ?? []}
          onContinue={() => setStep('working-hours')}
          onBack={() => setStep('requests')}
        />
      )}
      {summary !== null && step === 'working-hours' && (
        <WorkingHoursScreen onConfirmed={() => setStep('solve')} onBack={() => setStep('driving-tests')} />
      )}
      {summary !== null && step === 'solve' && (
        <SolveScreen onDone={() => setStep('review')} />
      )}
      {summary !== null && step === 'review' && (
        <ReviewScreen
          studentNames={studentNames}
          students={requests?.students ?? []}
          onContinue={() => setStep('messages')}
        />
      )}
      {summary !== null && step === 'messages' && (
        <MessagesScreen onBack={() => setStep('review')} />
      )}
      </div>
    </main>
  )
}

export default App
