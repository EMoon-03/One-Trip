"""Coordinates -> IANA time zone, used to fill in trip and stop zones.

Google's Time Zone API when the server key is set (and the API is enabled
for it); otherwise an offline lookup (tzfpy: boundary data compiled into a
small Rust extension, no network, no key, no numpy). Either way the answer is a zone
name like 'America/New_York' that the rest of the app already understands.
"""

import logging

from ..timeutil import is_valid_zone
from . import GeoError, google
from .providers import server_key

log = logging.getLogger("onetrip.geo")


def offline_zone(lat: float, lng: float) -> str | None:
    # Imported on first use: the boundary data loads once, in ~0.1 s.
    # tzfpy replaced timezonefinder, which needed numpy and h3 (~95 MB
    # installed); tzfpy is ~3 MB and about 10x faster per lookup. On 6,900
    # random land points the two agree everywhere except Xinjiang, where
    # tzfpy gives official Beijing time (Asia/Shanghai) instead of Asia/Urumqi.
    from tzfpy import get_tz

    return get_tz(lng, lat) or None  # note the order: longitude first


def zone_for(lat: float, lng: float) -> tuple[str, str]:
    """Return (zone, source) where source is 'google' or 'offline'."""
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise GeoError("lat/lng out of range", 422)
    if server_key():
        try:
            zone_name = google.timezone_at(lat, lng)
            if is_valid_zone(zone_name):
                return zone_name, "google"
        except GeoError as exc:
            if exc.status == 404:
                raise
            # Google refused or is unreachable: the offline answer is just as good,
            # but say so — usually it means the Time Zone API isn't enabled.
            log.warning("time zone via Google failed, using offline lookup: %s", exc)
    zone_name = offline_zone(lat, lng)
    if not zone_name or not is_valid_zone(zone_name):
        raise GeoError("No time zone found for that spot", 404)
    return zone_name, "offline"
