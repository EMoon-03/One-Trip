// The map provider pattern, frontend edition.
//
//   TripMap            decides which provider renders, via /api/config
//   LeafletTripMap     OpenStreetMap tiles — free, no key, the default
//   GoogleTripMap      Google Maps JS — activates when a browser key is set
//
// Both draw the same thing: category-colored station dots (matching the
// itinerary's metro line) connected by a route polyline in visit order.
// Swapping vendors is configuration, not a rewrite — the same argument as a
// multi-provider LLM client. Each provider is its own lazy chunk, so a
// browser only downloads the map library it will actually use.

import { lazy, Suspense } from 'react'
import { useConfig, useItinerary } from '../api/hooks'
import type { ItineraryItem, Trip } from '../api/types'

export type Stop = ItineraryItem & { lat: number; lng: number }

const hasCoords = (item: ItineraryItem): item is Stop => item.lat !== null && item.lng !== null

const LeafletTripMap = lazy(() => import('./LeafletTripMap'))
const GoogleTripMap = lazy(() => import('./GoogleTripMap'))

export default function TripMap({ trip }: { trip: Trip }) {
  const { data: config } = useConfig()
  const { data: items = [], isLoading } = useItinerary(trip.id)

  const googleKey = config?.google_maps_browser_key ?? null
  const located = items.filter(hasCoords)
  // Google's terms: coordinates from Google Places may only be shown on a
  // Google map. Without the browser key we draw OpenStreetMap, so those stops
  // are left off (they come back as soon as GOOGLE_MAPS_BROWSER_KEY is set).
  const stops = googleKey ? located : located.filter((s) => s.coords_source !== 'google')
  const hiddenGoogle = located.length - stops.length

  if (isLoading) return <p className="empty">Loading map…</p>

  if (stops.length === 0) {
    return (
      <div className="empty-state">
        <h3>Nothing on the map yet</h3>
        <p>
          {hiddenGoogle > 0
            ? `${hiddenGoogle} stop${hiddenGoogle === 1 ? ' has a' : 's have'} a Google location, which can only be shown on Google Maps. Set GOOGLE_MAPS_BROWSER_KEY on the server to see ${hiddenGoogle === 1 ? 'it' : 'them'}.`
            : 'When you add a stop, pick its place from the search results and it will appear here.'}
        </p>
      </div>
    )
  }

  return (
    <div className="tab-body">
      <div className="map-wrap">
        <Suspense fallback={<p className="empty">Loading map…</p>}>
          {googleKey ? <GoogleTripMap stops={stops} apiKey={googleKey} /> : <LeafletTripMap stops={stops} />}
        </Suspense>
      </div>
      <p className="map-caption">
        {stops.length === items.length
          ? `All ${items.length} stops, in visiting order.`
          : `${stops.length} of ${items.length} stops shown.`}
        {hiddenGoogle > 0 &&
          ` ${hiddenGoogle} with a Google location ${hiddenGoogle === 1 ? 'needs' : 'need'} Google Maps, which isn't set up.`}
        {stops.length + hiddenGoogle < items.length && ` Pick a place from search on the others to add them.`}
      </p>
    </div>
  )
}
