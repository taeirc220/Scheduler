import { useEffect, useState } from 'react'
import {
  editHomeAddress,
  getPlaces,
  getValidationLocations,
  isError,
  mapPlaceAlias,
  matchPlace,
  overrideHome,
  searchPlace,
  selectHomeCandidate,
  setHomePin,
  type ApiResult,
  type Candidate,
  type HomeStatus,
  type LocationsStatus,
  type PlaceListEntry,
  type PlaceSearchCandidate,
  type PlaceStatus,
  type StudentLocationStatus,
} from '../api'
import { CheckIcon, MapPinIcon, WarningIcon } from '../Icon'
import MapPicker from '../MapPicker'
import StudentName from '../StudentName'

// A home at one of these statuses is schedulable (SPEC H5) and needs no repair UI.
const HOME_OK_STATUSES: HomeStatus['status'][] = ['verified', 'pinned', 'overridden']

function needsHomeRepair(home: HomeStatus | null): home is HomeStatus {
  return home !== null && !HOME_OK_STATUSES.includes(home.status)
}

interface RepairProps {
  onUpdated: (status: LocationsStatus) => void
}

/** The first pickable candidate is the recommended one: the geocoder already ranks its own
 * results, and only a street-address/premise-level result is pickable at all (SPEC §9), so the
 * first such candidate is also the best match it found. */
function isRecommended(candidate: Candidate, candidates: Candidate[]): boolean {
  if (!candidate.pickable) return false
  return candidates.findIndex((c) => c.pickable) === candidates.indexOf(candidate)
}

function CandidateRow({
  candidate,
  recommended,
  typedAddress,
  busy,
  onPick,
}: {
  candidate: Candidate
  recommended: boolean
  typedAddress: string | null
  busy: boolean
  onPick: () => void
}) {
  return (
    <li
      style={{
        display: 'flex', flexDirection: 'column', gap: 4, padding: '10px 12px',
        border: `1px solid ${recommended ? 'var(--color-primary)' : 'var(--color-border)'}`,
        borderRadius: 'var(--radius-sm)',
        background: recommended ? 'var(--color-primary-tint)' : 'var(--color-surface)',
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <MapPinIcon size={15} />
        <strong>{candidate.label || `${candidate.lat}, ${candidate.lng}`}</strong>
        <span className="badge badge-muted">{candidate.precision}</span>
        {recommended && <span className="badge badge-success">מומלץ</span>}
      </div>
      {typedAddress && (
        <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
          הכתובת שהוזנה: {typedAddress}
        </span>
      )}
      {candidate.pickable ? (
        <div>
          <button type="button" className="btn btn-primary btn-sm" disabled={busy} onClick={onPick}>
            בחר כתובת זו
          </button>
          <span style={{ marginInlineStart: 8, fontSize: 13, color: 'var(--color-text-muted)' }}>
            {recommended
              ? 'מומלץ: הרחוב והמספר תואמים את מה שהוזן'
              : 'אפשרות נוספת שנמצאה'}
          </span>
        </div>
      ) : (
        <span style={{ fontSize: 13, color: 'var(--color-warning)' }}>
          לא מדויק מספיק לבחירה (אין מספיק פירוט ברמת רחוב/מספר) -- בחירה תשבץ את התלמיד/ה
          במיקום לא מדויק
        </span>
      )}
    </li>
  )
}

function HomeRepair({ studentId, home, onUpdated }: RepairProps & {
  studentId: string
  home: HomeStatus
}) {
  const [address, setAddress] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [showMap, setShowMap] = useState(false)

  async function run(action: () => Promise<ApiResult<LocationsStatus>>) {
    setBusy(true)
    setError('')
    const result = await action()
    if (isError(result)) {
      setError(result.error)
    } else {
      onUpdated(result)
    }
    setBusy(false)
  }

  // SPEC §8/§9: "not found" is only the literal truth -- the geocoder returned nothing at all
  // (NO_RESULT) -- with a concrete suggestion, not a catch-all for every failure kind. A result
  // that came back but only at city level gets its own message too: no candidate shown below
  // could ever be picked, so the generic "needs checking" text would be misleading.
  const homeMessage = home.status === 'flagged'
    ? (home.only_city_level
      ? 'נמצאה רק העיר, לא הרחוב. בדוק/י את שם הרחוב (למשל ב-Google Maps) ונסה/י שוב.'
      : 'הכתובת דורשת בדיקה (לא אומתה במדויק)')
    : home.outcome === 'NO_RESULT'
      ? 'לא נמצאה כתובת מתאימה. נסה/י לכתוב רחוב, מספר ועיר.'
      : home.outcome === 'NO_ADDRESS'
        ? 'לא הוזנה כתובת'
        : 'תקלה בבדיקת הכתובת, נסה/י שוב'

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <WarningIcon size={16} />
        <strong>בית: {homeMessage}</strong>
      </div>

      {home.candidates.length > 0 && (
        <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 8 }}>
          {home.candidates.map((candidate, index) => (
            <CandidateRow
              key={index}
              candidate={candidate}
              recommended={isRecommended(candidate, home.candidates)}
              typedAddress={home.typed_address}
              busy={busy}
              onPick={() => void run(() => selectHomeCandidate(studentId, index))}
            />
          ))}
        </ul>
      )}

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
        <input
          value={address}
          onChange={(event) => setAddress(event.target.value)}
          placeholder="כתובת מתוקנת (רחוב, מספר, עיר)"
          style={{ flex: 1, minWidth: 220 }}
        />
        <button
          type="button" className="btn btn-secondary btn-sm"
          disabled={busy || !address}
          onClick={() => void run(() => editHomeAddress(studentId, address))}
        >
          בדוק כתובת מתוקנת
        </button>
      </div>

      <div>
        <button type="button" className="btn btn-text btn-sm" onClick={() => setShowMap((v) => !v)}>
          {showMap ? 'הסתר מפה' : 'סמן מיקום על מפה'}
        </button>
        {showMap && (
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
            <MapPicker
              pin={home.pin}
              onPick={(lat, lng) => void run(() => setHomePin(studentId, lat, lng))}
            />
            <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
              לחיצה על המפה קובעת את מיקום הבית במדויק, גם אם הכתובת לא נמצאה.
            </span>
          </div>
        )}
      </div>

      <div>
        <button type="button" className="btn btn-danger btn-sm" disabled={busy} onClick={() => void run(() => overrideHome(studentId, true))}>
          אשר בכל זאת לשבוע זה
        </button>
        <span style={{ marginInlineStart: 8, fontSize: 13, color: 'var(--color-text-muted)' }}>
          התלמיד/ה ישובץ/תשובץ, אבל זמני הנסיעה אליו/ה עשויים להיות לא מדויקים
        </span>
      </div>

      <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
        אם לא נבחר, לא נבדק מיקום ולא תוקן: התלמיד/ה הזה לא ישובץ השבוע.
      </p>

      {error && <p role="alert" className="banner banner-danger">{error}</p>}
    </div>
  )
}

/** SPEC §5.2/§8 (redesigned 2026-11-28, instructor report): the instructor can't reasonably
 * type a raw Google place ID. Two ways to fix an unresolved school/mall/meeting-point text
 * instead, both picking an actual place, never an ID: choose one already in the Places list
 * (`mapPlaceAlias`, unchanged endpoint), or search by name/address and pick a match
 * (`matchPlace`, which adds it as a new Places entry or an alias of an existing one,
 * whichever applies). */
function PlaceRepair({ place, onUpdated, label }: RepairProps & {
  place: PlaceStatus
  label?: string
}) {
  const [existingPlaces, setExistingPlaces] = useState<PlaceListEntry[] | null>(null)
  const [selectedPlaceId, setSelectedPlaceId] = useState('')
  const [query, setQuery] = useState('')
  const [searching, setSearching] = useState(false)
  const [candidates, setCandidates] = useState<PlaceSearchCandidate[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    void getPlaces().then((result) => {
      if (!isError(result)) setExistingPlaces(result.places)
    })
  }, [])

  async function handleUseExisting() {
    if (!selectedPlaceId) return
    setBusy(true)
    setError('')
    const result = await mapPlaceAlias(place.text, selectedPlaceId)
    if (isError(result)) {
      setError(result.error)
    } else {
      onUpdated(result)
    }
    setBusy(false)
  }

  async function handleSearch() {
    if (!query.trim()) return
    setSearching(true)
    setError('')
    const result = await searchPlace(query.trim())
    if (isError(result)) {
      setError(result.error)
      setCandidates(null)
    } else {
      setCandidates(result.candidates)
    }
    setSearching(false)
  }

  async function handlePickCandidate(candidate: PlaceSearchCandidate) {
    setBusy(true)
    setError('')
    const result = await matchPlace(place.text, candidate.place_id, candidate.label)
    if (isError(result)) {
      setError(result.error)
    } else {
      onUpdated(result)
    }
    setBusy(false)
  }

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <WarningIcon size={16} />
        <strong>{label ?? (place.kind === 'SCHOOL' ? 'בית ספר' : 'קניון')} לא מזוהה: {place.text}</strong>
      </div>

      {existingPlaces !== null && existingPlaces.length > 0 && (
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <select
            value={selectedPlaceId}
            onChange={(event) => setSelectedPlaceId(event.target.value)}
            style={{ flex: 1, minWidth: 220 }}
          >
            <option value="">-- בחר/י מקום קיים ברשימה --</option>
            {existingPlaces.map((entry) => (
              <option key={entry.place_id} value={entry.place_id}>
                {entry.aliases[0] ?? entry.address} ({entry.address})
              </option>
            ))}
          </select>
          <button
            type="button" className="btn btn-secondary btn-sm"
            disabled={busy || !selectedPlaceId}
            onClick={() => void handleUseExisting()}
          >
            שייך למקום הנבחר
          </button>
        </div>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="חיפוש לפי שם או כתובת"
            style={{ flex: 1, minWidth: 220 }}
          />
          <button
            type="button" className="btn btn-secondary btn-sm"
            disabled={searching || !query.trim()}
            onClick={() => void handleSearch()}
          >
            חיפוש
          </button>
        </div>
        {candidates !== null && (
          candidates.length === 0 ? (
            <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>לא נמצאו תוצאות</span>
          ) : (
            <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 6 }}>
              {candidates.map((candidate) => (
                <li
                  key={candidate.place_id}
                  style={{
                    display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap',
                    padding: '8px 10px', border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-sm)',
                  }}
                >
                  <MapPinIcon size={14} />
                  <span style={{ flex: 1 }}>{candidate.label}</span>
                  <button
                    type="button" className="btn btn-primary btn-sm" disabled={busy}
                    onClick={() => void handlePickCandidate(candidate)}
                  >
                    בחר/י תוצאה זו
                  </button>
                </li>
              ))}
            </ul>
          )
        )}
      </div>

      {error && <p role="alert" className="banner banner-danger">{error}</p>}
    </div>
  )
}

interface LocationsRepairProps {
  onStatus?: (status: LocationsStatus) => void
  studentNames: Record<string, string>
}

function LocationsRepair({ onStatus, studentNames }: LocationsRepairProps) {
  const [status, setStatus] = useState<LocationsStatus | null>(null)
  const [loadError, setLoadError] = useState('')

  useEffect(() => {
    void getValidationLocations().then((result) => {
      if (isError(result)) {
        setLoadError(result.error)
      } else {
        setStatus(result)
        onStatus?.(result)
      }
    })
    // onStatus is only read once, right after the first successful load -- not re-run on every
    // parent re-render just because it passed a new inline closure.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  function handleUpdated(updated: LocationsStatus) {
    setStatus(updated)
    onStatus?.(updated)
  }

  if (loadError) {
    return <p role="alert" className="banner banner-danger">לא ניתן לטעון את סטטוס הכתובות: {loadError}</p>
  }
  if (status === null) {
    return <p role="status">בודק כתובות ובתי ספר…</p>
  }
  if (status.geocoding_error) {
    // The blocking message itself is ValidationScreen's job (it also disables the continue
    // button) -- this component just stays out of the way once that's showing.
    return null
  }

  const problems: StudentLocationStatus[] = status.students.filter(
    (student) =>
      needsHomeRepair(student.home) || student.places.some((place) => place.status !== 'verified'),
  )
  // SPEC §6.7/§8 (added 2026-11-28, instructor report): shown here, before Solve, like any
  // other unresolved place -- not only as a post-solve failure alert once an internal test is
  // actually entered on the Tests screen.
  const meetingPointNeedsRepair = status.meeting_point !== null
    && status.meeting_point.status !== 'verified'

  if (problems.length === 0 && !meetingPointNeedsRepair) {
    return (
      <p className="banner banner-success">
        <CheckIcon />
        כל הכתובות ובתי הספר אומתו.
      </p>
    )
  }

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <h3 style={{ fontSize: 16, fontWeight: 700 }}>
        כתובות ומקומות שדורשים בדיקה ({problems.length + (meetingPointNeedsRepair ? 1 : 0)})
      </h3>
      {meetingPointNeedsRepair && status.meeting_point && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <h4 style={{ margin: 0, fontSize: 15 }}>נקודת מפגש לטסט פנימי</h4>
          <PlaceRepair place={status.meeting_point} onUpdated={handleUpdated} label="נקודת המפגש" />
        </div>
      )}
      {problems.map((student) => (
        <div key={student.student_id} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <h4 style={{ margin: 0, fontSize: 15 }}>
            <StudentName id={student.student_id} names={studentNames} />
          </h4>
          {needsHomeRepair(student.home) && (
            <HomeRepair
              studentId={student.student_id}
              home={student.home}
              onUpdated={handleUpdated}
            />
          )}
          {student.places
            .filter((place) => place.status !== 'verified')
            .map((place) => (
              <PlaceRepair key={place.text} place={place} onUpdated={handleUpdated} />
            ))}
        </div>
      ))}
    </section>
  )
}

export default LocationsRepair
