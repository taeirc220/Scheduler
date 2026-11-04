// Typed fetch helpers for the backend (SPEC §2). Endpoints return `{ error: CODE }` for an
// expected "not ready yet" state (e.g. no upload); that's modeled here, not thrown as an
// exception -- only a genuine network/HTTP failure throws.

export interface Issue {
  severity: 'error' | 'warning'
  code: string
  row: number | null
  column: string | null
  student_id: string | null
  detail: string
  dropped: string | null
}

export interface ValidationSummary {
  student_count: number
  window_count: number
  option_count: number
  issues: Issue[]
  acknowledged: boolean
}

export type ApiResult<T> = T | { error: string }

export function isError<T>(result: ApiResult<T>): result is { error: string } {
  return typeof result === 'object' && result !== null && 'error' in result
}

async function asJson<T>(response: Response): Promise<T> {
  if (!response.ok && response.status !== 422) {
    throw new Error(`${response.status} ${response.statusText}`)
  }
  return response.json() as Promise<T>
}

export function uploadFile(file: File): Promise<ValidationSummary> {
  const body = new FormData()
  body.append('file', file)
  return fetch('/api/upload', { method: 'POST', body }).then(asJson<ValidationSummary>)
}

export function getValidation(): Promise<ApiResult<ValidationSummary>> {
  return fetch('/api/validation').then(asJson<ApiResult<ValidationSummary>>)
}

export function acknowledgeValidation(): Promise<ApiResult<ValidationSummary>> {
  return fetch('/api/validation/acknowledge', { method: 'POST' })
    .then(asJson<ApiResult<ValidationSummary>>)
}
