import { useEffect, useState } from 'react'
import {
  editHomeAddress,
  getValidationLocations,
  isError,
  mapPlaceAlias,
  overrideHome,
  selectHomeCandidate,
  setHomePin,
  type ApiResult,
  type HomeStatus,
  type LocationsStatus,
  type PlaceStatus,
  type StudentLocationStatus,
} from '../api'
import StudentName from '../StudentName'

// A home at one of these statuses is schedulable (SPEC H5) and needs no repair UI.
const HOME_OK_STATUSES: HomeStatus['status'][] = ['verified', 'pinned', 'overridden']

function needsHomeRepair(home: HomeStatus | null): home is HomeStatus {
  return home !== null && !HOME_OK_STATUSES.includes(home.status)
}

interface RepairProps {
  onUpdated: (status: LocationsStatus) => void
}

function HomeRepair({ studentId, home, onUpdated }: RepairProps & {
  studentId: string
  home: HomeStatus
}) {
  const [address, setAddress] = useState('')
  const [lat, setLat] = useState('')
  const [lng, setLng] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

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
      ? 'Google מצא רק את העיר, לא את הרחוב. בדוק את שם הרחוב (למשל ב-Google Maps) ונסה שוב.'
      : 'דורש בדיקה (לא אומת במדויק)')
    : home.outcome === 'NO_RESULT'
      ? 'לא נמצאה כתובת מתאימה. נסה לכתוב רחוב, מספר ועיר.'
      : home.outcome === 'NO_ADDRESS'
        ? 'לא הוזנה כתובת'
        : 'תקלה בבדיקת הכתובת, נסה שוב'

  return (
    <div>
      <p>בית: {homeMessage}</p>
      {home.candidates.length > 0 && (
        <ul>
          {home.candidates.map((candidate, index) => (
            <li key={index}>
              {candidate.label || `${candidate.lat}, ${candidate.lng}`}
              {' '}({candidate.precision}){' '}
              {candidate.pickable ? (
                <button
                  disabled={busy}
                  onClick={() => void run(() => selectHomeCandidate(studentId, index))}
                >
                  בחר כתובת זו
                </button>
              ) : (
                <em>לא מדויק מספיק לבחירה</em>
              )}
            </li>
          ))}
        </ul>
      )}
      <div>
        <input
          value={address}
          onChange={(event) => setAddress(event.target.value)}
          placeholder="כתובת מתוקנת"
        />
        <button
          disabled={busy || !address}
          onClick={() => void run(() => editHomeAddress(studentId, address))}
        >
          בדוק כתובת מתוקנת
        </button>
      </div>
      <div>
        <input value={lat} onChange={(event) => setLat(event.target.value)} placeholder="קו רוחב" />
        <input value={lng} onChange={(event) => setLng(event.target.value)} placeholder="קו אורך" />
        <button
          disabled={busy || !lat || !lng}
          onClick={() => void run(() => setHomePin(studentId, Number(lat), Number(lng)))}
        >
          קבע מיקום על המפה (לפי קואורדינטות)
        </button>
      </div>
      <button disabled={busy} onClick={() => void run(() => overrideHome(studentId, true))}>
        אשר בכל זאת לשבוע זה (עקיפה)
      </button>
      {error && <p role="alert">{error}</p>}
    </div>
  )
}

function PlaceRepair({ place, onUpdated }: RepairProps & { place: PlaceStatus }) {
  const [placeId, setPlaceId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function handleMap() {
    setBusy(true)
    setError('')
    const result = await mapPlaceAlias(place.text, placeId)
    if (isError(result)) {
      setError(result.error)
    } else {
      onUpdated(result)
    }
    setBusy(false)
  }

  return (
    <div>
      <p>{place.kind === 'SCHOOL' ? 'בית ספר' : 'קניון'} לא מזוהה: {place.text}</p>
      <input
        value={placeId}
        onChange={(event) => setPlaceId(event.target.value)}
        placeholder="מזהה מקום קיים (Google place ID)"
      />
      <button disabled={busy || !placeId} onClick={() => void handleMap()}>
        שייך לכתובת שם קיים ברשימת המקומות
      </button>
      {error && <p role="alert">{error}</p>}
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
    return <p role="alert">לא ניתן לטעון את סטטוס הכתובות: {loadError}</p>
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

  if (problems.length === 0) {
    return <p>כל הכתובות ובתי הספר אומתו.</p>
  }

  return (
    <section>
      <h3>כתובות ומקומות שדורשים בדיקה ({problems.length})</h3>
      {problems.map((student) => (
        <div key={student.student_id}>
          <h4>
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
