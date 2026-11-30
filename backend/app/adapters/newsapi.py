from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import re
from urllib.parse import quote_plus
import defusedxml.ElementTree as ET
import httpx

from app.cache import get_redis_client
from app.config import get_settings
from app.services.scorer import score_and_rank_articles


class NewsQuotaTracker:
    """Tracks daily NewsAPI v2 request budget (default 90/day) in Redis with in-memory fallback."""

    def __init__(self, daily_budget: int | None = None, redis_url: str | None = None) -> None:
        settings = get_settings()
        self.daily_budget = daily_budget if daily_budget is not None else settings.newsapi_daily_budget
        self._memory_counts: dict[str, int] = {}
        self._redis_url = redis_url
        self._redis = get_redis_client(redis_url)

    def _conn(self):
        if self._redis is None and self._redis_url != "":
            self._redis = get_redis_client(self._redis_url)
        return self._redis

    @staticmethod
    def _today_key() -> str:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"newsapi:quota:{day}"

    def used_today(self) -> int:
        key = self._today_key()
        conn = self._conn()
        if conn is not None:
            try:
                val = conn.get(key)
                return int(val) if val is not None else 0
            except Exception:
                self._redis = None
        return self._memory_counts.get(key, 0)

    def can_consume(self) -> bool:
        return self.used_today() < self.daily_budget

    def consume(self, count: int = 1) -> int:
        key = self._today_key()
        conn = self._conn()
        if conn is not None:
            try:
                new_val = int(conn.incrby(key, count))
                conn.expire(key, 90000)
                return new_val
            except Exception:
                self._redis = None
        current = self._memory_counts.get(key, 0) + count
        self._memory_counts[key] = current
        return current

    def remaining(self) -> int:
        return max(0, self.daily_budget - self.used_today())

    def snapshot(self) -> dict:
        conn = self._conn()
        redis_ok = False
        if conn is not None:
            try:
                conn.ping()
                redis_ok = True
            except Exception:
                self._redis = None
        used = self.used_today()
        return {
            "daily_budget": self.daily_budget,
            "used_today": used,
            "remaining_today": max(0, self.daily_budget - used),
            "redis_connected": redis_ok,
        }


def _parse_rss_pubdate(raw_pubdate: str | None) -> str | None:
    if not raw_pubdate or not raw_pubdate.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw_pubdate.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


async def _fetch_google_news_rss(query: str) -> list[dict]:
    """Free keyless Google News RSS fallback."""
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(3.5, connect=2.0),
        headers={"User-Agent": "earth-emds/1.0"},
        follow_redirects=True,
    ) as client:
        resp = await client.get(rss_url)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        items: list[dict] = []
        for item in root.findall("./channel/item")[:10]:
            title = html.unescape((item.findtext("title") or "").strip())
            link = (item.findtext("link") or "").strip()
            desc = html.unescape((item.findtext("description") or "").strip())
            pub_iso = _parse_rss_pubdate(item.findtext("pubDate"))
            source_el = item.find("source")
            publisher = (
                html.unescape(source_el.text.strip())
                if source_el is not None and source_el.text
                else "Google News"
            )
            if title and link:
                items.append(
                    {
                        "title": title,
                        "description": re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", desc))).strip(),
                        "url": link,
                        "publisher": publisher,
                        "published_at": pub_iso,
                    }
                )
        return items


async def fetch_event_news(
    event_title: str,
    event_category: str,
    country_names: list[str] | None = None,
    event_dates: list[str] | None = None,
    quota_tracker: NewsQuotaTracker | None = None,
    force_offline: bool = False,
) -> dict:
    """Query NewsAPI v2 within the daily budget, or Google News RSS when NewsAPI yields nothing."""
    settings = get_settings()
    tracker = quota_tracker or NewsQuotaTracker()
    candidates: list[dict] = []
    outcome = "partial"
    error_class: str | None = None

    primary_country = country_names[0] if country_names else ""
    # EONET numeric ids and "RX" burn codes never appear in headlines
    place = re.sub(r"\b(?:\d{3,}|rx)\b", "", event_title, flags=re.IGNORECASE)
    suffix = "" if primary_country.lower() in place.lower() else primary_country
    search_query = re.sub(r"\s+", " ", f"{place} {suffix}").strip()

    if not force_offline and settings.has_live_newsapi_key:
        if not tracker.can_consume():
            outcome = "rate_limited"
        else:
            tracker.consume(1)
            url = f"{settings.newsapi_base_url.rstrip('/')}/everything"
            params = {
                "q": search_query,
                "searchIn": "title,description",
                "language": "en",
                "sortBy": "relevancy",
                "pageSize": 15,
            }
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(5.0, connect=2.5),
                    headers={
                        "X-Api-Key": settings.newsapi_key.strip(),
                        "Accept": "application/json",
                        "User-Agent": "earth-emds/1.0",
                    },
                ) as client:
                    resp = await client.get(url, params=params)
                    if resp.status_code == 429:
                        outcome = "rate_limited"
                        error_class = "HTTP_429_RateLimited"
                    else:
                        resp.raise_for_status()
                        payload = resp.json()
                        for raw_art in payload.get("articles") or []:
                            if not isinstance(raw_art, dict) or not raw_art.get("url"):
                                continue
                            src = raw_art.get("source")
                            pub_name = src.get("name") if isinstance(src, dict) else "NewsAPI"
                            candidates.append(
                                {
                                    "title": raw_art.get("title") or "",
                                    "description": raw_art.get("description") or "",
                                    "url": raw_art.get("url") or "",
                                    "publisher": pub_name or "NewsAPI",
                                    "published_at": raw_art.get("publishedAt"),
                                }
                            )
                        outcome = "success"
            except Exception as exc:
                error_class = type(exc).__name__

    if not force_offline and not candidates:
        try:
            candidates = await _fetch_google_news_rss(search_query)
            if outcome == "partial":
                outcome, error_class = "success", None
        except Exception as exc:
            error_class = error_class or type(exc).__name__

    scored = score_and_rank_articles(
        articles=candidates,
        event_title=event_title,
        event_category=event_category,
        country_names=country_names,
        event_dates=event_dates,
        min_score=25,
    )

    return {
        "outcome": outcome,
        "articles": scored,
        "error_class": error_class,
        "quota": tracker.snapshot(),
    }
