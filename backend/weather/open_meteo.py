"""
Open-Meteo weather client.

Open-Meteo (https://open-meteo.com) is a free, no-API-key weather service.
We hit one endpoint and ask for several "current" measurements plus daily
sunrise/sunset. The function we expose to the rest of the app is
`get_weather_summary(lat, lon)`, which returns a short, human-readable
sentence that we can drop straight into an LLM prompt.

We also keep an in-memory cache so we don't hammer the API: repeated calls
within 10 minutes for the same coordinates return the cached payload.
"""

import time
from datetime import datetime
from typing import Optional

import httpx

# ----- Constants -----------------------------------------------------------

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# How long (in seconds) a weather response is considered "fresh".
CACHE_TTL_SECONDS = 10 * 60  # 10 minutes

# WMO weather codes -> short human-readable description.
# Source: https://open-meteo.com/en/docs (WMO Weather interpretation codes)
WEATHER_CODE_MAP = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "depositing rime fog",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "dense drizzle",
    56: "freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "moderate rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "moderate snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "moderate rain showers",
    82: "violent rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with light hail",
    99: "thunderstorm with heavy hail",
}


# ----- In-memory cache -----------------------------------------------------
# Keyed by (round(lat, 3), round(lon, 3)) so tiny GPS jitter still hits cache.
_cache: dict = {}


def _cache_key(lat: float, lon: float) -> tuple:
    return (round(lat, 3), round(lon, 3))


def _from_cache(lat: float, lon: float) -> Optional[dict]:
    key = _cache_key(lat, lon)
    entry = _cache.get(key)
    if not entry:
        return None
    if time.time() - entry["fetched_at"] > CACHE_TTL_SECONDS:
        return None
    return entry


def _to_cache(lat: float, lon: float, payload: dict) -> dict:
    entry = {"fetched_at": time.time(), "payload": payload}
    _cache[_cache_key(lat, lon)] = entry
    return entry


# ----- HTTP fetch ----------------------------------------------------------

async def fetch_weather_raw(lat: float, lon: float) -> dict:
    """
    Fetch the raw Open-Meteo response. Honours the in-memory cache.
    """
    cached = _from_cache(lat, lon)
    if cached:
        return {"data": cached["payload"], "age_seconds": int(time.time() - cached["fetched_at"]), "from_cache": True}

    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join([
            "temperature_2m",
            "relative_humidity_2m",
            "precipitation_probability",
            "weather_code",
            "wind_speed_10m",
            "cloud_cover",
            "uv_index",
        ]),
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": "sunrise,sunset,uv_index_max",
        "timezone": "auto",
        "forecast_days": 1,
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(OPEN_METEO_URL, params=params)
        resp.raise_for_status()
        data = resp.json()

    _to_cache(lat, lon, data)
    return {"data": data, "age_seconds": 0, "from_cache": False}


# ----- Public helpers ------------------------------------------------------

def _describe_code(code: int) -> str:
    return WEATHER_CODE_MAP.get(code, "unknown conditions")


def _format_time(iso_time: str) -> str:
    """Open-Meteo returns ISO times like '2026-05-17T19:15'. Turn into '7:15 PM'."""
    try:
        dt = datetime.fromisoformat(iso_time)
        return dt.strftime("%-I:%M %p") if hasattr(dt, "strftime") else dt.strftime("%I:%M %p")
    except (ValueError, TypeError):
        # Windows strftime doesn't support %-I; fall back to a portable format.
        try:
            dt = datetime.fromisoformat(iso_time)
            return dt.strftime("%I:%M %p").lstrip("0")
        except Exception:
            return iso_time


async def get_weather_summary(lat: float, lon: float) -> dict:
    """
    Returns a dict with:
      - summary: human-readable one-liner for the LLM prompt
      - data:    structured fields (used by tools/rules)
      - age_seconds: how stale the underlying data is
    """
    raw = await fetch_weather_raw(lat, lon)
    data = raw["data"]

    current = data.get("current", {})
    daily = data.get("daily", {})

    temp = current.get("temperature_2m")
    humidity = current.get("relative_humidity_2m")
    precip_prob = current.get("precipitation_probability")
    code = current.get("weather_code")
    wind = current.get("wind_speed_10m")
    cloud = current.get("cloud_cover")
    uv = current.get("uv_index")

    sunrise_iso = (daily.get("sunrise") or [None])[0]
    sunset_iso = (daily.get("sunset") or [None])[0]
    sunset_str = _format_time(sunset_iso) if sunset_iso else "unknown"
    sunrise_str = _format_time(sunrise_iso) if sunrise_iso else "unknown"

    condition = _describe_code(int(code)) if code is not None else "unknown"

    rain_phrase = "no rain expected"
    if precip_prob is not None:
        if precip_prob >= 60:
            rain_phrase = f"high chance of rain ({precip_prob}%)"
        elif precip_prob >= 30:
            rain_phrase = f"some chance of rain ({precip_prob}%)"
        else:
            rain_phrase = f"low chance of rain ({precip_prob}%)"

    # Compose the one-liner the LLM sees.
    summary = (
        f"{round(temp) if temp is not None else '?'}°C, {condition}, "
        f"wind {round(wind) if wind is not None else '?'} km/h, "
        f"{rain_phrase}, sunset at {sunset_str}, UV index "
        f"{round(uv, 1) if uv is not None else '?'}"
    )

    structured = {
        "temperature_c": temp,
        "humidity": humidity,
        "precipitation_probability": precip_prob,
        "weather_code": code,
        "condition": condition,
        "wind_kmh": wind,
        "cloud_cover": cloud,
        "uv_index": uv,
        "sunrise": sunrise_str,
        "sunset": sunset_str,
        "sunrise_iso": sunrise_iso,
        "sunset_iso": sunset_iso,
    }

    return {
        "summary": summary,
        "data": structured,
        "age_seconds": raw["age_seconds"],
        "from_cache": raw["from_cache"],
    }


async def get_forecast_6h(lat: float, lon: float) -> dict:
    """
    Return a short forecast string for roughly the next 6 hours.
    """
    raw = await fetch_weather_raw(lat, lon)
    hourly = raw["data"].get("hourly", {})

    times = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])
    precs = hourly.get("precipitation_probability", [])
    codes = hourly.get("weather_code", [])

    # Find the index of "now" in the hourly array.
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:00")
    try:
        start = times.index(now_iso)
    except ValueError:
        start = 0

    end = min(start + 6, len(times))
    lines = []
    for i in range(start, end):
        when = _format_time(times[i])
        cond = _describe_code(int(codes[i])) if i < len(codes) and codes[i] is not None else "?"
        t = temps[i] if i < len(temps) else "?"
        p = precs[i] if i < len(precs) else "?"
        lines.append(f"{when}: {round(t) if isinstance(t, (int, float)) else t}°C, {cond}, rain {p}%")

    return {"summary": " | ".join(lines) or "No forecast data available.", "hours": lines}


async def check_extreme_weather(lat: float, lon: float) -> dict:
    """
    Rule-based safety check. Returns:
      {
        "is_extreme": bool,
        "alerts": [str],
        "summary": str
      }
    """
    weather = await get_weather_summary(lat, lon)
    d = weather["data"]

    alerts = []

    temp = d.get("temperature_c")
    uv = d.get("uv_index")
    wind = d.get("wind_kmh")
    code = d.get("weather_code")
    precip = d.get("precipitation_probability")

    if temp is not None and temp >= 42:
        alerts.append(f"🥵 Extreme heat ({round(temp)}°C). Stay indoors, hydrate.")
    if temp is not None and temp <= -10:
        alerts.append(f"🥶 Extreme cold ({round(temp)}°C). Bundle up, limit exposure.")
    if uv is not None and uv >= 10:
        alerts.append(f"☀️ Dangerous UV index ({round(uv, 1)}). Avoid direct sun.")
    if wind is not None and wind >= 60:
        alerts.append(f"💨 High winds ({round(wind)} km/h). Outdoor activity risky.")
    if code in (95, 96, 99):
        alerts.append("⛈️ Thunderstorm in your area. Stay inside.")
    if precip is not None and precip >= 90 and code in (65, 67, 82, 86):
        alerts.append("🌧️ Heavy rain very likely. Postpone outdoor plans.")

    return {
        "is_extreme": len(alerts) > 0,
        "alerts": alerts,
        "summary": " ".join(alerts) if alerts else "No extreme conditions detected.",
    }


async def get_sun_times(lat: float, lon: float) -> dict:
    """Just sunrise and sunset for today."""
    weather = await get_weather_summary(lat, lon)
    return {
        "sunrise": weather["data"]["sunrise"],
        "sunset": weather["data"]["sunset"],
        "summary": f"Sunrise at {weather['data']['sunrise']}, sunset at {weather['data']['sunset']}.",
    }
