import os
import time
import pytest
from fastapi.testclient import TestClient

from app.adapters.newsapi import NewsQuotaTracker
from app.cache import RedisCache, get_redis_client
from app.db import Database, _normalize_pg_dsn
from app.main import create_app


def _live_pg_and_redis_urls() -> tuple[str | None, str | None]:
    pg_candidates = [
        os.environ.get("TEST_POSTGRES_URL"),
        os.environ.get("DATABASE_URL") if os.path.exists("/.dockerenv") else None,
        "postgresql://earthemds:earthemds_local_dev_password@127.0.0.1:5432/earthemds",
    ]
    redis_candidates = [
        os.environ.get("TEST_REDIS_URL"),
        os.environ.get("REDIS_URL") if os.path.exists("/.dockerenv") else None,
        "redis://127.0.0.1:6379/1",
    ]

    live_pg: str | None = None
    try:
        import psycopg2

        for raw in pg_candidates:
            dsn = _normalize_pg_dsn(raw, connect_timeout=1)
            if not dsn:
                continue
            try:
                conn = psycopg2.connect(dsn)
                conn.close()
                live_pg = raw
                break
            except Exception:
                continue
    except ImportError:
        pass

    live_redis: str | None = None
    for r_url in redis_candidates:
        if r_url and get_redis_client(r_url) is not None:
            live_redis = r_url
            break

    return (live_pg, live_redis)


class TestDsnAndOfflineCacheGuards:
    def test_normalizes_sqlalchemy_and_heroku_postgres_schemes(self):
        dsn1 = _normalize_pg_dsn("postgresql+asyncpg://u:p@db:5432/emds")
        dsn2 = _normalize_pg_dsn("postgres://u:p@localhost:5432/emds")
        assert dsn1 is not None and dsn1.startswith("postgresql://u:p@db:5432/emds")
        assert "connect_timeout=" in dsn1
        assert dsn2 is not None and dsn2.startswith("postgresql://u:p@localhost:5432/emds")
        assert _normalize_pg_dsn("sqlite:///earth_emds.db") is None

    def test_disabled_redis_falls_back_cleanly(self):
        cache = RedisCache(redis_url="")
        assert cache.connected is False
        assert cache.get_json("events", "k1") is None
        cache.set_json("events", "k1", {"ok": True})
        cache.invalidate_all()
        snap = cache.snapshot()
        assert snap["redis_connected"] is False
        assert snap["backend"] == "in_memory_fallback"


class TestLivePostgisAndRedisIntegration:
    def test_live_postgis_spatial_queries_and_redis_persistence(self):
        pg_url, redis_url = _live_pg_and_redis_urls()
        if not pg_url or not redis_url:
            pytest.skip("Live PostGIS + Redis not reachable outside Docker network")

        r_client = get_redis_client(redis_url)
        assert r_client is not None
        test_quota_key = NewsQuotaTracker._today_key()
        prev_quota = r_client.get(test_quota_key)

        db = Database(database_url=pg_url, redis_url=redis_url)
        try:
            db.init_schema()
            db.seed_initial_data()

            # 1. Verify /api/v1/health reports active PostGIS + Redis engines
            app = create_app(db_instance=db, enable_background_worker=False)
            with TestClient(app) as client:
                health = client.get("/api/v1/health").json()
                assert health["database"]["engine"] == "postgis"
                assert health["database"]["connected"] is True
                assert health["database"].get("postgis_version")
                assert health["cache"]["backend"] == "redis"
                assert health["cache"]["redis_connected"] is True
                assert health["newsapi_budget"]["redis_connected"] is True

                # 2. Verify PostGIS ST_Intersects + ST_DWithin(geography, 100 km)
                mayon = db.resolve_countries_spatial(
                    [{"type": "Point", "coordinates": [123.685, 13.257]}]
                )
                assert any(m["iso_a3"] == "PHL" and m["match_method"] == "intersects" for m in mayon)

                iceland_coastal = db.resolve_countries_spatial(
                    [{"type": "Point", "coordinates": [-26.2, 65.5]}]
                )
                assert any(
                    m["iso_a3"] == "ISL" and m["match_method"] == "coastal_proximity"
                    for m in iceland_coastal
                )

                point_nemo = db.resolve_countries_spatial(
                    [{"type": "Point", "coordinates": [-123.39, -48.87]}]
                )
                assert point_nemo == []

                # 3. Verify Redis cache hit & generation invalidation on write
                gen_before = db.cache.snapshot()["generation"]
                r1 = client.get("/api/v1/events", params={"bbox": "116.0,4.5,127.5,21.5"})
                assert r1.status_code == 200
                assert any(
                    "PHL" in [c["iso_a3"] for c in ev.get("countries", [])]
                    for ev in r1.json()["items"]
                )

                db.upsert_event_with_observations(
                    {
                        "id": "EONET_PG_REDIS_VERIFY_01",
                        "title": "Kanlaon Volcanic Plume",
                        "category": "Volcanoes",
                        "status": "open",
                        "closed_at": None,
                        "sources": [{"id": "PHIVOLCS", "url": "https://www.phivolcs.dost.gov.ph"}],
                        "observations": [
                            {
                                "observed_at": "2026-10-10T06:00:00Z",
                                "geom": {"type": "Point", "coordinates": [123.132, 10.412]},
                                "magnitude_value": 2.0,
                                "magnitude_unit": "VEI",
                            }
                        ],
                    }
                )
                gen_after = db.cache.snapshot()["generation"]
                assert gen_after > gen_before

                ev_detail = client.get("/api/v1/events/EONET_PG_REDIS_VERIFY_01")
                assert ev_detail.status_code == 200
                assert ev_detail.json()["latest_observed_at"] == "2026-10-10T06:00:00Z"
                assert any(c["iso_a3"] == "PHL" for c in ev_detail.json()["countries"])

                # Wildcard escaping in Postgres ILIKE
                wild = client.get("/api/v1/events", params={"q": "%%%"})
                assert wild.status_code == 200
                assert wild.json()["total"] == 0

                # 4. Verify NewsAPI quota persists across new tracker instances via Redis
                r_client.delete(test_quota_key)
                t1 = NewsQuotaTracker(daily_budget=90, redis_url=redis_url)
                t1.consume(3)
                t2 = NewsQuotaTracker(daily_budget=90, redis_url=redis_url)
                assert t2.used_today() == 3
                assert t2.snapshot()["redis_connected"] is True

                # 5. Verify 2,000-event PostGIS ST_MakeEnvelope + category filter < 2.0s
                bulk_events = [
                    {
                        "id": f"EONET_PGBENCH_{i:04d}",
                        "title": f"PostGIS Benchmark Event #{i}",
                        "category": "Wildfires" if i % 2 == 0 else "Volcanoes",
                        "status": "open",
                        "closed_at": None,
                        "sources": [{"id": "NASA", "url": "https://eonet.gsfc.nasa.gov"}],
                        "observations": [
                            {
                                "observed_at": "2026-10-04T12:00:00Z",
                                "geom": {
                                    "type": "Point",
                                    "coordinates": [-170.0 + (i % 340), -70.0 + (i % 140)],
                                },
                                "magnitude_value": None,
                                "magnitude_unit": None,
                            }
                        ],
                    }
                    for i in range(2000)
                ]
                db.bulk_upsert_events_fast(bulk_events)
                t0 = time.perf_counter()
                bench_resp = client.get(
                    "/api/v1/events",
                    params={
                        "bbox": "-180,-90,180,90",
                        "category": "Wildfires",
                        "status": "open",
                        "limit": 500,
                    },
                )
                elapsed = time.perf_counter() - t0
                assert bench_resp.status_code == 200
                assert bench_resp.json()["total"] >= 1000
                assert elapsed < 2.0

                # Clean up benchmark & verification rows
                with db._pg_tx() as cur:
                    cur.execute(
                        "DELETE FROM event WHERE id LIKE 'EONET_PGBENCH_%' OR id = 'EONET_PG_REDIS_VERIFY_01'"
                    )
                db.cache.invalidate_all()
        finally:
            if prev_quota is None:
                r_client.delete(test_quota_key)
            else:
                r_client.set(test_quota_key, prev_quota)
            db.close()
