import { HazardEvent, HealthStatus } from '../types/domain';
import snapshot from './fallbackEvents.json';

// Real NASA EONET v3 events captured on this date; same set as backend/app/data/eonet_snapshot.json
const CAPTURED_AT = '2026-11-30T00:16:10Z';

export const FALLBACK_EVENTS = snapshot as unknown as HazardEvent[];

const UNREACHED = { outcome: 'unknown', last_sync_at: null, records_processed: 0, error_class: null };

export const FALLBACK_HEALTH: HealthStatus = {
  status: 'degraded',
  cache_freshness: 'cached_fallback',
  last_updated_at: CAPTURED_AT,
  providers: { eonet: UNREACHED, rest_countries: UNREACHED, newsapi: UNREACHED },
  is_demo_fallback: true,
};
