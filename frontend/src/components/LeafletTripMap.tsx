// OpenStreetMap tiles through Leaflet: free, no key, the default provider.
// Loaded on demand by TripMap, so Google Maps users never download Leaflet.

import 'leaflet/dist/leaflet.css'
import { latLngBounds } from 'leaflet'
import { useMemo } from 'react'
import { CircleMarker, MapContainer, Polyline, Popup, TileLayer } from 'react-leaflet'
import { categoryColor, formatDate, formatTime } from '../utils'
import type { Stop } from './TripMap'

export default function LeafletTripMap({ stops }: { stops: Stop[] }) {
  const bounds = useMemo(
    () => latLngBounds(stops.map((s) => [s.lat, s.lng] as [number, number])).pad(0.25),
    [stops],
  )

  return (
    <MapContainer bounds={bounds} scrollWheelZoom className="map-canvas">
      <TileLayer
        url="https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
      />
      <Polyline
        positions={stops.map((s) => [s.lat, s.lng] as [number, number])}
        pathOptions={{ color: '#16233a', weight: 2.5, opacity: 0.55 }}
      />
      {stops.map((stop) => (
        <CircleMarker
          key={stop.id}
          center={[stop.lat, stop.lng]}
          radius={9}
          pathOptions={{
            fillColor: categoryColor(stop.category),
            fillOpacity: 1,
            color: '#ffffff',
            weight: 2.5,
          }}
        >
          <Popup>
            <strong>{stop.title}</strong>
            <br />
            {formatDate(stop.date)}
            {stop.start_time ? ` · ${formatTime(stop.start_time)}` : ''}
            {stop.location_name ? ` · ${stop.location_name}` : ''}
          </Popup>
        </CircleMarker>
      ))}
    </MapContainer>
  )
}
