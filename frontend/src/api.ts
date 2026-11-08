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

// For the repair endpoints: a 404/422/502 is an expected outcome (unknown student, pin outside
// the service area, geocoding unavailable), not a bug -- modeled as { error } like everything
// else here, reading FastAPI's own `detail` field for the message.
async function asJsonOrError<T>(response: Response): Promise<ApiResult<T>> {
  if (!response.ok) {
    let detail = response.statusText
    try {
      const body: unknown = await response.json()
      if (typeof body === 'object' && body !== null && 'detail' in body) {
        const value = (body as { detail: unknown }).detail
        if (typeof value === 'string') detail = value
      }
    } catch {
      // keep statusText
    }
    return { error: detail }
  }
  return response.json() as Promise<T>
}

const jsonHeaders = { 'Content-Type': 'application/json' }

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

// --- Location status and repair (SPEC §8, H5) -----------------------------------------------

export interface Candidate {
  label: string
  lat: number
  lng: number
  confidence: number | null
}

export interface HomeStatus {
  status: 'verified' | 'flagged' | 'failed' | 'pinned' | 'overridden'
  outcome: string
  candidates: Candidate[]
  selected_index: number | null
  pin: [number, number] | null
  overridden: boolean
}

export interface PlaceStatus {
  text: string
  kind: 'SCHOOL' | 'MALL'
  status: 'verified' | 'unresolved'
}

export interface StudentLocationStatus {
  student_id: string
  home: HomeStatus | null
  places: PlaceStatus[]
}

export interface LocationsStatus {
  geocoding_error: string | null
  students: StudentLocationStatus[]
}

export function getValidationLocations(): Promise<ApiResult<LocationsStatus>> {
  return fetch('/api/validation/locations').then(asJson<ApiResult<LocationsStatus>>)
}

export function editHomeAddress(
  studentId: string,
  address: string,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/edit`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ address }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function selectHomeCandidate(
  studentId: string,
  candidateIndex: number,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/select`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ candidate_index: candidateIndex }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function setHomePin(
  studentId: string,
  lat: number,
  lng: number,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/pin`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ lat, lng }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function overrideHome(
  studentId: string,
  overridden: boolean,
): Promise<ApiResult<LocationsStatus>> {
  return fetch(`/api/validation/locations/${studentId}/home/override`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ overridden }),
  }).then(asJsonOrError<LocationsStatus>)
}

export function mapPlaceAlias(
  text: string,
  placeId: string,
): Promise<ApiResult<LocationsStatus>> {
  return fetch('/api/validation/locations/place/alias', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ text, place_id: placeId }),
  }).then(asJsonOrError<LocationsStatus>)
}

// --- Requests (SPEC §2 step 3, §6.3) ---------------------------------------------------------

export interface RequestWindow {
  index: number
  day: number
  start: number
  end: number
  places: string[]
  enabled: boolean
}

export interface StudentRequest {
  id: string
  name: string
  special_requests: string | null
  lesson_types: string[]
  windows: RequestWindow[]
}

export interface RequestsList {
  students: StudentRequest[]
}

export function getRequests(): Promise<ApiResult<RequestsList>> {
  return fetch('/api/requests').then(asJson<ApiResult<RequestsList>>)
}

export function setRequests(
  studentId: string,
  lessonTypes: string[],
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ lesson_types: lessonTypes }),
  }).then(asJsonOrError<StudentRequest>)
}

export function toggleWindow(
  studentId: string,
  index: number,
  enabled: boolean,
): Promise<ApiResult<StudentRequest>> {
  return fetch(`/api/requests/${studentId}/windows/${index}/toggle`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ enabled }),
  }).then(asJsonOrError<StudentRequest>)
}

// --- Working hours (SPEC §2 step 4, §5.1) ----------------------------------------------------

export interface WorkingHoursRange {
  start: number
  end: number
}

export interface WorkingHoursSummary {
  defaults: Record<string, WorkingHoursRange[]>
  friday_enabled: boolean
  friday_hours: WorkingHoursRange[]
  blocks: Record<string, WorkingHoursRange[]>
  working_hours: Record<string, WorkingHoursRange[]>
  confirmed: boolean
}

export function getWorkingHours(): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours').then(asJsonOrError<WorkingHoursSummary>)
}

export function setBlockedRanges(
  blocks: Record<number, WorkingHoursRange[]>,
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/blocks', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ blocks }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export function setFriday(
  enabled: boolean,
  hours: WorkingHoursRange[],
): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/friday', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ enabled, hours }),
  }).then(asJsonOrError<WorkingHoursSummary>)
}

export function confirmWorkingHours(): Promise<ApiResult<WorkingHoursSummary>> {
  return fetch('/api/working-hours/confirm', { method: 'POST' }).then(
    asJsonOrError<WorkingHoursSummary>,
  )
}
