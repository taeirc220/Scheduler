import { useEffect, useRef, useState } from 'react'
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
} from '../api'
import { CheckIcon, MapPinIcon, WarningIcon } from '../Icon'
import MapPicker from '../MapPicker'
import StudentName from '../StudentName'

// A home at one of these statuses is schedulable (SPEC H5) and needs no repair UI.
const HOME_OK_STATUSES: HomeStatus['status'][] = ['verified', 'pinned', 'overridden']

function homeNeedsRepair(home: HomeStatus | null): home is HomeStatus {
  return home !== null && !HOME_OK_STATUSES.includes(home.status)
}

// A resolved home's own display address: the candidate it actually settled on, falling back to
// the text that was geocoded -- there's no separate "resolved address" field, since a verified
// home is just a home whose selected candidate (or pin, or override) was good enough.
function homeDisplayAddress(home: HomeStatus): string {
  const picked = home.selected_index !== null ? home.candidates[home.selected_index] : undefined
  return picked?.label ?? home.typed_address ?? (home.pin ? 'מיקום סומן על מפה' : 'אושר ידנית')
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
  busy,
  onPick,
}: {
  candidate: Candidate
  recommended: boolean
  busy: boolean
  onPick: () => void
}) {
  return (
    <li
      style={{
        display: 'flex', flexDirection: 'column', gap: 6, padding: '14px 16px',
        border: `1.5px solid ${recommended ? 'var(--color-primary)' : 'var(--color-border)'}`,
        borderRadius: 'var(--radius-md)',
        background: recommended ? 'var(--color-primary-tint)' : 'var(--color-surface)',
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <MapPinIcon size={15} />
        <strong>{candidate.label || `${candidate.lat}, ${candidate.lng}`}</strong>
        <span className="badge badge-muted">{candidate.precision}</span>
        {recommended && <span className="badge badge-primary">מומלץ</span>}
      </div>
      {candidate.pickable ? (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <button
            type="button"
            className={recommended ? 'btn btn-primary' : 'btn btn-secondary btn-sm'}
            disabled={busy}
            onClick={onPick}
          >
            בחר כתובת זו
          </button>
          <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
            {recommended
              ? 'הרחוב והמספר תואמים את מה שהוזן'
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
  // could ever be picked, so the generic "needs checking" text would be misleading. Reopened via
  // "שינוי" on an already-resolved home (SPEC's redesign) gets its own, calmer message.
  const homeMessage = HOME_OK_STATUSES.includes(home.status)
    ? 'הכתובת הזו כבר אושרה לשבוע זה. אפשר לבדוק כתובת אחרת אם צריך.'
    : home.status === 'flagged'
      ? (home.only_city_level
        ? 'נמצאה רק העיר, לא הרחוב. בדוק/י את שם הרחוב (למשל ב-Google Maps) ונסה/י שוב.'
        : 'הכתובת דורשת בדיקה (לא אומתה במדויק)')
      : home.outcome === 'NO_RESULT'
        ? 'לא נמצאה כתובת מתאימה. נסה/י לכתוב רחוב, מספר ועיר.'
        : home.outcome === 'NO_ADDRESS'
          ? 'לא הוזנה כתובת'
          : 'תקלה בבדיקת הכתובת, נסה/י שוב'

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <WarningIcon size={16} />
        <p style={{ margin: 0, fontSize: 14, color: 'var(--color-text-muted)' }}>{homeMessage}</p>
      </div>

      {home.candidates.length > 0 && (
        <ul style={{ margin: 0, padding: 0, listStyle: 'none', display: 'flex', flexDirection: 'column', gap: 8 }}>
          {home.candidates.map((candidate, index) => (
            <CandidateRow
              key={index}
              candidate={candidate}
              recommended={isRecommended(candidate, home.candidates)}
              busy={busy}
              onPick={() => void run(() => selectHomeCandidate(studentId, index))}
            />
          ))}
        </ul>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {home.typed_address && (
          <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
            הכתובת שהוזנה: {home.typed_address}
          </span>
        )}
        <label className="field-label" htmlFor={`address-fix-${studentId}`}>כתובת מתוקנת</label>
        <input
          id={`address-fix-${studentId}`}
          value={address}
          onChange={(event) => setAddress(event.target.value)}
          placeholder="רחוב, מספר, עיר"
          style={{ width: '100%', fontSize: 16, padding: '14px 16px' }}
        />
        <div>
          <button
            type="button" className="btn btn-primary"
            disabled={busy || !address}
            onClick={() => void run(() => editHomeAddress(studentId, address))}
          >
            בדוק כתובת מתוקנת
          </button>
        </div>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 16, flexWrap: 'wrap' }}>
        <button type="button" className="btn btn-text btn-sm" onClick={() => setShowMap((v) => !v)}>
          {showMap ? 'הסתר מפה' : 'סמן מיקום על מפה'}
        </button>
        <button
          type="button" className="btn btn-text btn-sm"
          style={{ color: 'var(--color-text-muted)' }}
          disabled={busy}
          onClick={() => void run(() => overrideHome(studentId, true))}
        >
          אשר בכל זאת לשבוע זה (זמני נסיעה עשויים להיות לא מדויקים)
        </button>
      </div>
      {showMap && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <MapPicker
            pin={home.pin}
            onPick={(lat, lng) => void run(() => setHomePin(studentId, lat, lng))}
          />
          <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>
            לחיצה על המפה קובעת את מיקום הבית במדויק, גם אם הכתובת לא נמצאה.
          </span>
        </div>
      )}

      {!HOME_OK_STATUSES.includes(home.status) && (
        <p style={{ margin: 0, fontSize: 13, color: 'var(--color-text-muted)' }}>
          אם לא נבחר, לא נבדק מיקום ולא תוקן: התלמיד/ה הזה לא ישובץ השבוע.
        </p>
      )}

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

  const kindLabel = label ?? (place.kind === 'SCHOOL' ? 'בית ספר' : 'קניון')
  const placeMessage = place.status === 'verified'
    ? `${kindLabel} "${place.text}" כבר מאושר. אפשר לשייך למקום אחר אם צריך.`
    : `השם "${place.text}" לא קיים ברשימת המקומות של השבוע. אפשר לשייך אותו למקום קיים, או לחפש ולהוסיף אותו כמקום חדש.`

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <WarningIcon size={16} />
        <p style={{ margin: 0, fontSize: 14, color: 'var(--color-text-muted)' }}>{placeMessage}</p>
      </div>

      {existingPlaces !== null && existingPlaces.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <span className="field-label">מקום קיים ברשימה</span>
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
              type="button" className="btn btn-primary"
              disabled={busy || !selectedPlaceId}
              onClick={() => void handleUseExisting()}
            >
              שייך למקום הנבחר
            </button>
          </div>
        </div>
      )}

      <div style={{ height: 1, background: 'var(--color-border)' }} />

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <span className="field-label">או חיפוש והוספה כמקום חדש</span>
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
                    type="button" className="btn btn-secondary btn-sm"
                    disabled={busy}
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

/** A resolved item, collapsed to one line (SPEC's redesign: "resolved items collapsed, so it's
 * clear when he's done") -- re-opens the full repair card via "שינוי" without losing the fact
 * that it's resolved (the repair components below already know how to show a calmer message for
 * an already-ok status). */
function ResolvedRow({ title, detail, onReopen }: {
  title: string
  detail: string
  onReopen: () => void
}) {
  return (
    <div
      style={{
        display: 'flex', alignItems: 'center', gap: 10, padding: '10px 16px',
        border: '1px solid var(--color-border)', borderRadius: 'var(--radius-sm)',
        background: 'var(--color-surface)',
      }}
    >
      <span className="badge badge-success"><CheckIcon size={12} /> אומת</span>
      <strong style={{ fontSize: 14 }}>{title}</strong>
      <span style={{ fontSize: 13, color: 'var(--color-text-muted)' }}>{detail}</span>
      <button type="button" className="btn btn-text btn-sm" style={{ marginInlineStart: 'auto' }} onClick={onReopen}>
        שינוי
      </button>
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
  // SPEC's redesign: the progress line ("2 מתוך 3 טופלו") and the places/students split both
  // need a *stable* list of what originally needed attention, captured once -- `status` itself
  // only ever reflects the *current* state, which shrinks as items get fixed and would make
  // both the denominator and the section membership drift as the instructor works through them.
  const seenHomeIds = useRef<Set<string>>(new Set())
  const seenPlaceTexts = useRef<Set<string>>(new Set())
  const [reopened, setReopened] = useState<Set<string>>(new Set())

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

  function reopen(key: string) {
    setReopened((prev) => new Set(prev).add(key))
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

  // Every unresolved place text right now, deduped across students (SPEC's redesign: "place
  // items separated from student homes, since they're fixed once and rarely appear" -- the old
  // per-student rendering showed the same unresolved school once per student referencing it).
  const placesByText = new Map<string, PlaceStatus>()
  for (const student of status.students) {
    for (const place of student.places) placesByText.set(place.text, place)
  }
  const MEETING_POINT_KEY = '__meeting_point__'
  if (status.meeting_point) placesByText.set(MEETING_POINT_KEY, status.meeting_point)

  const unresolvedHomeIds = new Set(
    status.students.filter((s) => homeNeedsRepair(s.home)).map((s) => s.student_id),
  )
  const unresolvedPlaceTexts = new Set(
    [...placesByText.entries()].filter(([, p]) => p.status !== 'verified').map(([key]) => key),
  )

  // Grow the "ever seen" sets with anything currently unresolved that wasn't seen before --
  // covers both the very first load and (rare) a place/home that newly needs attention later.
  for (const id of unresolvedHomeIds) seenHomeIds.current.add(id)
  for (const key of unresolvedPlaceTexts) seenPlaceTexts.current.add(key)

  const total = seenHomeIds.current.size + seenPlaceTexts.current.size
  const remaining = unresolvedHomeIds.size + unresolvedPlaceTexts.size
  const done = total - remaining

  if (total === 0) {
    return (
      <p className="banner banner-success">
        <CheckIcon />
        כל הכתובות ובתי הספר אומתו.
      </p>
    )
  }

  const studentsById = new Map(status.students.map((s) => [s.student_id, s]))

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 32 }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between' }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>בדיקת כתובות ומקומות</h3>
          <span style={{ fontSize: 14, fontWeight: 600, color: 'var(--color-text-muted)' }}>
            {done} מתוך {total} טופלו
          </span>
        </div>
        <div style={{ height: 8, borderRadius: 999, background: 'var(--color-border)', overflow: 'hidden' }}>
          <div
            style={{
              width: `${total ? (done / total) * 100 : 0}%`, height: '100%',
              background: 'var(--color-success)', transition: 'width 0.2s',
            }}
          />
        </div>
      </div>

      {seenPlaceTexts.current.size > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <h4 className="field-label" style={{ margin: 0, fontSize: 13 }}>
            מקומות קבועים (בתי ספר, קניון) — {seenPlaceTexts.current.size}
          </h4>
          {[...seenPlaceTexts.current].map((key) => {
            const place = placesByText.get(key)
            if (!place) return null
            const label = key === MEETING_POINT_KEY ? 'נקודת מפגש לטסט פנימי' : undefined
            const resolved = place.status === 'verified'
            if (resolved && !reopened.has(key)) {
              return (
                <ResolvedRow
                  key={key}
                  title={label ?? place.text}
                  detail={label ? place.text : (place.kind === 'SCHOOL' ? 'בית ספר' : 'קניון')}
                  onReopen={() => reopen(key)}
                />
              )
            }
            return (
              <div key={key} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {label && <h5 style={{ margin: 0, fontSize: 15 }}>{label}</h5>}
                <PlaceRepair place={place} onUpdated={handleUpdated} label={label} />
              </div>
            )
          })}
        </div>
      )}

      {seenHomeIds.current.size > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <h4 className="field-label" style={{ margin: 0, fontSize: 13 }}>
            כתובות בית של תלמידים — {seenHomeIds.current.size}
          </h4>
          {[...seenHomeIds.current].map((studentId) => {
            const home = studentsById.get(studentId)?.home
            if (!home) return null
            const resolved = HOME_OK_STATUSES.includes(home.status)
            if (resolved && !reopened.has(studentId)) {
              return (
                <ResolvedRow
                  key={studentId}
                  title={studentNames[studentId] ?? studentId}
                  detail={homeDisplayAddress(home)}
                  onReopen={() => reopen(studentId)}
                />
              )
            }
            return (
              <div key={studentId} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <h5 style={{ margin: 0, fontSize: 15 }}>
                  <StudentName id={studentId} names={studentNames} />
                </h5>
                <HomeRepair studentId={studentId} home={home} onUpdated={handleUpdated} />
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}

export default LocationsRepair
