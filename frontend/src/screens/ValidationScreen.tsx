import { useState } from 'react'
import {
  acknowledgeValidation,
  isError,
  type Issue,
  type LocationsStatus,
  type ValidationSummary,
} from '../api'
import { geocodingErrorMessage } from '../geocodingErrorLabels'
import { issueLabel } from '../issueLabels'
import StudentName from '../StudentName'
import LocationsRepair from './LocationsRepair'

interface ValidationScreenProps {
  summary: ValidationSummary
  studentNames: Record<string, string>
  onAcknowledged: (summary: ValidationSummary) => void
}

function IssueRow({ issue, studentNames }: { issue: Issue; studentNames: Record<string, string> }) {
  const parts = [issueLabel(issue.code)]
  if (issue.row !== null) parts.push(`שורה ${issue.row}`)
  if (issue.detail) parts.push(issue.detail)
  return (
    <li>
      {parts.join(' · ')}
      {issue.student_id !== null && (
        <>
          {' · '}
          <StudentName id={issue.student_id} names={studentNames} />
        </>
      )}
    </li>
  )
}

function ValidationScreen({ summary, studentNames, onAcknowledged }: ValidationScreenProps) {
  const [acknowledging, setAcknowledging] = useState(false)
  const [errorMessage, setErrorMessage] = useState('')
  // SPEC §8: if geocoding couldn't run at all (no key, quota, network -- the provider itself
  // failed, not one student's own address), continuing to Requests/Solve is blocked here, not
  // just left to fail later at solve time.
  const [geocodingError, setGeocodingError] = useState<string | null>(null)

  async function handleAcknowledge() {
    if (summary.acknowledged) {
      onAcknowledged(summary) // already acknowledged -- just move on, no need to call again
      return
    }
    setAcknowledging(true)
    setErrorMessage('')
    try {
      const result = await acknowledgeValidation()
      if (isError(result)) {
        setErrorMessage('לא ניתן לאשר כרגע את הרשימה. נסה להעלות את הקובץ מחדש.')
      } else {
        onAcknowledged(result)
      }
    } catch {
      setErrorMessage('האישור נכשל. נסה שוב.')
    } finally {
      setAcknowledging(false)
    }
  }

  function handleLocationsStatus(status: LocationsStatus) {
    setGeocodingError(status.geocoding_error)
  }

  const errors = summary.issues.filter((issue) => issue.severity === 'error')
  const warnings = summary.issues.filter((issue) => issue.severity === 'warning')

  return (
    <section>
      <h2>בדיקת הקובץ</h2>
      <p>
        {summary.student_count} תלמידים, {summary.window_count} חלונות זמינות,{' '}
        {summary.option_count} אפשרויות.
      </p>

      {summary.issues.length === 0 && <p>לא נמצאו בעיות בקובץ.</p>}

      {errors.length > 0 && (
        <div role="alert">
          <h3>שגיאות ({errors.length})</h3>
          <ul>
            {errors.map((issue, index) => (
              <IssueRow key={index} issue={issue} studentNames={studentNames} />
            ))}
          </ul>
        </div>
      )}

      {warnings.length > 0 && (
        <div>
          <h3>אזהרות ({warnings.length})</h3>
          <ul>
            {warnings.map((issue, index) => (
              <IssueRow key={index} issue={issue} studentNames={studentNames} />
            ))}
          </ul>
        </div>
      )}

      <LocationsRepair onStatus={handleLocationsStatus} studentNames={studentNames} />

      {geocodingError && (
        <div role="alert">
          <p>{geocodingErrorMessage(geocodingError)}</p>
          <p>
            <small>קוד טכני: {geocodingError}</small>
          </p>
        </div>
      )}

      <button
        onClick={() => void handleAcknowledge()}
        disabled={acknowledging || geocodingError !== null}
      >
        {summary.acknowledged ? 'הרשימה אושרה — להמשיך' : 'קראתי את הרשימה, אפשר להמשיך'}
      </button>
      {errorMessage && <p role="alert">{errorMessage}</p>}
    </section>
  )
}

export default ValidationScreen
