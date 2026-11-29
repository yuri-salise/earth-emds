from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.adapters.eonet import fetch_eonet_events, get_seed_eonet_events
from app.adapters.newsapi import NewsQuotaTracker, _build_curated_fallback_articles, fetch_event_news
from app.adapters.rest_countries import fetch_country_profiles, get_fallback_country_profiles
from app.cache import RedisCache
from app.config import get_settings
from app.services.demographics import format_density_label
from app.services.scorer import ALGORITHM_VERSION, score_and_rank_articles
from app.services.spatial import (
    extract_geometry_bbox,
    load_admin0_boundaries,
    resolve_event_countries,
)

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:  # pragma: no cover
    psycopg2 = None  # type: ignore[assignment]
    ThreadedConnectionPool = None  # type: ignore[assignment,misc]

DEFAULT_SQLITE_PATH = Path(__file__).resolve().parents[1] / "earth_emds.db"
POSTGIS_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "sql" / "init_postgis.sql"

_PG_POSTGIS_COUNTRY_SQL = """
WITH obs AS (
    SELECT id AS obs_id, geom, geom::geography AS geog
    FROM observation
    WHERE event_id = %s
),
point_hits AS (
    SELECT o.obs_id, hit.iso_a3, hit.iso_a2, hit.name, 'intersects'::varchar AS match_method
    FROM obs o
    CROSS JOIN LATERAL (
        SELECT cb.iso_a3, cb.iso_a2, cb.name
        FROM country_boundary cb
        WHERE cb.iso_a3 <> '-99'
          AND ST_Intersects(cb.geom, o.geom)
        ORDER BY ST_Area(cb.geom) ASC
        LIMIT CASE WHEN GeometryType(o.geom) = 'POINT' THEN 1 ELSE 20 END
    ) hit
),
offshore_hits AS (
    SELECT o.obs_id, near.iso_a3, near.iso_a2, near.name, 'coastal_proximity'::varchar AS match_method
    FROM obs o
    LEFT JOIN point_hits ph ON ph.obs_id = o.obs_id
    CROSS JOIN LATERAL (
        SELECT cb.iso_a3, cb.iso_a2, cb.name
        FROM country_boundary cb
        WHERE cb.iso_a3 <> '-99'
          AND ST_DWithin(cb.geom::geography, o.geog, 100000.0)
        ORDER BY ST_Distance(cb.geom::geography, o.geog) ASC
        LIMIT 1
    ) near
    WHERE ph.obs_id IS NULL
),
combined AS (
    SELECT iso_a3, iso_a2, name, match_method, 1 AS prio FROM point_hits
    UNION ALL
    SELECT iso_a3, iso_a2, name, match_method, 2 AS prio FROM offshore_hits
)
SELECT DISTINCT ON (iso_a3) iso_a3, iso_a2, name, match_method
FROM combined
ORDER BY iso_a3, prio ASC;
"""

_PG_ADHOC_SPATIAL_SQL = """
WITH raw_geoms AS (
    SELECT
        ordinality AS obs_id,
        ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(elem), 4326)) AS geom
    FROM jsonb_array_elements_text(%s::jsonb) WITH ORDINALITY AS t(elem, ordinality)
),
obs AS (
    SELECT obs_id, geom, geom::geography AS geog FROM raw_geoms
),
point_hits AS (
    SELECT o.obs_id, hit.iso_a3, hit.iso_a2, hit.name, 'intersects'::varchar AS match_method
    FROM obs o
    CROSS JOIN LATERAL (
        SELECT cb.iso_a3, cb.iso_a2, cb.name
        FROM country_boundary cb
        WHERE cb.iso_a3 <> '-99'
          AND ST_Intersects(cb.geom, o.geom)
        ORDER BY ST_Area(cb.geom) ASC
        LIMIT CASE WHEN GeometryType(o.geom) = 'POINT' THEN 1 ELSE 20 END
    ) hit
),
offshore_hits AS (
    SELECT o.obs_id, near.iso_a3, near.iso_a2, near.name, 'coastal_proximity'::varchar AS match_method
    FROM obs o
    LEFT JOIN point_hits ph ON ph.obs_id = o.obs_id
    CROSS JOIN LATERAL (
        SELECT cb.iso_a3, cb.iso_a2, cb.name
        FROM country_boundary cb
        WHERE cb.iso_a3 <> '-99'
          AND ST_DWithin(cb.geom::geography, o.geog, 100000.0)
        ORDER BY ST_Distance(cb.geom::geography, o.geog) ASC
        LIMIT 1
    ) near
    WHERE ph.obs_id IS NULL
),
combined AS (
    SELECT iso_a3, iso_a2, name, match_method, 1 AS prio FROM point_hits
    UNION ALL
    SELECT iso_a3, iso_a2, name, match_method, 2 AS prio FROM offshore_hits
)
SELECT DISTINCT ON (iso_a3) iso_a3, iso_a2, name, match_method
FROM combined
ORDER BY iso_a3, prio ASC;
"""


def _resolve_writable_sqlite_path(requested_path: str | None = None) -> str:
    if requested_path:
        return requested_path
    target = DEFAULT_SQLITE_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        test_file = target.parent / ".write_check_tmp"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)
        return str(target)
    except OSError:
        return "/tmp/earth_emds.db"


def _normalize_pg_dsn(raw_url: str | None, connect_timeout: int = 3) -> str | None:
    if not raw_url:
        return None
    url = raw_url.strip()
    if not url or url.startswith("sqlite:"):
        return None
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg2://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql://" + url[len(prefix) :]
            break
    if not url.startswith("postgresql://"):
        return None
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("connect_timeout", str(connect_timeout))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _to_iso_utc(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
        if dt.microsecond:
            return dt.isoformat().replace("+00:00", "Z")
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(val)


def _from_json(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    return json.loads(val) if val else default


CATEGORY_ALIASES: dict[str, list[str]] = {
    "wildfires": ["Wildfires", "wildfires", "wildfire"],
    "wildfire": ["Wildfires", "wildfires", "wildfire"],
    "severestorms": ["Severe Storms", "severeStorms", "severestorms", "severe storm", "severestorm"],
    "severestorm": ["Severe Storms", "severeStorms", "severestorms", "severe storm", "severestorm"],
    "volcanoes": ["Volcanoes", "volcanoes", "volcano"],
    "volcano": ["Volcanoes", "volcanoes", "volcano"],
    "floods": ["Floods", "floods", "flood"],
    "flood": ["Floods", "floods", "flood"],
    "sealakeice": [
        "Sea and Lake Ice",
        "seaLakeIce",
        "seaandlakeice",
        "sealakeice",
        "Sea & Lake Ice",
        "sea & lake ice",
    ],
    "seaandlakeice": [
        "Sea and Lake Ice",
        "seaLakeIce",
        "seaandlakeice",
        "sealakeice",
        "Sea & Lake Ice",
        "sea & lake ice",
    ],
    "earthquakes": ["Earthquakes", "earthquakes", "earthquake"],
    "earthquake": ["Earthquakes", "earthquakes", "earthquake"],
    "landslides": ["Landslides", "landslides", "landslide"],
    "landslide": ["Landslides", "landslides", "landslide"],
    "drought": ["Drought", "drought"],
    "dusthaze": ["Dust and Haze", "dustHaze", "dusthaze"],
    "tempextremes": ["Temperature Extremes", "tempExtremes", "tempextremes"],
}


class Database:
    """Dual-mode persistence engine: PostgreSQL 16 + PostGIS 3.4 (pooled) with SQLite WAL fallback + Redis."""

    def __init__(
        self,
        sqlite_path: str | None = None,
        database_url: str | None = None,
        redis_url: str | None = None,
    ) -> None:
        settings = get_settings()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._pg_pool: Any = None
        self._is_postgres: bool = False
        self._postgis_version: str | None = None
        self.sqlite_path = _resolve_writable_sqlite_path(sqlite_path)

        # Isolate tmp-file SQLite unit/integration tests unless redis_url is explicitly passed
        effective_redis_url = (
            ("" if sqlite_path is not None else settings.redis_url)
            if redis_url is None
            else redis_url
        )

        if sqlite_path is None and psycopg2 is not None:
            raw_db_url = database_url if database_url is not None else settings.database_url
            in_docker = os.path.exists("/.dockerenv")
            strict_pg = database_url is not None or in_docker
            is_local_pg = any(
                h in (raw_db_url or "") for h in ("@db:", "@localhost", "@127.0.0.1")
            )
            pg_timeout = 5 if strict_pg else (1 if is_local_pg else 8)
            pg_dsn = _normalize_pg_dsn(raw_db_url, connect_timeout=pg_timeout)

            if pg_dsn is not None:
                if not strict_pg and "@db:" in pg_dsn:
                    # Outside Docker, avoid slow DNS lookup on container host 'db'; probe 127.0.0.1 instead
                    pg_dsn = pg_dsn.replace("@db:", "@127.0.0.1:", 1)
                max_conns = 4 if os.environ.get("VERCEL") else 10
                try:
                    self._pg_pool = ThreadedConnectionPool(minconn=1, maxconn=max_conns, dsn=pg_dsn)
                    self._is_postgres = True
                except Exception:
                    if strict_pg:
                        raise
                    self._pg_pool = None
                    self._is_postgres = False

        self.cache = RedisCache(redis_url=effective_redis_url)
        self.quota_tracker = NewsQuotaTracker(redis_url=effective_redis_url)
        self.last_sync_at: str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cached_fallback_active: bool = False

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.sqlite_path, timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA cache_size=-8000;")
            self._conn = conn
        return self._conn

    @contextmanager
    def _pg_tx(self):
        conn = self._pg_pool.getconn()
        try:
            with conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    yield cur
        finally:
            self._pg_pool.putconn(conn, close=bool(conn.closed))

    def _refresh_sync_state_from_redis(self) -> tuple[str, bool]:
        r_sync, r_fb = self.cache.get_sync_state()
        if r_sync:
            self.last_sync_at = r_sync
        if r_fb is not None:
            self.cached_fallback_active = r_fb
        return (self.last_sync_at, self.cached_fallback_active)

    def _publish_sync_state(self) -> None:
        self.cache.set_sync_state(self.last_sync_at, self.cached_fallback_active)
        self.cache.invalidate_all()

    def close(self) -> None:
        with self._lock:
            if self._pg_pool is not None:
                self._pg_pool.closeall()
                self._pg_pool = None
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def init_schema(self) -> None:
        if self._is_postgres:
            if os.environ.get("VERCEL"):
                with self._pg_tx() as cur:
                    cur.execute("SELECT to_regclass('public.sync_run') IS NOT NULL AS ready;")
                    ready_row = cur.fetchone()
                    if ready_row and ready_row["ready"]:
                        cur.execute("SELECT PostGIS_Version() AS ver;")
                        ver_row = cur.fetchone()
                        if ver_row:
                            self._postgis_version = str(ver_row["ver"]).split(" ")[0]
                        return

            ddl = POSTGIS_SCHEMA_PATH.read_text(encoding="utf-8")
            with self._pg_tx() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s);", (74839201,))
                cur.execute(ddl)
                # Safe idempotent upgrades for pre-existing pgdata volumes
                cur.execute(
                    """
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS latest_observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS latest_geom GEOMETRY(Geometry, 4326);
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS latest_magnitude_value DOUBLE PRECISION;
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS latest_magnitude_unit VARCHAR(32);
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS min_lon DOUBLE PRECISION NOT NULL DEFAULT 0;
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS min_lat DOUBLE PRECISION NOT NULL DEFAULT 0;
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS max_lon DOUBLE PRECISION NOT NULL DEFAULT 0;
                    ALTER TABLE event ADD COLUMN IF NOT EXISTS max_lat DOUBLE PRECISION NOT NULL DEFAULT 0;
                    CREATE INDEX IF NOT EXISTS idx_country_boundary_geog ON country_boundary USING GIST ((geom::geography));
                    CREATE INDEX IF NOT EXISTS idx_event_observed_at ON event (latest_observed_at DESC, id ASC);
                    CREATE INDEX IF NOT EXISTS idx_event_latest_geom ON event USING GIST (latest_geom);
                    CREATE INDEX IF NOT EXISTS idx_article_match_article_url ON article_match (article_url);
                    SELECT PostGIS_Version() AS ver;
                    """
                )
                row = cur.fetchone()
                if row:
                    self._postgis_version = str(row["ver"]).split(" ")[0]
            return

        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS country_boundary (
                    iso_a3 TEXT PRIMARY KEY CHECK (iso_a3 <> '-99' AND length(trim(iso_a3)) = 3),
                    iso_a2 TEXT,
                    name TEXT NOT NULL,
                    bbox_json TEXT NOT NULL,
                    polygons_json TEXT NOT NULL,
                    dataset_version TEXT NOT NULL DEFAULT 'ne_10m_admin_0_v5.1.1'
                );

                CREATE TABLE IF NOT EXISTS country_profile (
                    iso_a3 TEXT PRIMARY KEY REFERENCES country_boundary(iso_a3) ON DELETE CASCADE,
                    iso_a2 TEXT,
                    name TEXT NOT NULL,
                    population INTEGER CHECK (population IS NULL OR population >= 0),
                    area_sq_km REAL CHECK (area_sq_km IS NULL OR area_sq_km >= 0),
                    population_density INTEGER,
                    currencies_json TEXT NOT NULL DEFAULT '{}',
                    retrieved_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS event (
                    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
                    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
                    category TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
                    closed_at TEXT,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    first_seen_at TEXT NOT NULL,
                    last_updated_at TEXT NOT NULL,
                    latest_observed_at TEXT NOT NULL,
                    latest_geom_json TEXT NOT NULL,
                    latest_magnitude_value REAL,
                    latest_magnitude_unit TEXT,
                    min_lon REAL NOT NULL,
                    min_lat REAL NOT NULL,
                    max_lon REAL NOT NULL,
                    max_lat REAL NOT NULL,
                    news_enriched_on_open INTEGER NOT NULL DEFAULT 0,
                    news_enriched_on_close INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_event_category_status ON event (category, status);
                CREATE INDEX IF NOT EXISTS idx_event_last_updated ON event (last_updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_event_observed_at ON event (latest_observed_at DESC);
                CREATE INDEX IF NOT EXISTS idx_event_bbox ON event (min_lon, max_lon, min_lat, max_lat);

                CREATE TABLE IF NOT EXISTS observation (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL REFERENCES event(id) ON DELETE CASCADE,
                    observed_at TEXT NOT NULL,
                    geom_json TEXT NOT NULL,
                    magnitude_value REAL,
                    magnitude_unit TEXT,
                    UNIQUE (event_id, observed_at)
                );
                CREATE INDEX IF NOT EXISTS idx_observation_event_time ON observation (event_id, observed_at DESC);

                CREATE TABLE IF NOT EXISTS event_country (
                    event_id TEXT NOT NULL REFERENCES event(id) ON DELETE CASCADE,
                    iso_a3 TEXT NOT NULL REFERENCES country_boundary(iso_a3) ON DELETE CASCADE,
                    match_method TEXT NOT NULL CHECK (match_method IN ('intersects', 'coastal_proximity')),
                    PRIMARY KEY (event_id, iso_a3)
                );
                CREATE INDEX IF NOT EXISTS idx_event_country_iso ON event_country (iso_a3);

                CREATE TABLE IF NOT EXISTS article (
                    canonical_url TEXT PRIMARY KEY,
                    original_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    publisher TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_article_published_at ON article (published_at DESC);

                CREATE TABLE IF NOT EXISTS article_match (
                    event_id TEXT NOT NULL REFERENCES event(id) ON DELETE CASCADE,
                    article_url TEXT NOT NULL REFERENCES article(canonical_url) ON DELETE CASCADE,
                    score INTEGER NOT NULL CHECK (score >= 0 AND score <= 100),
                    confidence_label TEXT NOT NULL CHECK (confidence_label IN ('Strong', 'Moderate', 'Weak')),
                    match_reasons_json TEXT NOT NULL DEFAULT '[]',
                    algorithm_version TEXT NOT NULL DEFAULT 'v1',
                    PRIMARY KEY (event_id, article_url)
                );
                CREATE INDEX IF NOT EXISTS idx_article_match_event_score ON article_match (event_id, score DESC);
                CREATE INDEX IF NOT EXISTS idx_article_match_article_url ON article_match (article_url);

                CREATE TABLE IF NOT EXISTS sync_run (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL CHECK (provider IN ('eonet', 'rest_countries', 'newsapi')),
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'partial', 'error', 'rate_limited')),
                    records_processed INTEGER NOT NULL DEFAULT 0,
                    error_class TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_sync_run_provider_started ON sync_run (provider, started_at DESC);
                """
            )

    def seed_boundaries_and_profiles(self) -> None:
        boundaries = load_admin0_boundaries()
        profiles = get_fallback_country_profiles()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if self._is_postgres:
            boundary_rows = [
                (
                    b["iso_a3"],
                    b["iso_a2"],
                    b["name"],
                    json.dumps(
                        {
                            "type": "MultiPolygon",
                            "coordinates": [[ring] for ring in b["polygons"]],
                        }
                    ),
                    b["dataset_version"],
                )
                for b in boundaries
                if b["iso_a3"] != "-99" and b.get("polygons")
            ]
            profile_rows = [
                (
                    p["iso_a3"],
                    p["iso_a2"],
                    p["name"],
                    p["population"],
                    p["area_sq_km"],
                    p["population_density"],
                    json.dumps(p["currencies"]),
                    p.get("retrieved_at") or now_iso,
                )
                for iso3, p in profiles.items()
                if iso3 != "-99"
            ]
            with self._pg_tx() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO country_boundary (iso_a3, iso_a2, name, geom, dataset_version)
                    VALUES %s
                    ON CONFLICT (iso_a3) DO UPDATE SET
                        iso_a2 = EXCLUDED.iso_a2,
                        name = EXCLUDED.name,
                        geom = EXCLUDED.geom,
                        dataset_version = EXCLUDED.dataset_version
                    """,
                    boundary_rows,
                    template="(%s, %s, %s, ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), 3)), %s)",
                )
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO country_profile (iso_a3, iso_a2, name, population, area_sq_km, population_density, currencies, retrieved_at)
                    VALUES %s
                    ON CONFLICT (iso_a3) DO UPDATE SET
                        iso_a2 = EXCLUDED.iso_a2,
                        name = EXCLUDED.name,
                        population = EXCLUDED.population,
                        area_sq_km = EXCLUDED.area_sq_km,
                        population_density = EXCLUDED.population_density,
                        currencies = EXCLUDED.currencies,
                        retrieved_at = EXCLUDED.retrieved_at
                    """,
                    profile_rows,
                    template="(%s, %s, %s, %s, %s, %s, %s::jsonb, %s::timestamptz)",
                )
            self.cache.invalidate_all()
            return

        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO country_boundary (iso_a3, iso_a2, name, bbox_json, polygons_json, dataset_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(iso_a3) DO UPDATE SET
                    iso_a2 = excluded.iso_a2,
                    name = excluded.name,
                    bbox_json = excluded.bbox_json,
                    polygons_json = excluded.polygons_json,
                    dataset_version = excluded.dataset_version
                """,
                [
                    (
                        b["iso_a3"],
                        b["iso_a2"],
                        b["name"],
                        json.dumps(b["bbox"]),
                        json.dumps(b["polygons"]),
                        b["dataset_version"],
                    )
                    for b in boundaries
                    if b["iso_a3"] != "-99"
                ],
            )
            conn.executemany(
                """
                INSERT INTO country_profile (iso_a3, iso_a2, name, population, area_sq_km, population_density, currencies_json, retrieved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(iso_a3) DO UPDATE SET
                    iso_a2 = excluded.iso_a2,
                    name = excluded.name,
                    population = excluded.population,
                    area_sq_km = excluded.area_sq_km,
                    population_density = excluded.population_density,
                    currencies_json = excluded.currencies_json,
                    retrieved_at = excluded.retrieved_at
                """,
                [
                    (
                        p["iso_a3"],
                        p["iso_a2"],
                        p["name"],
                        p["population"],
                        p["area_sq_km"],
                        p["population_density"],
                        json.dumps(p["currencies"]),
                        p.get("retrieved_at") or now_iso,
                    )
                    for iso3, p in profiles.items()
                    if iso3 != "-99"
                ],
            )
        self.cache.invalidate_all()

    def resolve_countries_spatial(self, geometries: list[dict]) -> list[dict]:
        """Resolve GeoJSON geometries via PostGIS ST_Intersects + ST_DWithin (or local fallback)."""
        valid_geoms = [json.dumps(g) for g in geometries if isinstance(g, dict)]
        if not valid_geoms:
            return []
        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(_PG_ADHOC_SPATIAL_SQL, (json.dumps(valid_geoms),))
                return [dict(r) for r in cur.fetchall()]
        return resolve_event_countries(geometries)

    def log_sync_run(
        self,
        provider: str,
        started_at: str,
        outcome: str,
        records_processed: int,
        error_class: str | None = None,
    ) -> None:
        ended_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        normalized_outcome = outcome if outcome in ("success", "partial", "error", "rate_limited") else "partial"
        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    INSERT INTO sync_run (provider, started_at, ended_at, outcome, records_processed, error_class)
                    VALUES (%s::varchar, %s::timestamptz, %s::timestamptz, %s::varchar, %s, %s)
                    """,
                    (provider, started_at, ended_at, normalized_outcome, records_processed, error_class),
                )
            return

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_run (provider, started_at, ended_at, outcome, records_processed, error_class)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (provider, started_at, ended_at, normalized_outcome, records_processed, error_class),
            )

    def upsert_event_with_observations(
        self,
        event_data: dict,
        resolve_spatial_and_news: bool = True,
    ) -> None:
        """Idempotently upsert a single event, its observations, spatial country matches, and articles."""
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        dedup_obs: dict[str, dict] = {}
        for o in event_data.get("observations") or []:
            dedup_obs[o["observed_at"]] = o
        observations = sorted(dedup_obs.values(), key=lambda o: o["observed_at"])
        if not observations:
            return
        latest_obs = observations[-1]
        geoms = [o["geom"] for o in observations]
        bbox = extract_geometry_bbox(geoms) or (0.0, 0.0, 0.0, 0.0)

        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    INSERT INTO event (
                        id, title, category, status, closed_at, sources,
                        first_seen_at, last_updated_at, latest_observed_at,
                        latest_geom, latest_magnitude_value, latest_magnitude_unit,
                        min_lon, min_lat, max_lon, max_lat,
                        news_enriched_on_open, news_enriched_on_close
                    )
                    VALUES (
                        %s, %s, %s, %s, %s::timestamptz, %s::jsonb,
                        %s::timestamptz, %s::timestamptz, %s::timestamptz,
                        ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), %s, %s,
                        %s, %s, %s, %s,
                        FALSE, FALSE
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        title = EXCLUDED.title,
                        category = EXCLUDED.category,
                        status = EXCLUDED.status,
                        closed_at = EXCLUDED.closed_at,
                        sources = EXCLUDED.sources,
                        last_updated_at = EXCLUDED.last_updated_at,
                        latest_observed_at = CASE
                            WHEN EXCLUDED.latest_observed_at >= event.latest_observed_at THEN EXCLUDED.latest_observed_at
                            ELSE event.latest_observed_at
                        END,
                        latest_geom = CASE
                            WHEN EXCLUDED.latest_observed_at >= event.latest_observed_at THEN EXCLUDED.latest_geom
                            ELSE event.latest_geom
                        END,
                        latest_magnitude_value = CASE
                            WHEN EXCLUDED.latest_observed_at >= event.latest_observed_at THEN EXCLUDED.latest_magnitude_value
                            ELSE event.latest_magnitude_value
                        END,
                        latest_magnitude_unit = CASE
                            WHEN EXCLUDED.latest_observed_at >= event.latest_observed_at THEN EXCLUDED.latest_magnitude_unit
                            ELSE event.latest_magnitude_unit
                        END,
                        min_lon = LEAST(event.min_lon, EXCLUDED.min_lon),
                        min_lat = LEAST(event.min_lat, EXCLUDED.min_lat),
                        max_lon = GREATEST(event.max_lon, EXCLUDED.max_lon),
                        max_lat = GREATEST(event.max_lat, EXCLUDED.max_lat)
                    """,
                    (
                        event_data["id"],
                        event_data["title"],
                        event_data["category"],
                        event_data["status"],
                        event_data.get("closed_at"),
                        json.dumps(event_data.get("sources") or []),
                        observations[0]["observed_at"],
                        now_iso,
                        latest_obs["observed_at"],
                        json.dumps(latest_obs["geom"]),
                        latest_obs.get("magnitude_value"),
                        latest_obs.get("magnitude_unit"),
                        bbox[0],
                        bbox[1],
                        bbox[2],
                        bbox[3],
                    ),
                )
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO observation (event_id, observed_at, geom, magnitude_value, magnitude_unit)
                    VALUES %s
                    ON CONFLICT (event_id, observed_at) DO UPDATE SET
                        geom = EXCLUDED.geom,
                        magnitude_value = EXCLUDED.magnitude_value,
                        magnitude_unit = EXCLUDED.magnitude_unit
                    """,
                    [
                        (
                            event_data["id"],
                            obs["observed_at"],
                            json.dumps(obs["geom"]),
                            obs.get("magnitude_value"),
                            obs.get("magnitude_unit"),
                        )
                        for obs in observations
                    ],
                    template="(%s, %s::timestamptz, ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), %s, %s)",
                )
                if resolve_spatial_and_news:
                    cur.execute(_PG_POSTGIS_COUNTRY_SQL, (event_data["id"],))
                    country_matches = [dict(r) for r in cur.fetchall()]
                    cur.execute("DELETE FROM event_country WHERE event_id = %s", (event_data["id"],))
                    ec_rows = [
                        (event_data["id"], cm["iso_a3"], cm["match_method"])
                        for cm in country_matches
                        if cm["iso_a3"] != "-99"
                    ]
                    if ec_rows:
                        psycopg2.extras.execute_values(
                            cur,
                            """
                            INSERT INTO event_country (event_id, iso_a3, match_method)
                            VALUES %s
                            ON CONFLICT (event_id, iso_a3) DO UPDATE SET
                                match_method = CASE
                                    WHEN event_country.match_method = 'intersects' THEN 'intersects'
                                    ELSE EXCLUDED.match_method
                                END
                            """,
                            ec_rows,
                        )
                    cur.execute(
                        "SELECT COUNT(*) AS cnt FROM article_match WHERE event_id = %s",
                        (event_data["id"],),
                    )
                    existing_art_cnt = int(cur.fetchone()["cnt"])
                    if existing_art_cnt == 0:
                        country_names = [cm["name"] for cm in country_matches]
                        event_dates = [o["observed_at"] for o in observations]
                        curated_candidates = _build_curated_fallback_articles(
                            event_id=event_data["id"],
                            event_title=event_data["title"],
                            event_category=event_data["category"],
                            country_names=country_names,
                            event_dates=event_dates,
                        )
                        scored_articles = score_and_rank_articles(
                            articles=curated_candidates,
                            event_title=event_data["title"],
                            event_category=event_data["category"],
                            country_names=country_names,
                            event_dates=event_dates,
                            min_score=25,
                        )
                        self._upsert_scored_articles_pg(cur, event_data["id"], scored_articles, now_iso)
            self.cache.invalidate_all()
            return

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO event (
                    id, title, category, status, closed_at, sources_json,
                    first_seen_at, last_updated_at, latest_observed_at,
                    latest_geom_json, latest_magnitude_value, latest_magnitude_unit,
                    min_lon, min_lat, max_lon, max_lat,
                    news_enriched_on_open, news_enriched_on_close
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    category = excluded.category,
                    status = excluded.status,
                    closed_at = excluded.closed_at,
                    sources_json = excluded.sources_json,
                    last_updated_at = excluded.last_updated_at,
                    latest_observed_at = CASE
                        WHEN excluded.latest_observed_at >= event.latest_observed_at THEN excluded.latest_observed_at
                        ELSE event.latest_observed_at
                    END,
                    latest_geom_json = CASE
                        WHEN excluded.latest_observed_at >= event.latest_observed_at THEN excluded.latest_geom_json
                        ELSE event.latest_geom_json
                    END,
                    latest_magnitude_value = CASE
                        WHEN excluded.latest_observed_at >= event.latest_observed_at THEN excluded.latest_magnitude_value
                        ELSE event.latest_magnitude_value
                    END,
                    latest_magnitude_unit = CASE
                        WHEN excluded.latest_observed_at >= event.latest_observed_at THEN excluded.latest_magnitude_unit
                        ELSE event.latest_magnitude_unit
                    END,
                    min_lon = MIN(event.min_lon, excluded.min_lon),
                    min_lat = MIN(event.min_lat, excluded.min_lat),
                    max_lon = MAX(event.max_lon, excluded.max_lon),
                    max_lat = MAX(event.max_lat, excluded.max_lat)
                """,
                (
                    event_data["id"],
                    event_data["title"],
                    event_data["category"],
                    event_data["status"],
                    event_data.get("closed_at"),
                    json.dumps(event_data.get("sources") or []),
                    observations[0]["observed_at"],
                    now_iso,
                    latest_obs["observed_at"],
                    json.dumps(latest_obs["geom"]),
                    latest_obs.get("magnitude_value"),
                    latest_obs.get("magnitude_unit"),
                    bbox[0],
                    bbox[1],
                    bbox[2],
                    bbox[3],
                ),
            )

            conn.executemany(
                """
                INSERT INTO observation (event_id, observed_at, geom_json, magnitude_value, magnitude_unit)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(event_id, observed_at) DO UPDATE SET
                    geom_json = excluded.geom_json,
                    magnitude_value = excluded.magnitude_value,
                    magnitude_unit = excluded.magnitude_unit
                """,
                [
                    (
                        event_data["id"],
                        obs["observed_at"],
                        json.dumps(obs["geom"]),
                        obs.get("magnitude_value"),
                        obs.get("magnitude_unit"),
                    )
                    for obs in observations
                ],
            )

            if resolve_spatial_and_news:
                country_matches = resolve_event_countries(geoms)
                conn.execute("DELETE FROM event_country WHERE event_id = ?", (event_data["id"],))
                for cm in country_matches:
                    if cm["iso_a3"] == "-99":
                        continue
                    conn.execute(
                        """
                        INSERT INTO event_country (event_id, iso_a3, match_method)
                        VALUES (?, ?, ?)
                        ON CONFLICT(event_id, iso_a3) DO UPDATE SET
                            match_method = CASE
                                WHEN event_country.match_method = 'intersects' THEN 'intersects'
                                ELSE excluded.match_method
                            END
                        """,
                        (event_data["id"], cm["iso_a3"], cm["match_method"]),
                    )

                existing_art_cnt = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM article_match WHERE event_id = ?",
                    (event_data["id"],),
                ).fetchone()["cnt"]
                if existing_art_cnt == 0:
                    country_names = [cm["name"] for cm in country_matches]
                    event_dates = [o["observed_at"] for o in observations]
                    curated_candidates = _build_curated_fallback_articles(
                        event_id=event_data["id"],
                        event_title=event_data["title"],
                        event_category=event_data["category"],
                        country_names=country_names,
                        event_dates=event_dates,
                    )
                    scored_articles = score_and_rank_articles(
                        articles=curated_candidates,
                        event_title=event_data["title"],
                        event_category=event_data["category"],
                        country_names=country_names,
                        event_dates=event_dates,
                        min_score=25,
                    )
                    self._upsert_scored_articles_in_tx(conn, event_data["id"], scored_articles, now_iso)
        self.cache.invalidate_all()

    def _upsert_scored_articles_pg(
        self,
        cur: Any,
        event_id: str,
        scored_articles: list[dict],
        now_iso: str,
    ) -> None:
        if not scored_articles:
            return
        dedup_art = {a["canonical_url"]: a for a in scored_articles}
        art_rows = [
            (
                a["canonical_url"],
                a["original_url"],
                a["title"],
                a.get("description"),
                a["publisher"],
                a["published_at"],
                now_iso,
            )
            for a in dedup_art.values()
        ]
        match_rows = [
            (
                event_id,
                a["canonical_url"],
                a["score"],
                a["confidence_label"],
                json.dumps(a["match_reasons"]),
                a.get("algorithm_version") or ALGORITHM_VERSION,
            )
            for a in dedup_art.values()
        ]
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO article (canonical_url, original_url, title, description, publisher, published_at, retrieved_at)
            VALUES %s
            ON CONFLICT (canonical_url) DO UPDATE SET
                title = EXCLUDED.title,
                description = EXCLUDED.description,
                publisher = EXCLUDED.publisher,
                published_at = EXCLUDED.published_at,
                retrieved_at = EXCLUDED.retrieved_at
            """,
            art_rows,
            template="(%s, %s, %s, %s, %s, %s::timestamptz, %s::timestamptz)",
        )
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO article_match (event_id, article_url, score, confidence_label, match_reasons, algorithm_version)
            VALUES %s
            ON CONFLICT (event_id, article_url) DO UPDATE SET
                score = EXCLUDED.score,
                confidence_label = EXCLUDED.confidence_label,
                match_reasons = EXCLUDED.match_reasons,
                algorithm_version = EXCLUDED.algorithm_version
            """,
            match_rows,
            template="(%s, %s, %s, %s, %s::jsonb, %s)",
        )

    def _upsert_scored_articles_in_tx(
        self,
        conn: sqlite3.Connection,
        event_id: str,
        scored_articles: list[dict],
        now_iso: str,
    ) -> None:
        for art in scored_articles:
            conn.execute(
                """
                INSERT INTO article (canonical_url, original_url, title, description, publisher, published_at, retrieved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_url) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    publisher = excluded.publisher,
                    published_at = excluded.published_at,
                    retrieved_at = excluded.retrieved_at
                """,
                (
                    art["canonical_url"],
                    art["original_url"],
                    art["title"],
                    art.get("description"),
                    art["publisher"],
                    art["published_at"],
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO article_match (event_id, article_url, score, confidence_label, match_reasons_json, algorithm_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id, article_url) DO UPDATE SET
                    score = excluded.score,
                    confidence_label = excluded.confidence_label,
                    match_reasons_json = excluded.match_reasons_json,
                    algorithm_version = excluded.algorithm_version
                """,
                (
                    event_id,
                    art["canonical_url"],
                    art["score"],
                    art["confidence_label"],
                    json.dumps(art["match_reasons"]),
                    art.get("algorithm_version") or ALGORITHM_VERSION,
                ),
            )

    def bulk_upsert_events_fast(self, events: list[dict]) -> None:
        """Fast transactional batch upsert for high-volume (2,000+) event ingestion & benchmarking."""
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        event_rows_by_id: dict[str, tuple] = {}
        obs_rows_by_key: dict[tuple[str, str], tuple] = {}
        for ev in events:
            observations = ev.get("observations") or []
            if not observations:
                continue
            latest_obs = max(observations, key=lambda o: o["observed_at"])
            earliest_obs = min(observations, key=lambda o: o["observed_at"])
            geoms = [o["geom"] for o in observations]
            bbox = extract_geometry_bbox(geoms) or (0.0, 0.0, 0.0, 0.0)
            event_rows_by_id[ev["id"]] = (
                ev["id"],
                ev["title"],
                ev["category"],
                ev["status"],
                ev.get("closed_at"),
                json.dumps(ev.get("sources") or []),
                earliest_obs["observed_at"],
                now_iso,
                latest_obs["observed_at"],
                json.dumps(latest_obs["geom"]),
                latest_obs.get("magnitude_value"),
                latest_obs.get("magnitude_unit"),
                bbox[0],
                bbox[1],
                bbox[2],
                bbox[3],
            )
            for obs in observations:
                obs_rows_by_key[(ev["id"], obs["observed_at"])] = (
                    ev["id"],
                    obs["observed_at"],
                    json.dumps(obs["geom"]),
                    obs.get("magnitude_value"),
                    obs.get("magnitude_unit"),
                )

        event_rows = list(event_rows_by_id.values())
        obs_rows = list(obs_rows_by_key.values())
        if not event_rows:
            return

        if self._is_postgres:
            with self._pg_tx() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO event (
                        id, title, category, status, closed_at, sources,
                        first_seen_at, last_updated_at, latest_observed_at,
                        latest_geom, latest_magnitude_value, latest_magnitude_unit,
                        min_lon, min_lat, max_lon, max_lat,
                        news_enriched_on_open, news_enriched_on_close
                    )
                    VALUES %s
                    ON CONFLICT (id) DO UPDATE SET
                        title = EXCLUDED.title,
                        category = EXCLUDED.category,
                        status = EXCLUDED.status,
                        closed_at = EXCLUDED.closed_at,
                        last_updated_at = EXCLUDED.last_updated_at,
                        latest_observed_at = EXCLUDED.latest_observed_at,
                        latest_geom = EXCLUDED.latest_geom,
                        min_lon = EXCLUDED.min_lon,
                        min_lat = EXCLUDED.min_lat,
                        max_lon = EXCLUDED.max_lon,
                        max_lat = EXCLUDED.max_lat
                    """,
                    event_rows,
                    template=(
                        "(%s, %s, %s, %s, %s::timestamptz, %s::jsonb, "
                        "%s::timestamptz, %s::timestamptz, %s::timestamptz, "
                        "ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), %s, %s, "
                        "%s, %s, %s, %s, TRUE, FALSE)"
                    ),
                    page_size=500,
                )
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO observation (event_id, observed_at, geom, magnitude_value, magnitude_unit)
                    VALUES %s
                    ON CONFLICT (event_id, observed_at) DO UPDATE SET
                        geom = EXCLUDED.geom,
                        magnitude_value = EXCLUDED.magnitude_value,
                        magnitude_unit = EXCLUDED.magnitude_unit
                    """,
                    obs_rows,
                    template="(%s, %s::timestamptz, ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), %s, %s)",
                    page_size=500,
                )
            self.cache.invalidate_all()
            return

        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO event (
                    id, title, category, status, closed_at, sources_json,
                    first_seen_at, last_updated_at, latest_observed_at,
                    latest_geom_json, latest_magnitude_value, latest_magnitude_unit,
                    min_lon, min_lat, max_lon, max_lat,
                    news_enriched_on_open, news_enriched_on_close
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    category = excluded.category,
                    status = excluded.status,
                    closed_at = excluded.closed_at,
                    last_updated_at = excluded.last_updated_at,
                    latest_observed_at = excluded.latest_observed_at,
                    latest_geom_json = excluded.latest_geom_json,
                    min_lon = excluded.min_lon,
                    min_lat = excluded.min_lat,
                    max_lon = excluded.max_lon,
                    max_lat = excluded.max_lat
                """,
                event_rows,
            )
            conn.executemany(
                """
                INSERT INTO observation (event_id, observed_at, geom_json, magnitude_value, magnitude_unit)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(event_id, observed_at) DO UPDATE SET
                    geom_json = excluded.geom_json,
                    magnitude_value = excluded.magnitude_value,
                    magnitude_unit = excluded.magnitude_unit
                """,
                obs_rows,
            )
        self.cache.invalidate_all()

    def seed_initial_data(self) -> None:
        """Seed Natural Earth Admin 0 boundaries, country profiles, and curated EONET events."""
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM country_boundary) AS cb_cnt,
                        (SELECT COUNT(*) FROM event) AS ev_cnt,
                        (SELECT COUNT(*) FROM sync_run WHERE started_at > NOW() - INTERVAL '15 seconds') AS recent_syncs,
                        (SELECT MAX(ended_at) FROM sync_run WHERE outcome = 'success') AS latest_sync
                    """
                )
                chk = cur.fetchone()
                if chk and chk["cb_cnt"] >= 200 and chk["ev_cnt"] >= 25 and (
                    bool(os.environ.get("VERCEL")) or chk["recent_syncs"] >= 3
                ):
                    if chk["latest_sync"]:
                        self.last_sync_at = _to_iso_utc(chk["latest_sync"]) or self.last_sync_at
                    self._refresh_sync_state_from_redis()
                    return

                cur.execute("SELECT pg_advisory_xact_lock(%s);", (74839202,))
                cur.execute(
                    """
                    DELETE FROM article
                    WHERE original_url LIKE '%reuters.com/world/%-satellite-report%'
                       OR original_url LIKE '%apnews.com/article/%'
                       OR original_url LIKE '%earthobservatory.nasa.gov/IOTD/%'
                       OR original_url LIKE '%example.org/%'
                    """
                )
            self.seed_boundaries_and_profiles()
            seed_events = get_seed_eonet_events()
            for ev in seed_events:
                self.upsert_event_with_observations(ev, resolve_spatial_and_news=True)
            self.last_sync_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.log_sync_run("eonet", started, "success", len(seed_events))
            self.log_sync_run("rest_countries", started, "success", len(get_fallback_country_profiles()))
            self.log_sync_run("newsapi", started, "success", len(seed_events) * 3)
            self._publish_sync_state()
            return

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                DELETE FROM article
                WHERE original_url LIKE '%reuters.com/world/%-satellite-report%'
                   OR original_url LIKE '%apnews.com/article/%'
                   OR original_url LIKE '%earthobservatory.nasa.gov/IOTD/%'
                   OR original_url LIKE '%example.org/%'
                """
            )
        self.seed_boundaries_and_profiles()
        seed_events = get_seed_eonet_events()
        for ev in seed_events:
            self.upsert_event_with_observations(ev, resolve_spatial_and_news=True)
        self.last_sync_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.log_sync_run("eonet", started, "success", len(seed_events))
        self.log_sync_run("rest_countries", started, "success", len(get_fallback_country_profiles()))
        self.log_sync_run("newsapi", started, "success", len(seed_events) * 3)
        self._publish_sync_state()

    async def run_live_sync(self, force_offline: bool = False) -> dict:
        """Run full multi-provider synchronization pipeline (EONET -> Spatial -> REST Countries -> NewsAPI)."""
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        eonet_res = await fetch_eonet_events(include_closed=True, force_offline=force_offline)
        events = eonet_res["events"]
        for ev in events:
            self.upsert_event_with_observations(ev, resolve_spatial_and_news=True)

        self.log_sync_run(
            "eonet",
            started,
            eonet_res["outcome"],
            len(events),
            eonet_res.get("error_class"),
        )

        # Enrich any matched ISO codes via REST Countries
        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute("SELECT DISTINCT iso_a3 FROM event_country WHERE iso_a3 <> '-99'")
                iso_codes = [r["iso_a3"] for r in cur.fetchall()]
        else:
            with self._lock, self._connect() as conn:
                iso_rows = conn.execute("SELECT DISTINCT iso_a3 FROM event_country WHERE iso_a3 <> '-99'").fetchall()
                iso_codes = [r["iso_a3"] for r in iso_rows]

        rc_started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        profiles = await fetch_country_profiles(iso_codes, force_offline=force_offline)
        if profiles:
            if self._is_postgres:
                p_rows = [
                    (
                        iso3,
                        p["iso_a2"],
                        p["name"],
                        p["population"],
                        p["area_sq_km"],
                        p["population_density"],
                        json.dumps(p["currencies"]),
                        p["retrieved_at"],
                    )
                    for iso3, p in profiles.items()
                    if iso3 != "-99"
                ]
                with self._pg_tx() as cur:
                    psycopg2.extras.execute_values(
                        cur,
                        """
                        INSERT INTO country_profile (iso_a3, iso_a2, name, population, area_sq_km, population_density, currencies, retrieved_at)
                        VALUES %s
                        ON CONFLICT (iso_a3) DO UPDATE SET
                            population = EXCLUDED.population,
                            area_sq_km = EXCLUDED.area_sq_km,
                            population_density = EXCLUDED.population_density,
                            currencies = EXCLUDED.currencies,
                            retrieved_at = EXCLUDED.retrieved_at
                        """,
                        p_rows,
                        template="(%s, %s, %s, %s, %s, %s, %s::jsonb, %s::timestamptz)",
                    )
            else:
                with self._lock, self._connect() as conn:
                    for iso3, p in profiles.items():
                        conn.execute(
                            """
                            INSERT INTO country_profile (iso_a3, iso_a2, name, population, area_sq_km, population_density, currencies_json, retrieved_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(iso_a3) DO UPDATE SET
                                population = excluded.population,
                                area_sq_km = excluded.area_sq_km,
                                population_density = excluded.population_density,
                                currencies_json = excluded.currencies_json,
                                retrieved_at = excluded.retrieved_at
                            """,
                            (
                                iso3,
                                p["iso_a2"],
                                p["name"],
                                p["population"],
                                p["area_sq_km"],
                                p["population_density"],
                                json.dumps(p["currencies"]),
                                p["retrieved_at"],
                            ),
                        )
        self.log_sync_run("rest_countries", rc_started, "success", len(profiles))

        # Enrich up to 5 events needing discovery or closure news enrichment (FR-10, NFR-09)
        news_started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        news_count = 0
        news_outcome = "success"
        news_error_class: str | None = None
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        countries_map: dict[str, list[str]] = {}

        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    SELECT id, status FROM event
                    WHERE (status = 'open' AND news_enriched_on_open = FALSE)
                       OR (status = 'closed' AND news_enriched_on_close = FALSE)
                    ORDER BY latest_observed_at DESC
                    LIMIT 5
                    """
                )
                target_ids = [r["id"] for r in cur.fetchall()]
                ev_by_id = {ev["id"]: ev for ev in events}
                target_events = [ev_by_id[eid] for eid in target_ids if eid in ev_by_id]
                if not target_events:
                    target_events = events[:5]
                if target_events:
                    t_ids = [ev["id"] for ev in target_events]
                    cur.execute(
                        """
                        SELECT ec.event_id, cp.name
                        FROM event_country ec
                        JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                        WHERE ec.event_id = ANY(%s) AND ec.iso_a3 <> '-99'
                        ORDER BY ec.match_method ASC, cp.name ASC
                        """,
                        (t_ids,),
                    )
                    for cr in cur.fetchall():
                        countries_map.setdefault(cr["event_id"], []).append(cr["name"])
        else:
            with self._lock, self._connect() as conn:
                target_rows = conn.execute(
                    """
                    SELECT id, status FROM event
                    WHERE (status = 'open' AND news_enriched_on_open = 0)
                       OR (status = 'closed' AND news_enriched_on_close = 0)
                    ORDER BY latest_observed_at DESC
                    LIMIT 5
                    """
                ).fetchall()
                target_ids = [r["id"] for r in target_rows]
                ev_by_id = {ev["id"]: ev for ev in events}
                target_events = [ev_by_id[eid] for eid in target_ids if eid in ev_by_id]
                if not target_events:
                    target_events = events[:5]

                if target_events:
                    t_ids = [ev["id"] for ev in target_events]
                    ph = ",".join("?" for _ in t_ids)
                    for cr in conn.execute(
                        f"""
                        SELECT ec.event_id, cp.name
                        FROM event_country ec
                        JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                        WHERE ec.event_id IN ({ph}) AND ec.iso_a3 <> '-99'
                        ORDER BY ec.match_method ASC, cp.name ASC
                        """,
                        t_ids,
                    ).fetchall():
                        countries_map.setdefault(cr["event_id"], []).append(cr["name"])

        for ev in target_events:
            res = await fetch_event_news(
                event_id=ev["id"],
                event_title=ev["title"],
                event_category=ev["category"],
                country_names=countries_map.get(ev["id"], []),
                event_dates=[o["observed_at"] for o in ev["observations"]],
                quota_tracker=self.quota_tracker,
                force_offline=force_offline,
            )
            if res["outcome"] == "rate_limited":
                news_outcome = "rate_limited"
                news_error_class = res.get("error_class") or "QuotaExhausted"
            elif res.get("error_class") and news_outcome == "success":
                news_outcome = "partial"
                news_error_class = res.get("error_class")
            if res["articles"]:
                if self._is_postgres:
                    with self._pg_tx() as cur:
                        self._upsert_scored_articles_pg(cur, ev["id"], res["articles"], now_iso)
                        if ev["status"] == "closed":
                            cur.execute(
                                "UPDATE event SET news_enriched_on_close = TRUE, news_enriched_on_open = TRUE WHERE id = %s",
                                (ev["id"],),
                            )
                        else:
                            cur.execute(
                                "UPDATE event SET news_enriched_on_open = TRUE WHERE id = %s",
                                (ev["id"],),
                            )
                else:
                    with self._lock, self._connect() as conn:
                        self._upsert_scored_articles_in_tx(conn, ev["id"], res["articles"], now_iso)
                        if ev["status"] == "closed":
                            conn.execute(
                                "UPDATE event SET news_enriched_on_close = 1, news_enriched_on_open = 1 WHERE id = ?",
                                (ev["id"],),
                            )
                        else:
                            conn.execute(
                                "UPDATE event SET news_enriched_on_open = 1 WHERE id = ?",
                                (ev["id"],),
                            )
            news_count += len(res["articles"])
        self.log_sync_run("newsapi", news_started, news_outcome, news_count, news_error_class)
        self.last_sync_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cached_fallback_active = eonet_res.get("error_class") is not None
        self._publish_sync_state()
        return {
            "status": "completed",
            "events_synced": len(events),
            "countries_synced": len(profiles),
            "last_updated": self.last_sync_at,
            "cached_fallback": self.cached_fallback_active,
        }

    def query_events(
        self,
        category: str | None = None,
        status: str | None = None,
        q: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        bbox: tuple[float, float, float, float] | None = None,
        limit: int = 200,
        cursor: int = 0,
    ) -> dict:
        """Query events with parameterized spatial bbox, category, status, date window, and text search."""
        last_sync_at, fallback_active = self._refresh_sync_state_from_redis()
        cache_key = self.cache.hash_params(
            {
                "category": category,
                "status": status,
                "q": q,
                "start_date": start_date,
                "end_date": end_date,
                "bbox": bbox,
                "limit": limit,
                "cursor": cursor,
            }
        )
        cached_resp = self.cache.get_json("events", cache_key)
        if cached_resp is not None:
            return {
                **cached_resp,
                "last_updated": last_sync_at,
                "last_updated_at": last_sync_at,
                "cached_fallback": fallback_active,
                "cache_freshness": "cached_fallback" if fallback_active else "fresh",
            }

        if self._is_postgres:
            result = self._query_events_pg(
                category=category,
                status=status,
                q=q,
                start_date=start_date,
                end_date=end_date,
                bbox=bbox,
                limit=limit,
                cursor=cursor,
                last_sync_at=last_sync_at,
                fallback_active=fallback_active,
            )
            self.cache.set_json("events", cache_key, result)
            return result

        clauses = ["1=1"]
        params: list[object] = []

        if category and category.lower() != "all":
            clean_cat = re.sub(r"[^a-z0-9]", "", category.lower())
            aliases = CATEGORY_ALIASES.get(clean_cat)
            if aliases:
                placeholders = ",".join("?" for _ in aliases)
                clauses.append(f"(e.category IN ({placeholders}) OR LOWER(e.category) = LOWER(?))")
                params.extend([*aliases, category.strip()])
            else:
                clauses.append("LOWER(e.category) = LOWER(?)")
                params.append(category.strip())

        if status and status.lower() != "all":
            clauses.append("LOWER(e.status) = LOWER(?)")
            params.append(status.strip())

        if q and q.strip():
            q_escaped = (
                q.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            q_like = f"%{q_escaped}%"
            clauses.append(
                "(e.id LIKE ? ESCAPE '\\' OR e.title LIKE ? ESCAPE '\\' OR e.category LIKE ? ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM event_country ec JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3 "
                "WHERE ec.event_id = e.id AND (cp.name LIKE ? ESCAPE '\\' OR cp.iso_a3 LIKE ? ESCAPE '\\' OR cp.iso_a2 LIKE ? ESCAPE '\\')"
                "))"
            )
            params.extend([q_like, q_like, q_like, q_like, q_like, q_like])

        if start_date and start_date.strip():
            clauses.append("e.latest_observed_at >= ?")
            params.append(start_date.strip())

        if end_date and end_date.strip():
            end_val = end_date.strip()
            if len(end_val) == 10:
                end_val = f"{end_val}T23:59:59Z"
            clauses.append("e.latest_observed_at <= ?")
            params.append(end_val)

        if bbox is not None:
            min_lon, min_lat, max_lon, max_lat = bbox
            clauses.append("e.max_lon >= ? AND e.min_lon <= ? AND e.max_lat >= ? AND e.min_lat <= ?")
            params.extend([min_lon, max_lon, min_lat, max_lat])

        where_sql = " AND ".join(clauses)

        with self._lock, self._connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM event e WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0

            rows = conn.execute(
                f"""
                SELECT
                    e.id, e.title, e.category, e.status, e.closed_at, e.sources_json,
                    e.first_seen_at, e.last_updated_at, e.latest_observed_at,
                    e.latest_geom_json, e.latest_magnitude_value, e.latest_magnitude_unit,
                    e.min_lon, e.min_lat, e.max_lon, e.max_lat
                FROM event e
                WHERE {where_sql}
                ORDER BY e.latest_observed_at DESC, e.id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, cursor],
            ).fetchall()

            event_ids = [r["id"] for r in rows]
            countries_by_event: dict[str, list[dict]] = {}
            obs_by_event: dict[str, list[dict]] = {}

            if event_ids:
                for chunk_start in range(0, len(event_ids), 250):
                    chunk = event_ids[chunk_start : chunk_start + 250]
                    placeholders = ",".join("?" for _ in chunk)
                    c_rows = conn.execute(
                        f"""
                        SELECT
                            ec.event_id, ec.iso_a3, ec.match_method,
                            cp.iso_a2, cp.name, cp.population, cp.area_sq_km,
                            cp.population_density, cp.currencies_json, cp.retrieved_at
                        FROM event_country ec
                        JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                        WHERE ec.event_id IN ({placeholders}) AND ec.iso_a3 <> '-99'
                        ORDER BY ec.match_method ASC, cp.name ASC
                        """,
                        chunk,
                    ).fetchall()
                    for cr in c_rows:
                        density = cr["population_density"]
                        countries_by_event.setdefault(cr["event_id"], []).append(
                            {
                                "iso_a3": cr["iso_a3"],
                                "iso_a2": cr["iso_a2"],
                                "name": cr["name"],
                                "match_method": cr["match_method"],
                                "population": cr["population"],
                                "area_sq_km": cr["area_sq_km"],
                                "population_density": density,
                                "density_label": format_density_label(density),
                                "currencies": json.loads(cr["currencies_json"] or "{}"),
                                "retrieved_at": cr["retrieved_at"],
                            }
                        )

                    o_rows = conn.execute(
                        f"""
                        SELECT event_id, observed_at, geom_json, magnitude_value, magnitude_unit
                        FROM observation
                        WHERE event_id IN ({placeholders})
                        ORDER BY observed_at ASC
                        """,
                        chunk,
                    ).fetchall()
                    for orow in o_rows:
                        geom = json.loads(orow["geom_json"])
                        obs_by_event.setdefault(orow["event_id"], []).append(
                            {
                                "observed_at": orow["observed_at"],
                                "geom": geom,
                                "geometry": geom,
                                "magnitude_value": orow["magnitude_value"],
                                "magnitude_unit": orow["magnitude_unit"],
                            }
                        )

            items = []
            for r in rows:
                eid = r["id"]
                latest_geom = json.loads(r["latest_geom_json"])
                obs_list = obs_by_event.get(eid) or [
                    {
                        "observed_at": r["latest_observed_at"],
                        "geom": latest_geom,
                        "geometry": latest_geom,
                        "magnitude_value": r["latest_magnitude_value"],
                        "magnitude_unit": r["latest_magnitude_unit"],
                    }
                ]
                items.append(
                    {
                        "id": eid,
                        "title": r["title"],
                        "category": r["category"],
                        "status": r["status"],
                        "closed_at": r["closed_at"],
                        "sources": json.loads(r["sources_json"] or "[]"),
                        "first_seen_at": r["first_seen_at"],
                        "last_updated_at": r["last_updated_at"],
                        "observed_at": r["latest_observed_at"],
                        "latest_observed_at": r["latest_observed_at"],
                        "geometry": latest_geom,
                        "magnitude_value": r["latest_magnitude_value"],
                        "magnitude_unit": r["latest_magnitude_unit"],
                        "bbox": [r["min_lon"], r["min_lat"], r["max_lon"], r["max_lat"]],
                        "observations": obs_list,
                        "countries": countries_by_event.get(eid, []),
                    }
                )

        next_cursor = str(cursor + limit) if (cursor + limit) < total else None
        result = {
            "items": items,
            "events": items,
            "total": total,
            "limit": limit,
            "cursor": str(cursor) if cursor else None,
            "next_cursor": next_cursor,
            "last_updated": last_sync_at,
            "last_updated_at": last_sync_at,
            "cached_fallback": fallback_active,
            "cache_freshness": "cached_fallback" if fallback_active else "fresh",
        }
        self.cache.set_json("events", cache_key, result)
        return result

    def _query_events_pg(
        self,
        category: str | None,
        status: str | None,
        q: str | None,
        start_date: str | None,
        end_date: str | None,
        bbox: tuple[float, float, float, float] | None,
        limit: int,
        cursor: int,
        last_sync_at: str,
        fallback_active: bool,
    ) -> dict:
        clauses = ["TRUE"]
        params: list[Any] = []

        if category and category.lower() != "all":
            clean_cat = re.sub(r"[^a-z0-9]", "", category.lower())
            aliases = CATEGORY_ALIASES.get(clean_cat)
            if aliases:
                clauses.append("(e.category = ANY(%s) OR LOWER(e.category) = LOWER(%s))")
                params.extend([aliases, category.strip()])
            else:
                clauses.append("LOWER(e.category) = LOWER(%s)")
                params.append(category.strip())

        if status and status.lower() != "all":
            clauses.append("LOWER(e.status) = LOWER(%s)")
            params.append(status.strip())

        if q and q.strip():
            q_escaped = (
                q.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            q_like = f"%{q_escaped}%"
            clauses.append(
                "(e.id ILIKE %s ESCAPE '\\' OR e.title ILIKE %s ESCAPE '\\' OR e.category ILIKE %s ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM event_country ec JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3 "
                "WHERE ec.event_id = e.id AND (cp.name ILIKE %s ESCAPE '\\' OR cp.iso_a3 ILIKE %s ESCAPE '\\' OR cp.iso_a2 ILIKE %s ESCAPE '\\')"
                "))"
            )
            params.extend([q_like, q_like, q_like, q_like, q_like, q_like])

        if start_date and start_date.strip():
            clauses.append("e.latest_observed_at >= %s::timestamptz")
            params.append(start_date.strip())

        if end_date and end_date.strip():
            end_val = end_date.strip()
            if len(end_val) == 10:
                end_val = f"{end_val}T23:59:59Z"
            clauses.append("e.latest_observed_at <= %s::timestamptz")
            params.append(end_val)

        if bbox is not None:
            min_lon, min_lat, max_lon, max_lat = bbox
            clauses.append(
                "EXISTS ("
                "SELECT 1 FROM observation o "
                "WHERE o.event_id = e.id "
                "AND ST_Intersects(o.geom, ST_MakeEnvelope(%s, %s, %s, %s, 4326))"
                ")"
            )
            params.extend([min_lon, min_lat, max_lon, max_lat])

        where_sql = " AND ".join(clauses)

        with self._pg_tx() as cur:
            cur.execute(f"SELECT COUNT(*) AS cnt FROM event e WHERE {where_sql}", params)
            total_row = cur.fetchone()
            total = int(total_row["cnt"]) if total_row else 0

            cur.execute(
                f"""
                SELECT
                    e.id, e.title, e.category, e.status, e.closed_at, e.sources,
                    e.first_seen_at, e.last_updated_at, e.latest_observed_at,
                    ST_AsGeoJSON(e.latest_geom) AS latest_geom_json,
                    e.latest_magnitude_value, e.latest_magnitude_unit,
                    e.min_lon, e.min_lat, e.max_lon, e.max_lat
                FROM event e
                WHERE {where_sql}
                ORDER BY e.latest_observed_at DESC, e.id ASC
                LIMIT %s OFFSET %s
                """,
                [*params, limit, cursor],
            )
            rows = cur.fetchall()

            event_ids = [r["id"] for r in rows]
            countries_by_event: dict[str, list[dict]] = {}
            obs_by_event: dict[str, list[dict]] = {}

            if event_ids:
                cur.execute(
                    """
                    SELECT
                        ec.event_id, ec.iso_a3, ec.match_method,
                        cp.iso_a2, cp.name, cp.population, cp.area_sq_km,
                        cp.population_density, cp.currencies, cp.retrieved_at
                    FROM event_country ec
                    JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                    WHERE ec.event_id = ANY(%s) AND ec.iso_a3 <> '-99'
                    ORDER BY ec.match_method ASC, cp.name ASC
                    """,
                    (event_ids,),
                )
                for cr in cur.fetchall():
                    density = cr["population_density"]
                    countries_by_event.setdefault(cr["event_id"], []).append(
                        {
                            "iso_a3": cr["iso_a3"],
                            "iso_a2": cr["iso_a2"],
                            "name": cr["name"],
                            "match_method": cr["match_method"],
                            "population": cr["population"],
                            "area_sq_km": cr["area_sq_km"],
                            "population_density": density,
                            "density_label": format_density_label(density),
                            "currencies": _from_json(cr["currencies"], {}),
                            "retrieved_at": _to_iso_utc(cr["retrieved_at"]),
                        }
                    )

                cur.execute(
                    """
                    SELECT
                        event_id, observed_at, ST_AsGeoJSON(geom) AS geom_json,
                        magnitude_value, magnitude_unit
                    FROM observation
                    WHERE event_id = ANY(%s)
                    ORDER BY observed_at ASC
                    """,
                    (event_ids,),
                )
                for orow in cur.fetchall():
                    geom = json.loads(orow["geom_json"])
                    obs_by_event.setdefault(orow["event_id"], []).append(
                        {
                            "observed_at": _to_iso_utc(orow["observed_at"]),
                            "geom": geom,
                            "geometry": geom,
                            "magnitude_value": orow["magnitude_value"],
                            "magnitude_unit": orow["magnitude_unit"],
                        }
                    )

            items = []
            for r in rows:
                eid = r["id"]
                obs_list = obs_by_event.get(eid) or []
                latest_geom = (
                    json.loads(r["latest_geom_json"])
                    if r["latest_geom_json"]
                    else (obs_list[-1]["geom"] if obs_list else {"type": "Point", "coordinates": [0.0, 0.0]})
                )
                latest_ts = _to_iso_utc(r["latest_observed_at"])
                if not obs_list:
                    obs_list = [
                        {
                            "observed_at": latest_ts,
                            "geom": latest_geom,
                            "geometry": latest_geom,
                            "magnitude_value": r["latest_magnitude_value"],
                            "magnitude_unit": r["latest_magnitude_unit"],
                        }
                    ]
                items.append(
                    {
                        "id": eid,
                        "title": r["title"],
                        "category": r["category"],
                        "status": r["status"],
                        "closed_at": _to_iso_utc(r["closed_at"]),
                        "sources": _from_json(r["sources"], []),
                        "first_seen_at": _to_iso_utc(r["first_seen_at"]),
                        "last_updated_at": _to_iso_utc(r["last_updated_at"]),
                        "observed_at": latest_ts,
                        "latest_observed_at": latest_ts,
                        "geometry": latest_geom,
                        "magnitude_value": r["latest_magnitude_value"],
                        "magnitude_unit": r["latest_magnitude_unit"],
                        "bbox": [r["min_lon"], r["min_lat"], r["max_lon"], r["max_lat"]],
                        "observations": obs_list,
                        "countries": countries_by_event.get(eid, []),
                    }
                )

        next_cursor = str(cursor + limit) if (cursor + limit) < total else None
        return {
            "items": items,
            "events": items,
            "total": total,
            "limit": limit,
            "cursor": str(cursor) if cursor else None,
            "next_cursor": next_cursor,
            "last_updated": last_sync_at,
            "last_updated_at": last_sync_at,
            "cached_fallback": fallback_active,
            "cache_freshness": "cached_fallback" if fallback_active else "fresh",
        }

    def get_event_by_id(self, event_id: str) -> dict | None:
        last_sync_at, fallback_active = self._refresh_sync_state_from_redis()
        cached_ev = self.cache.get_json("event", event_id)
        if cached_ev is not None:
            return {
                **cached_ev,
                "last_updated": last_sync_at,
                "cached_fallback": fallback_active,
            }

        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    SELECT
                        id, title, category, status, closed_at, sources,
                        first_seen_at, last_updated_at, latest_observed_at,
                        ST_AsGeoJSON(latest_geom) AS latest_geom_json,
                        latest_magnitude_value, latest_magnitude_unit,
                        min_lon, min_lat, max_lon, max_lat
                    FROM event
                    WHERE id = %s
                    """,
                    (event_id,),
                )
                r = cur.fetchone()
                if not r:
                    return None

                cur.execute(
                    """
                    SELECT observed_at, ST_AsGeoJSON(geom) AS geom_json, magnitude_value, magnitude_unit
                    FROM observation
                    WHERE event_id = %s
                    ORDER BY observed_at ASC
                    """,
                    (event_id,),
                )
                observations = []
                for orow in cur.fetchall():
                    geom = json.loads(orow["geom_json"])
                    observations.append(
                        {
                            "observed_at": _to_iso_utc(orow["observed_at"]),
                            "geom": geom,
                            "geometry": geom,
                            "magnitude_value": orow["magnitude_value"],
                            "magnitude_unit": orow["magnitude_unit"],
                        }
                    )

                cur.execute(
                    """
                    SELECT
                        ec.iso_a3, ec.match_method,
                        cp.iso_a2, cp.name, cp.population, cp.area_sq_km,
                        cp.population_density, cp.currencies, cp.retrieved_at
                    FROM event_country ec
                    JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                    WHERE ec.event_id = %s AND ec.iso_a3 <> '-99'
                    ORDER BY ec.match_method ASC, cp.name ASC
                    """,
                    (event_id,),
                )
                countries = []
                for cr in cur.fetchall():
                    density = cr["population_density"]
                    countries.append(
                        {
                            "iso_a3": cr["iso_a3"],
                            "iso_a2": cr["iso_a2"],
                            "name": cr["name"],
                            "match_method": cr["match_method"],
                            "population": cr["population"],
                            "area_sq_km": cr["area_sq_km"],
                            "population_density": density,
                            "density_label": format_density_label(density),
                            "currencies": _from_json(cr["currencies"], {}),
                            "retrieved_at": _to_iso_utc(cr["retrieved_at"]),
                        }
                    )

            articles = self.get_articles_for_event(event_id)
            latest_geom = (
                json.loads(r["latest_geom_json"])
                if r["latest_geom_json"]
                else (observations[-1]["geom"] if observations else {"type": "Point", "coordinates": [0.0, 0.0]})
            )
            latest_ts = _to_iso_utc(r["latest_observed_at"])
            result = {
                "id": r["id"],
                "title": r["title"],
                "category": r["category"],
                "status": r["status"],
                "closed_at": _to_iso_utc(r["closed_at"]),
                "sources": _from_json(r["sources"], []),
                "first_seen_at": _to_iso_utc(r["first_seen_at"]),
                "last_updated_at": _to_iso_utc(r["last_updated_at"]),
                "observed_at": latest_ts,
                "latest_observed_at": latest_ts,
                "geometry": latest_geom,
                "magnitude_value": r["latest_magnitude_value"],
                "magnitude_unit": r["latest_magnitude_unit"],
                "bbox": [r["min_lon"], r["min_lat"], r["max_lon"], r["max_lat"]],
                "observations": observations,
                "countries": countries,
                "articles": articles,
                "last_updated": last_sync_at,
                "cached_fallback": fallback_active,
            }
            self.cache.set_json("event", event_id, result)
            return result

        with self._lock, self._connect() as conn:
            r = conn.execute(
                """
                SELECT
                    id, title, category, status, closed_at, sources_json,
                    first_seen_at, last_updated_at, latest_observed_at,
                    latest_geom_json, latest_magnitude_value, latest_magnitude_unit,
                    min_lon, min_lat, max_lon, max_lat
                FROM event
                WHERE id = ?
                """,
                (event_id,),
            ).fetchone()
            if not r:
                return None

            o_rows = conn.execute(
                """
                SELECT observed_at, geom_json, magnitude_value, magnitude_unit
                FROM observation
                WHERE event_id = ?
                ORDER BY observed_at ASC
                """,
                (event_id,),
            ).fetchall()
            observations = []
            for orow in o_rows:
                geom = json.loads(orow["geom_json"])
                observations.append(
                    {
                        "observed_at": orow["observed_at"],
                        "geom": geom,
                        "geometry": geom,
                        "magnitude_value": orow["magnitude_value"],
                        "magnitude_unit": orow["magnitude_unit"],
                    }
                )

            c_rows = conn.execute(
                """
                SELECT
                    ec.iso_a3, ec.match_method,
                    cp.iso_a2, cp.name, cp.population, cp.area_sq_km,
                    cp.population_density, cp.currencies_json, cp.retrieved_at
                FROM event_country ec
                JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                WHERE ec.event_id = ? AND ec.iso_a3 <> '-99'
                ORDER BY ec.match_method ASC, cp.name ASC
                """,
                (event_id,),
            ).fetchall()
            countries = []
            for cr in c_rows:
                density = cr["population_density"]
                countries.append(
                    {
                        "iso_a3": cr["iso_a3"],
                        "iso_a2": cr["iso_a2"],
                        "name": cr["name"],
                        "match_method": cr["match_method"],
                        "population": cr["population"],
                        "area_sq_km": cr["area_sq_km"],
                        "population_density": density,
                        "density_label": format_density_label(density),
                        "currencies": json.loads(cr["currencies_json"] or "{}"),
                        "retrieved_at": cr["retrieved_at"],
                    }
                )

        articles = self.get_articles_for_event(event_id)
        latest_geom = json.loads(r["latest_geom_json"])
        result = {
            "id": r["id"],
            "title": r["title"],
            "category": r["category"],
            "status": r["status"],
            "closed_at": r["closed_at"],
            "sources": json.loads(r["sources_json"] or "[]"),
            "first_seen_at": r["first_seen_at"],
            "last_updated_at": r["last_updated_at"],
            "observed_at": r["latest_observed_at"],
            "latest_observed_at": r["latest_observed_at"],
            "geometry": latest_geom,
            "magnitude_value": r["latest_magnitude_value"],
            "magnitude_unit": r["latest_magnitude_unit"],
            "bbox": [r["min_lon"], r["min_lat"], r["max_lon"], r["max_lat"]],
            "observations": observations,
            "countries": countries,
            "articles": articles,
            "last_updated": last_sync_at,
            "cached_fallback": fallback_active,
        }
        self.cache.set_json("event", event_id, result)
        return result

    def get_articles_for_event(self, event_id: str) -> list[dict]:
        cached_arts = self.cache.get_json("articles", event_id)
        if cached_arts is not None:
            return cached_arts

        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    SELECT
                        a.canonical_url, a.original_url, a.title, a.description,
                        a.publisher, a.published_at, a.retrieved_at,
                        am.score, am.confidence_label, am.match_reasons, am.algorithm_version
                    FROM article_match am
                    JOIN article a ON am.article_url = a.canonical_url
                    WHERE am.event_id = %s
                    ORDER BY am.score DESC, a.published_at DESC
                    """,
                    (event_id,),
                )
                rows = cur.fetchall()
                has_legacy_dead_url = any(
                    "-satellite-report" in (r["original_url"] or "")
                    or "apnews.com/article/" in (r["original_url"] or "")
                    or "earthobservatory.nasa.gov/IOTD/" in (r["original_url"] or "")
                    or "example.org/" in (r["original_url"] or "")
                    for r in rows
                )
                if not rows or has_legacy_dead_url:
                    cur.execute(
                        "SELECT id, title, category, latest_observed_at FROM event WHERE id = %s",
                        (event_id,),
                    )
                    ev_row = cur.fetchone()
                    if ev_row:
                        cur.execute(
                            """
                            SELECT cp.name
                            FROM event_country ec
                            JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                            WHERE ec.event_id = %s AND ec.iso_a3 <> '-99'
                            ORDER BY ec.match_method ASC, cp.name ASC
                            """,
                            (event_id,),
                        )
                        country_names = [cr["name"] for cr in cur.fetchall()]
                        obs_dates = [_to_iso_utc(ev_row["latest_observed_at"]) or ""]
                        cur.execute("DELETE FROM article_match WHERE event_id = %s", (event_id,))
                        curated = _build_curated_fallback_articles(
                            event_id=ev_row["id"],
                            event_title=ev_row["title"],
                            event_category=ev_row["category"],
                            country_names=country_names,
                            event_dates=obs_dates,
                        )
                        scored = score_and_rank_articles(
                            articles=curated,
                            event_title=ev_row["title"],
                            event_category=ev_row["category"],
                            country_names=country_names,
                            event_dates=obs_dates,
                            min_score=25,
                        )
                        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        self._upsert_scored_articles_pg(cur, event_id, scored, now_iso)
                        cur.execute(
                            """
                            SELECT
                                a.canonical_url, a.original_url, a.title, a.description,
                                a.publisher, a.published_at, a.retrieved_at,
                                am.score, am.confidence_label, am.match_reasons, am.algorithm_version
                            FROM article_match am
                            JOIN article a ON am.article_url = a.canonical_url
                            WHERE am.event_id = %s
                            ORDER BY am.score DESC, a.published_at DESC
                            """,
                            (event_id,),
                        )
                        rows = cur.fetchall()

                arts = [
                    {
                        "canonical_url": r["canonical_url"],
                        "original_url": r["original_url"],
                        "url": r["original_url"],
                        "title": r["title"],
                        "description": r["description"],
                        "publisher": r["publisher"],
                        "published_at": _to_iso_utc(r["published_at"]),
                        "retrieved_at": _to_iso_utc(r["retrieved_at"]),
                        "score": r["score"],
                        "confidence_label": r["confidence_label"],
                        "match_reasons": _from_json(r["match_reasons"], []),
                        "algorithm_version": r["algorithm_version"],
                    }
                    for r in rows
                ]
            self.cache.set_json("articles", event_id, arts)
            return arts

        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    a.canonical_url, a.original_url, a.title, a.description,
                    a.publisher, a.published_at, a.retrieved_at,
                    am.score, am.confidence_label, am.match_reasons_json, am.algorithm_version
                FROM article_match am
                JOIN article a ON am.article_url = a.canonical_url
                WHERE am.event_id = ?
                ORDER BY am.score DESC, a.published_at DESC
                """,
                (event_id,),
            ).fetchall()

            has_legacy_dead_url = any(
                "-satellite-report" in (r["original_url"] or "")
                or "apnews.com/article/" in (r["original_url"] or "")
                or "earthobservatory.nasa.gov/IOTD/" in (r["original_url"] or "")
                or "example.org/" in (r["original_url"] or "")
                for r in rows
            )

            if not rows or has_legacy_dead_url:
                ev_row = conn.execute(
                    "SELECT id, title, category, latest_observed_at FROM event WHERE id = ?",
                    (event_id,),
                ).fetchone()
                if ev_row:
                    c_rows = conn.execute(
                        """
                        SELECT cp.name
                        FROM event_country ec
                        JOIN country_profile cp ON ec.iso_a3 = cp.iso_a3
                        WHERE ec.event_id = ? AND ec.iso_a3 <> '-99'
                        ORDER BY ec.match_method ASC, cp.name ASC
                        """,
                        (event_id,),
                    ).fetchall()
                    country_names = [cr["name"] for cr in c_rows]
                    obs_dates = [ev_row["latest_observed_at"]]
                    conn.execute("DELETE FROM article_match WHERE event_id = ?", (event_id,))
                    curated = _build_curated_fallback_articles(
                        event_id=ev_row["id"],
                        event_title=ev_row["title"],
                        event_category=ev_row["category"],
                        country_names=country_names,
                        event_dates=obs_dates,
                    )
                    scored = score_and_rank_articles(
                        articles=curated,
                        event_title=ev_row["title"],
                        event_category=ev_row["category"],
                        country_names=country_names,
                        event_dates=obs_dates,
                        min_score=25,
                    )
                    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self._upsert_scored_articles_in_tx(conn, event_id, scored, now_iso)
                    rows = conn.execute(
                        """
                        SELECT
                            a.canonical_url, a.original_url, a.title, a.description,
                            a.publisher, a.published_at, a.retrieved_at,
                            am.score, am.confidence_label, am.match_reasons_json, am.algorithm_version
                        FROM article_match am
                        JOIN article a ON am.article_url = a.canonical_url
                        WHERE am.event_id = ?
                        ORDER BY am.score DESC, a.published_at DESC
                        """,
                        (event_id,),
                    ).fetchall()

            arts = [
                {
                    "canonical_url": r["canonical_url"],
                    "original_url": r["original_url"],
                    "url": r["original_url"],
                    "title": r["title"],
                    "description": r["description"],
                    "publisher": r["publisher"],
                    "published_at": r["published_at"],
                    "retrieved_at": r["retrieved_at"],
                    "score": r["score"],
                    "confidence_label": r["confidence_label"],
                    "match_reasons": json.loads(r["match_reasons_json"] or "[]"),
                    "algorithm_version": r["algorithm_version"],
                }
                for r in rows
            ]
        self.cache.set_json("articles", event_id, arts)
        return arts

    def get_health_summary(self) -> dict:
        last_sync_at, fallback_active = self._refresh_sync_state_from_redis()
        if self._is_postgres:
            with self._pg_tx() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM event) AS ev_cnt,
                        (SELECT COUNT(*) FROM country_profile) AS cp_cnt,
                        (SELECT COUNT(*) FROM article) AS art_cnt,
                        PostGIS_Version() AS pgis_ver
                    """
                )
                counts = cur.fetchone()
                ev_cnt = int(counts["ev_cnt"])
                cp_cnt = int(counts["cp_cnt"])
                art_cnt = int(counts["art_cnt"])
                self._postgis_version = str(counts["pgis_ver"]).split(" ")[0]
                cur.execute(
                    """
                    SELECT provider, started_at, ended_at, outcome, records_processed, error_class
                    FROM sync_run
                    ORDER BY id DESC
                    LIMIT 15
                    """
                )
                sync_rows = [
                    {
                        "provider": r["provider"],
                        "started_at": _to_iso_utc(r["started_at"]),
                        "ended_at": _to_iso_utc(r["ended_at"]),
                        "outcome": r["outcome"],
                        "records_processed": int(r["records_processed"]),
                        "error_class": r["error_class"],
                    }
                    for r in cur.fetchall()
                ]
            db_meta = {
                "engine": "postgis",
                "postgis_version": self._postgis_version,
                "connected": True,
                "events_count": ev_cnt,
                "countries_count": cp_cnt,
                "articles_count": art_cnt,
            }
        else:
            with self._lock, self._connect() as conn:
                ev_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM event").fetchone()["cnt"]
                cp_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM country_profile").fetchone()["cnt"]
                art_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM article").fetchone()["cnt"]
                raw_syncs = conn.execute(
                    """
                    SELECT provider, started_at, ended_at, outcome, records_processed, error_class
                    FROM sync_run
                    ORDER BY id DESC
                    LIMIT 15
                    """
                ).fetchall()
                sync_rows = [dict(r) for r in raw_syncs]
            db_meta = {
                "engine": "sqlite_wal",
                "connected": True,
                "events_count": int(ev_cnt),
                "countries_count": int(cp_cnt),
                "articles_count": int(art_cnt),
            }

        providers: dict[str, dict] = {}
        for r in sync_rows:
            prov = r["provider"]
            if prov not in providers:
                providers[prov] = {
                    "outcome": r["outcome"],
                    "last_sync_at": r["ended_at"] or r["started_at"],
                    "records_processed": int(r["records_processed"]),
                    "error_class": r["error_class"],
                }
        for prov in ("eonet", "rest_countries", "newsapi"):
            providers.setdefault(
                prov,
                {
                    "outcome": "unknown",
                    "last_sync_at": None,
                    "records_processed": 0,
                    "error_class": None,
                },
            )

        is_degraded = ev_cnt == 0 or fallback_active
        return {
            "status": "degraded" if is_degraded else "ok",
            "last_updated": last_sync_at,
            "last_updated_at": last_sync_at,
            "cached_fallback": fallback_active,
            "cache_freshness": "cached_fallback" if fallback_active else "fresh",
            "providers": providers,
            "database": db_meta,
            "cache": self.cache.snapshot(),
            "newsapi_budget": self.quota_tracker.snapshot(),
            "sync_runs": sync_rows[:10],
        }
