import asyncio
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import random
import httpx

from app.config import get_settings
from app.services.normalizer import (
    clean_event_title,
    normalize_magnitude,
    validate_geojson_geometry,
)

CATEGORY_MAP = {
    "wildfires": "Wildfires",
    "severestorms": "Severe Storms",
    "volcanoes": "Volcanoes",
    "floods": "Floods",
    "seaandlakeice": "Sea and Lake Ice",
    "sealakeice": "Sea and Lake Ice",
    "earthquakes": "Earthquakes",
    "landslides": "Landslides",
    "drought": "Drought",
    "dusthaze": "Dust and Haze",
    "tempextremes": "Temperature Extremes",
    "watercolor": "Water Color",
    "manmade": "Manmade",
}


def _normalize_category(categories: list[dict] | None) -> str:
    if not categories:
        return "Uncategorized"
    first = categories[0] if isinstance(categories[0], dict) else {}
    cid = (first.get("id") or "").strip().lower()
    clean_id = "".join(ch for ch in cid if ch.isalnum())
    if clean_id in CATEGORY_MAP:
        return CATEGORY_MAP[clean_id]
    if cid in CATEGORY_MAP:
        return CATEGORY_MAP[cid]
    title = (first.get("title") or "").strip()
    clean_title = "".join(ch for ch in title.lower() if ch.isalnum())
    if clean_title in CATEGORY_MAP:
        return CATEGORY_MAP[clean_title]
    return title or "Uncategorized"


def parse_eonet_event(raw: dict) -> dict:
    """Normalize a single NASA EONET v3 event payload."""
    event_id = str(raw.get("id") or "").strip()
    if not event_id:
        raise ValueError("EONET event id must not be empty")

    title = clean_event_title(html.unescape(raw.get("title") or ""))
    category = _normalize_category(raw.get("categories"))
    closed_raw = raw.get("closed")
    status = "closed" if closed_raw else "open"
    closed_at = str(closed_raw).strip() if closed_raw else None

    sources = []
    for src in raw.get("sources") or []:
        if isinstance(src, dict) and src.get("url"):
            sources.append(
                {
                    "id": str(src.get("id") or "NASA"),
                    "url": str(src.get("url")).strip(),
                }
            )
    if not sources and raw.get("link"):
        sources.append({"id": "EONET", "url": str(raw["link"]).strip()})

    observations = []
    for geom_item in raw.get("geometry") or []:
        if not isinstance(geom_item, dict):
            continue
        geom_type = geom_item.get("type")
        coords = geom_item.get("coordinates")
        try:
            validated_geom = validate_geojson_geometry({"type": geom_type, "coordinates": coords})
            mag_val = normalize_magnitude(geom_item.get("magnitudeValue"))
        except ValueError:
            continue
        obs_date = str(
            geom_item.get("date")
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        mag_unit = geom_item.get("magnitudeUnit")
        observations.append(
            {
                "observed_at": obs_date,
                "geom": validated_geom,
                "magnitude_value": mag_val,
                "magnitude_unit": str(mag_unit).strip() if mag_unit else None,
            }
        )

    if not observations:
        raise ValueError(f"EONET event {event_id} has no valid observations")

    observations.sort(key=lambda o: o["observed_at"])
    return {
        "id": event_id,
        "title": title,
        "category": category,
        "status": status,
        "closed_at": closed_at,
        "sources": sources,
        "observations": observations,
    }


EONET_SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "data" / "eonet_snapshot.json"

# Queried one by one because a single newest-first query returns almost only wildfires.
EONET_FETCH_CATEGORIES = ("wildfires", "severeStorms", "volcanoes", "floods", "seaLakeIce")
OPEN_LIMIT_PER_CATEGORY = 60


def get_snapshot_captured_at() -> str:
    return json.loads(EONET_SNAPSHOT_PATH.read_text(encoding="utf-8"))["captured_at"]


def get_snapshot_eonet_events() -> list[dict]:
    """Return the bundled snapshot of real NASA EONET v3 events (offline start-up only)."""
    raw = json.loads(EONET_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    return [parse_eonet_event(item) for item in raw["events"]]


async def _fetch_eonet_endpoint(client: httpx.AsyncClient, url: str, params: dict) -> list[dict]:
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            payload = resp.json()
            return payload.get("events") or []
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                await asyncio.sleep(0.2 + random.random() * 0.2)
    if last_err:
        raise last_err
    return []


async def fetch_eonet_events(force_offline: bool = False) -> dict:
    """Fetch open and recently closed events per category from NASA EONET v3.

    Offline mode returns the bundled snapshot. A live failure never substitutes snapshot rows:
    the caller keeps whatever is already stored.
    """
    if force_offline:
        return {"outcome": "partial", "events": get_snapshot_eonet_events(), "error_class": "Offline"}

    settings = get_settings()
    base_url = f"{settings.eonet_base_url.rstrip('/')}/events"
    closed_limit = max(1, settings.eonet_closed_limit // len(EONET_FETCH_CATEGORIES))
    queries = [
        {"category": cat, "status": status, "limit": limit}
        for cat in EONET_FETCH_CATEGORIES
        for status, limit in (("open", OPEN_LIMIT_PER_CATEGORY), ("closed", closed_limit))
    ]
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(6.0, connect=3.0),
        headers={"Accept": "application/json", "User-Agent": "earth-emds/1.0"},
    ) as client:
        results = await asyncio.gather(
            *(_fetch_eonet_endpoint(client, base_url, q) for q in queries),
            return_exceptions=True,
        )

    by_id: dict[str, dict] = {}
    error_class: str | None = None
    for res in results:
        if isinstance(res, BaseException):
            error_class = type(res).__name__
            continue
        for raw_item in res:
            try:
                parsed = parse_eonet_event(raw_item)
            except ValueError:
                continue
            by_id[parsed["id"]] = parsed

    if error_class is None:
        outcome = "success"
    else:
        outcome = "partial" if by_id else "error"
    return {"outcome": outcome, "events": list(by_id.values()), "error_class": error_class}
