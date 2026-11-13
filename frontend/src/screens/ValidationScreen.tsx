import { useState } from 'react'
import {
  acknowledgeValidation,
  isError,
  type Issue,
  type LocationsStatus,
  type ValidationSummary,
} from '../api'
import { geocodingErrorMessage } from '../geocodingErrorLabels'
import { CheckIcon, WarningIcon } from '../Icon'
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
    <section style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
      <div>
        <h2 style={{ fontSize: 22, fontWeight: 700 }}>בדיקת הקובץ</h2>
        <p style={{ color: 'var(--color-text-muted)' }}>
          {summary.student_count} תלמידים, {summary.window_count} חלונות זמינות,{' '}
          {summary.option_count} אפשרויות.
        </p>
      </div>

      {summary.issues.length === 0 && (
        <p className="banner banner-success">
          <CheckIcon />
          לא נמצאו בעיות בקובץ.
        </p>
      )}

      {errors.length > 0 && (
        <div className="banner banner-danger" style={{ alignItems: 'flex-start' }}>
          <WarningIcon />
          <div>
            <strong>שגיאות ({errors.length})</strong>
            <ul style={{ marginBottom: 0 }}>
              {errors.map((issue, index) => (
                <IssueRow key={index} issue={issue} studentNames={studentNames} />
              ))}
            </ul>
          </div>
        </div>
      )}

      {warnings.length > 0 && (
        <div className="banner banner-warning" style={{ alignItems: 'flex-start' }}>
          <WarningIcon />
          <div>
            <strong>אזהרות ({warnings.length})</strong>
            <ul style={{ marginBottom: 0 }}>
              {warnings.map((issue, index) => (
                <IssueRow key={index} issue={issue} studentNames={studentNames} />
              ))}
            </ul>
          </div>
        </div>
      )}

      <LocationsRepair onStatus={handleLocationsStatus} studentNames={studentNames} />

      {geocodingError && (
        <div className="banner banner-danger" style={{ alignItems: 'flex-start' }}>
          <WarningIcon />
          <div>
            <p style={{ margin: 0 }}>{geocodingErrorMessage(geocodingError)}</p>
            <p style={{ margin: 0, fontSize: 12, color: 'var(--color-text-muted)' }}>
              קוד טכני: {geocodingError}
            </p>
          </div>
        </div>
      )}

      <div>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => void handleAcknowledge()}
          disabled={acknowledging || geocodingError !== null}
        >
          {summary.acknowledged ? 'הרשימה אושרה -- להמשיך' : 'קראתי את הרשימה, אפשר להמשיך'}
        </button>
      </div>
      {errorMessage && <p role="alert" className="banner banner-danger">{errorMessage}</p>}
    </section>
  )
}

export default ValidationScreen
