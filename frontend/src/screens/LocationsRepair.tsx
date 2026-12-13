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

const MEETING_POINT_KEY = '__meeting_point__'

interface WizardItem {
  kind: 'place' | 'home'
  key: string // place text (or MEETING_POINT_KEY), or student_id
}

function itemKeyOf(item: WizardItem): string {
  return `${item.kind}:${item.key}`
}

function isItemResolved(item: WizardItem, status: LocationsStatus): boolean {
  if (item.kind === 'home') {
    const home = status.students.find((s) => s.student_id === item.key)?.home
    return home === null || home === undefined || !homeNeedsRepair(home)
  }
  if (item.key === MEETING_POINT_KEY) return status.meeting_point?.status === 'verified'
  for (const student of status.students) {
    for (const place of student.places) {
      if (place.text === item.key) return place.status === 'verified'
    }
  }
  return true
}

interface LocationsRepairProps {
  onStatus?: (status: LocationsStatus) => void
  studentNames: Record<string, string>
}

/** A step-by-step wizard (SPEC §2/§8 redesign, 2026-12-13, instructor report): one item (a
 * place, or a student's home) at a time, centred, instead of one long list -- places first
 * (fixed once, rarely appear again), then student homes. Confirming, skipping, or choosing an
 * already-resolved item's "שינוי" all advance automatically; "הקודם" goes back. The item order
 * is captured once, in `itemsRef`, the same stability reason the old list-based version's
 * "seen" sets existed for -- `status` itself only reflects the *current* state, which shrinks
 * as items get fixed and would make the step count drift as the instructor works through it. */
function LocationsRepair({ onStatus, studentNames }: LocationsRepairProps) {
  const [status, setStatus] = useState<LocationsStatus | null>(null)
  const [loadError, setLoadError] = useState('')
  const itemsRef = useRef<WizardItem[]>([])
  const seenKeysRef = useRef<Set<string>>(new Set())
  const [stepIndex, setStepIndex] = useState(0)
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

  function handleUpdated(item: WizardItem, updated: LocationsStatus) {
    const wasResolved = status !== null && isItemResolved(item, status)
    setStatus(updated)
    onStatus?.(updated)
    if (!wasResolved && isItemResolved(item, updated)) {
      setStepIndex((i) => Math.min(i + 1, itemsRef.current.length))
    }
  }

  function goNext() {
    setStepIndex((i) => Math.min(i + 1, itemsRef.current.length))
  }

  function goBack() {
    setStepIndex((i) => Math.max(i - 1, 0))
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

  // Every place text right now, deduped across students (the old per-student rendering showed
  // the same unresolved school once per student referencing it).
  const placesByText = new Map<string, PlaceStatus>()
  for (const student of status.students) {
    for (const place of student.places) placesByText.set(place.text, place)
  }
  if (status.meeting_point) placesByText.set(MEETING_POINT_KEY, status.meeting_point)

  // Grow the stable item order with anything that currently needs attention and wasn't seen
  // before -- covers the very first load and (rare) a place/home that newly needs attention
  // later. Places first, then homes, matching the order they were first discovered within each
  // group (a later re-render never reorders an already-placed item).
  for (const [key, place] of placesByText) {
    if (place.status === 'verified') continue
    const item: WizardItem = { kind: 'place', key }
    if (!seenKeysRef.current.has(itemKeyOf(item))) {
      seenKeysRef.current.add(itemKeyOf(item))
      itemsRef.current.push(item)
    }
  }
  for (const student of status.students) {
    if (!homeNeedsRepair(student.home)) continue
    const item: WizardItem = { kind: 'home', key: student.student_id }
    if (!seenKeysRef.current.has(itemKeyOf(item))) {
      seenKeysRef.current.add(itemKeyOf(item))
      itemsRef.current.push(item)
    }
  }

  const items = itemsRef.current
  const total = items.length

  if (total === 0) {
    return (
      <p className="banner banner-success">
        <CheckIcon />
        כל הכתובות ובתי הספר אומתו.
      </p>
    )
  }

  const studentsById = new Map(status.students.map((s) => [s.student_id, s]))

  function itemTitle(item: WizardItem): string {
    if (item.kind === 'home') return studentNames[item.key] ?? item.key
    if (item.key === MEETING_POINT_KEY) return 'נקודת מפגש לטסט פנימי'
    return placesByText.get(item.key)?.text ?? item.key
  }

  if (stepIndex >= total) {
    const fixed = items.filter((item) => isItemResolved(item, status))
    const notFixed = items.filter((item) => !isItemResolved(item, status))
    return (
      <section style={{ display: 'flex', flexDirection: 'column', gap: 16, maxWidth: 560, margin: '0 auto' }}>
        <h3 style={{ fontSize: 16, fontWeight: 700, textAlign: 'center' }}>סיכום בדיקת כתובות ומקומות</h3>
        {fixed.length > 0 && (
          <p className="banner banner-success">
            <CheckIcon /> {fixed.length} פריטים אומתו: {fixed.map(itemTitle).join(', ')}
          </p>
        )}
        {notFixed.length > 0 && (
          <p className="banner banner-warning">
            <WarningIcon /> {notFixed.length} פריטים לא טופלו: {notFixed.map(itemTitle).join(', ')}
          </p>
        )}
        <button type="button" className="btn btn-text btn-sm" style={{ margin: '0 auto' }} onClick={() => setStepIndex(0)}>
          חזרה לבדיקה
        </button>
      </section>
    )
  }

  const current = items[stepIndex]
  const resolved = isItemResolved(current, status)
  const showReopened = reopened.has(itemKeyOf(current))

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 20, maxWidth: 560, margin: '0 auto' }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between' }}>
          <h3 style={{ fontSize: 16, fontWeight: 700 }}>בדיקת כתובות ומקומות</h3>
          <span style={{ fontSize: 14, fontWeight: 600, color: 'var(--color-text-muted)' }}>
            {stepIndex + 1} מתוך {total}
          </span>
        </div>
        <div style={{ height: 8, borderRadius: 999, background: 'var(--color-border)', overflow: 'hidden' }}>
          <div
            style={{
              width: `${((stepIndex + 1) / total) * 100}%`, height: '100%',
              background: 'var(--color-success)', transition: 'width 0.2s',
            }}
          />
        </div>
      </div>

      <h4 style={{ margin: 0, fontSize: 17, textAlign: 'center' }}>
        {current.kind === 'home'
          ? <StudentName id={current.key} names={studentNames} />
          : itemTitle(current)}
      </h4>

      {resolved && !showReopened ? (
        <ResolvedRow
          title={itemTitle(current)}
          detail={current.kind === 'home'
            ? homeDisplayAddress(studentsById.get(current.key)!.home!)
            : (current.key === MEETING_POINT_KEY
              ? placesByText.get(current.key)!.text
              : (placesByText.get(current.key)!.kind === 'SCHOOL' ? 'בית ספר' : 'קניון'))}
          onReopen={() => reopen(itemKeyOf(current))}
        />
      ) : current.kind === 'home' ? (
        <HomeRepair
          studentId={current.key} home={studentsById.get(current.key)!.home!}
          onUpdated={(updated) => handleUpdated(current, updated)}
        />
      ) : (
        <PlaceRepair
          place={placesByText.get(current.key)!} onUpdated={(updated) => handleUpdated(current, updated)}
          label={current.key === MEETING_POINT_KEY ? 'נקודת מפגש לטסט פנימי' : undefined}
        />
      )}

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <button type="button" className="btn btn-secondary btn-sm" disabled={stepIndex === 0} onClick={goBack}>
          הקודם
        </button>
        <button type="button" className="btn btn-text btn-sm" onClick={goNext}>
          {resolved ? 'הבא' : 'דלג לעת עתה'}
        </button>
      </div>
    </section>
  )
}

export default LocationsRepair
