// SPEC §8 design pass: replaces raw lat/lng inputs with a click-to-pin map (Leaflet + OSM,
// approved 2026-11-13) -- the instructor clicks the student's building, never types coordinates.
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import { useEffect, useRef } from 'react'
import markerIcon2x from 'leaflet/dist/images/marker-icon-2x.png'
import markerIcon from 'leaflet/dist/images/marker-icon.png'
import markerShadow from 'leaflet/dist/images/marker-shadow.png'

const pinIcon = L.icon({
  iconUrl: markerIcon,
  iconRetinaUrl: markerIcon2x,
  shadowUrl: markerShadow,
  iconSize: [25, 41],
  iconAnchor: [12, 41],
})

// Centered on the service area (geo_quality.py's AREA_LAT/AREA_LNG: Ramat Gan/Givatayim).
const SERVICE_AREA_CENTER: L.LatLngTuple = [32.075, 34.815]

interface MapPickerProps {
  pin: [number, number] | null
  onPick: (lat: number, lng: number) => void
}

function MapPicker({ pin, onPick }: MapPickerProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const mapRef = useRef<L.Map | null>(null)
  const markerRef = useRef<L.Marker | null>(null)
  const onPickRef = useRef(onPick)
  onPickRef.current = onPick

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return
    const map = L.map(containerRef.current).setView(pin ?? SERVICE_AREA_CENTER, 13)
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap contributors',
      maxZoom: 19,
    }).addTo(map)
    map.on('click', (event: L.LeafletMouseEvent) => {
      onPickRef.current(event.latlng.lat, event.latlng.lng)
    })
    mapRef.current = map
    return () => {
      map.remove()
      mapRef.current = null
    }
    // Only set up the map once -- `pin` changes are handled by the marker effect below, not by
    // recreating the whole map (that would reset the user's pan/zoom on every pick).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const map = mapRef.current
    if (!map) return
    markerRef.current?.remove()
    markerRef.current = pin ? L.marker(pin, { icon: pinIcon }).addTo(map) : null
  }, [pin])

  return (
    <div
      ref={containerRef}
      style={{ height: 240, borderRadius: 'var(--radius-md)', border: '1px solid var(--color-border)' }}
    />
  )
}

export default MapPicker
