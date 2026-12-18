// Google Maps JS through @vis.gl: activates when a browser key is set.
// Loaded on demand by TripMap, so keyless installs never download it.

import { useEffect } from 'react'
import { AdvancedMarker, APIProvider, Map as GMap, useMap } from '@vis.gl/react-google-maps'
import { categoryColor } from '../utils'
import type { Stop } from './TripMap'

/** Fit the viewport to all stops once the map instance exists. */
function FitBounds({ stops }: { stops: Stop[] }) {
  const map = useMap()
  useEffect(() => {
    if (!map || stops.length === 0) return
    const bounds = new google.maps.LatLngBounds()
    stops.forEach((s) => bounds.extend({ lat: s.lat, lng: s.lng }))
    map.fitBounds(bounds, 48)
  }, [map, stops])
  return null
}

/** vis.gl has no <Polyline> component — draw one imperatively on the map. */
function RouteLine({ stops }: { stops: Stop[] }) {
  const map = useMap()
  useEffect(() => {
    if (!map || stops.length < 2) return
    const line = new google.maps.Polyline({
      path: stops.map((s) => ({ lat: s.lat, lng: s.lng })),
      strokeColor: '#16233a',
      strokeOpacity: 0.55,
      strokeWeight: 2.5,
    })
    line.setMap(map)
    return () => line.setMap(null)
  }, [map, stops])
  return null
}

export default function GoogleTripMap({ stops, apiKey }: { stops: Stop[]; apiKey: string }) {
  const center = stops[0] ? { lat: stops[0].lat, lng: stops[0].lng } : { lat: 0, lng: 0 }
  return (
    <APIProvider apiKey={apiKey}>
      {/* DEMO_MAP_ID is Google's sandbox map style id; AdvancedMarker needs one. */}
      <GMap
        mapId="DEMO_MAP_ID"
        defaultCenter={center}
        defaultZoom={12}
        gestureHandling="greedy"
        className="map-canvas"
      >
        <FitBounds stops={stops} />
        <RouteLine stops={stops} />
        {stops.map((stop) => (
          <AdvancedMarker
            key={stop.id}
            position={{ lat: stop.lat, lng: stop.lng }}
            title={`${stop.title}${stop.location_name ? ` · ${stop.location_name}` : ''}`}
          >
            <span className="map-station" style={{ background: categoryColor(stop.category) }} />
          </AdvancedMarker>
        ))}
      </GMap>
    </APIProvider>
  )
}
