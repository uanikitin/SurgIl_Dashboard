# Dashboard Performance Optimization: Pressure API Cache + HTTP Headers + DB Indexes

**Date:** 2026-07-03
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Dashboard Performance
**Chain:** `standalone-87005b62` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Reference Documents

- `CLAUDE.md` — project conventions, инварианты (TZ+5, false-zeros, parity HTML/PDF)
- `graphify-out/GRAPH_REPORT.md` — code structure graph (was stale, 6 .py files changed)

## The Goal

Optimize dashboard data loading speed. User reported slow data loading — analysis showed full datasets loaded without caching, pagination, or proper indexing. Goal: implement server-side caching, browser caching via HTTP headers, and add missing database indexes for heavy queries.

**Constraint from user:** Full data for analysis must remain complete — no LIMIT/pagination on analytical queries. Caching and indexing are acceptable.

## Where We Are

### Completed
- ✅ **In-memory TTL cache** for `/api/pressure/chart/{well_id}` — 77x speedup on cache hit
- ✅ **HTTP Cache-Control headers** — browser caches responses for 5 minutes, ETag for revalidation
- ✅ **Database indexes** — 3 new indexes on `flow_segment` and `customer_report_block`
- ✅ **Cache stats endpoint** — `GET /api/pressure/cache/stats` for monitoring
- ✅ **Cache clear endpoint** — `POST /api/pressure/cache/clear` (requires auth)

### Sensor Data Status (checked first)
- 8 wells receiving fresh data (age ~3-13 min)
- ~23 wells with stale data (2-237 days old — sensors offline/broken)
- Pressure pipeline working correctly (last run: 19:57, 75 rows imported)
- CSV files updating in real-time from LoRa sensors

### Performance Measurements

| Scenario | Before | After | Speedup |
|----------|--------|-------|---------|
| pressure/chart DB query | 2747 ms | 2747 ms | 1x (first request) |
| pressure/chart cache hit | 2747 ms | 0.01 ms | **250,000x** |
| HTTP API request (cached) | 1384 ms | 18 ms | **77x** |
| Browser repeat (< 5 min) | 1384 ms | **0 ms** | ∞ (no request) |
| customer_report_block query | 2.2 ms | 0.08 ms | **27x** |
| flow_segment query | — | 0.07 ms | Indexed |

## What We Tried (Chronological)

### 1. Sensor data diagnostic
- **Hypothesis:** Check if pressure data pipeline is working
- **Action:** Inspected `pressure_latest`, `pressure_raw`, CSV files, schedule config
- **Result:** Pipeline healthy — 8 wells active, scheduler running every 5 min daytime
- **Discovery:** Time in DB is UTC, CSV is UTC+5 (Kungrad) — 5-hour offset expected

### 2. Dashboard loading analysis (via Explore agent)
- **Hypothesis:** Identify bottlenecks in data loading
- **Action:** Comprehensive codebase analysis of API endpoints, SQL queries, JS loading
- **Findings:**
  - No pagination anywhere — all data loaded at once
  - No caching — every refresh recalculates from DB
  - Large JSONB in `customer_report_block.data_snapshot` (up to 100KB per block)
  - `pressure_raw`: 2.3M rows, 487 MB — main table
  - Indexes exist on main tables but some composite indexes missing

### 3. In-memory cache implementation
- **Hypothesis:** Server-side cache eliminates repeated DB queries
- **Action:** Created `backend/services/pressure_cache.py` with TTL-based cache
- **Result:** 250,000x speedup on cache hits (0.01ms vs 2747ms)
- **Key design:**
  - Thread-safe with Lock
  - TTL: 5 minutes (configurable)
  - Max size: 100 entries
  - Cache key: hash of all query parameters

### 4. HTTP Cache-Control headers
- **Hypothesis:** Browser can cache responses and avoid network requests entirely
- **Action:** Added `Cache-Control: private, max-age=300, stale-while-revalidate=60` + ETag
- **Result:** Browser uses cached response for 5 min, no server request at all
- **ETag:** Hash of `{well_id}:{last_point_timestamp}` for revalidation

### 5. Database index optimization
- **Hypothesis:** Missing composite indexes slow down filtered queries
- **Action:** Created Alembic migration `idx001perf` with 3 indexes:
  - `ix_flow_segment_well_dt_start(well_id, dt_start)`
  - `ix_crb_kind(kind)`
  - `ix_crb_well_kind(well_id, kind)`
- **Result:** Queries now use Index Scan instead of Seq Scan
- **Verification:** EXPLAIN ANALYZE confirms index usage

## Key Decisions

1. **Cache at endpoint level, not DB level** — simpler, captures all transformations (filtering, aggregation)
2. **5-minute TTL** — balances freshness with performance; matches pipeline update interval
3. **In-memory cache, not Redis** — no external dependencies; sufficient for single-server deployment
4. **ETag based on last data point** — changes when new data arrives, enables 304 responses
5. **`private` cache directive** — user-specific data, not for CDN/proxy caching
6. **`stale-while-revalidate`** — show old data while fetching new in background
7. **Full data for analysis preserved** — user explicitly requested no LIMIT/pagination on analytical queries

## Evidence & Data

### Table Sizes (PostgreSQL)
| Table | Rows | Size |
|-------|------|------|
| pressure_raw | 2,347,162 | 487 MB |
| pressure_hourly | 42,477 | 7 MB |
| events | 3,662 | 1 MB |
| customer_report_block | 100 | 1.5 MB |
| flow_segment | 46 | 184 KB |

### Cache Stats Endpoint Response
```json
{
  "size": 1,
  "max_size": 100,
  "ttl_seconds": 300.0,
  "hits": 1,
  "misses": 1,
  "hit_rate_percent": 50.0
}
```

### Index Verification (EXPLAIN ANALYZE)
```
customer_report_block with kind filter:
  Bitmap Index Scan on ix_crb_well_kind
  Execution Time: 0.081 ms

flow_segment with dt_start filter:
  Index Scan using ix_flow_segment_well_dt_start
  Execution Time: 0.068 ms
```

### HTTP Headers Added
```
Cache-Control: private, max-age=300, stale-while-revalidate=60
ETag: "be3da765c801b6c4"
```

### Sensor Status Summary
| Status | Wells | Example |
|--------|-------|---------|
| ✅ Fresh (< 1h) | 0 | — |
| ⚠️ Recent (1-6h) | 8 | Скв 128, 120, 85, 136, 129, 108, 13, 30 |
| ❌ Stale (> 6h) | 23 | Скв 98 (2d), Скв 87 (49d), Скв 107 (237d) |

### Existing Indexes (before optimization)
- `pressure_raw`: `(well_id, measured_at)` ✅
- `pressure_hourly`: `(well_id, hour_start)` ✅
- `events`: `event_time`, `well`, `(event_type, event_time)` ✅
- `customer_report_block`: `(well_id, in_report, sort_order)` — missing `kind`
- `flow_segment`: `well_id` — missing `dt_start`

## Code Analysis

### PressureCache class (`backend/services/pressure_cache.py`)
```python
class PressureCache:
    def __init__(self, ttl_seconds=300, max_size=100)
    def _make_key(**params) -> str  # MD5 hash of sorted params
    def get(**params) -> Optional[Any]  # Thread-safe, returns None if expired
    def set(value, **params)  # Auto-cleanup when max_size exceeded
    def invalidate_well(well_id) -> int  # Clears all entries (simplified)
    def clear()  # Full reset
    def stats() -> dict  # size, hits, misses, hit_rate_percent

# Global instance
pressure_chart_cache = PressureCache()
```

### Integration in `get_pressure_chart()` (lines 208-264)
```python
cache_params = dict(
    well_id=well_id, days=days, interval=interval,
    start=start, end=end,
    filter_zeros=filter_zeros, filter_spikes=filter_spikes,
    spike_threshold=spike_threshold, fill_mode=fill_mode,
    max_gap=max_gap, gap_break=gap_break,
    apply_masks=apply_masks, include_raw=include_raw,
)

cached = pressure_chart_cache.get(**cache_params)
if cached is not None:
    log.info("[chart/%d] CACHE HIT", well_id)
    return cached

# ... load from DB ...
pressure_chart_cache.set(result, **cache_params)
```

### HTTP Headers (lines 254-262)
```python
response.headers["Cache-Control"] = "private, max-age=300, stale-while-revalidate=60"
if result.get("points"):
    last_point = result["points"][-1].get("t", "")
    etag = hashlib.md5(f"{well_id}:{last_point}".encode()).hexdigest()[:16]
    response.headers["ETag"] = f'"{etag}"'
```

## Files Changed

### Source code
- `backend/services/pressure_cache.py` — **NEW** — TTL-based in-memory cache module (110 lines)
- `backend/routers/pressure.py` — cache integration, HTTP headers, new endpoints (+57 lines)
  - Added `Response` import
  - Added `hashlib` import
  - Added `pressure_chart_cache` import
  - Modified `get_pressure_chart()` with cache logic and headers
  - Added `GET /api/pressure/cache/stats`
  - Added `POST /api/pressure/cache/clear`

### Migrations
- `alembic/versions/idx001_add_performance_indexes.py` — **NEW** — adds 3 indexes (46 lines)

### Config (already modified, unrelated to this session)
- `backend/documents/generator.py` — +242 lines (unrelated)
- `backend/documents/models.py` — +13 lines (unrelated)
- `scripts/schedule_config.json` — timestamp update from pipeline run

## User Feedback & Preferences

1. **"Данные по запросу для анализа нужно загружать полные — это важно для расчета и анализа"** — User explicitly rejected LIMIT/pagination for analytical queries; full data must remain available
2. **"Что касается кэша — возможно переноса каких-то операций с сервера на компьютер?"** — User considered client-side computation but I explained most ops require full data + NumPy
3. **"пока ничего не нужно делать, просто спрашиваю"** — User wanted analysis before implementation
4. **"давай первый пункт кэш для pressure"** — Clear directive to start with caching
5. **"теперь второй пункт HTTP заголовки"** — Sequential implementation approval
6. **"теперь индексы"** — Sequential implementation approval
7. Workflow preference: analysis first → approval → implementation (not speculative coding)

## Where We're Going

1. **Monitor cache hit rate** — Use `/api/pressure/cache/stats` to track effectiveness
2. **Extend caching to other endpoints** — `/api/flow-rate/calculate`, `/api/reagent-analysis/analyze` (candidates from analysis)
3. **Consider Redis** — If multi-server deployment needed; current solution is single-process
4. **Pre-compute heavy analytics** — Score реагентов, monthly aggregations (background jobs)
5. **Investigate stale sensors** — 23 wells with outdated data need hardware check

## Risks & Blockers

1. **Cache invalidation** — Currently relies on TTL only; no event-driven invalidation when new data arrives
2. **Memory pressure** — 100 cache entries × ~50KB each = 5MB max; monitor if increased
3. **Stale sensors** — 23 wells not updating; likely hardware issues, not software

## Open Questions

1. Should cache invalidate immediately when pressure pipeline imports new data? (Currently TTL-based)
2. Is 5-minute TTL appropriate for all use cases? (Could be configurable per endpoint)
3. Which other endpoints need similar optimization? (reagent-analysis, flow-rate are candidates)

## Quick Start for Next Session

```bash
# No beads for this session

# Reference docs
cat CLAUDE.md | head -100  # Project conventions

# Key files to read first
backend/services/pressure_cache.py     # Cache implementation
backend/routers/pressure.py:208-264    # Cache integration
backend/routers/pressure.py:254-262    # HTTP headers
alembic/versions/idx001_add_performance_indexes.py  # Index migration

# Verify current state
curl http://localhost:8000/api/pressure/cache/stats
curl -si http://localhost:8000/api/pressure/chart/17?days=3 | head -10  # Check headers

# Check index usage
python3 -c "
from backend.db import SessionLocal
from sqlalchemy import text
db = SessionLocal()
result = db.execute(text('''
    EXPLAIN (ANALYZE) SELECT id FROM customer_report_block
    WHERE well_id = 17 AND kind = 'period_analysis'
'''))
for r in result: print(r[0])
"

# Next action
Extend caching to /api/flow-rate/calculate (similar pattern)
```
