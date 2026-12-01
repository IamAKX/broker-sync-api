# Database Schema

PostgreSQL (prod: PG16 on RDS). Source of truth: `app/models/central.py` and `app/models/tenant.py`.

The database is split into two kinds of schema:

| Kind | Base class | Where | Contents | How it changes |
|---|---|---|---|---|
| **Central** | `CentralBase` | `public` (shared) | Tenants, users, auth tokens, shared market data (Inception) | Alembic: `migrations/central/versions/` (`alembic_central.ini`) |
| **Tenant** | `TenantBase` | one schema per tenant, named `<slug><suffix>_dss` (e.g. `hari_dss`) | LMV data, strategies, variables, settings, signals | `create_all()` at signup / first request (`app/services/provisioning_service.py`). **No per-tenant migrations** — adding a column to an existing tenant table needs a one-off script in `scripts/` run against every tenant schema before deploy |

Tenant scoping: the schema comes only from the verified JWT (`current_user.schema_name`) and is applied with `schema_translate_map={None: schema_name}` (`app/db/tenant_session.py`, `app/db/deps.py`).

---

## Entity relationships

```mermaid
erDiagram
    Tenant ||--o{ User : has
    User ||--o{ RefreshToken : has
    Instrument ||--o{ EodBar : "daily bars"

    Stock ||--o{ HistoricalStockValue : ""
    Metric ||--o{ HistoricalStockValue : ""
    Stock ||--o{ LmvDailySnapshot : ""
    Metric ||--o{ LmvDailySnapshot : ""
    Stock ||--o{ LmvDailySnapshotWide : ""
    Stock ||--o{ OpeningRangeCapture : ""
```

`user_id` columns in tenant tables reference `public."User".id` logically but have **no FK** (different schema). Every per-user query must filter by `user_id`.

---

## Central schema (`public`)

### Tenant
| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | |
| name | varchar(200) | no | |
| schema_name | varchar(128) | no | unique; the tenant's Postgres schema |
| created_at | timestamp | no | default now() |

### User
| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | |
| tenant_id | UUID | no | FK → Tenant.id |
| name | varchar(200) | no | |
| email | varchar(320) | no | unique |
| phone_number | varchar(20) | no | |
| password_hash | varchar(255) | no | |
| role | varchar(20) | no | `owner` \| `member` |
| created_at | timestamp | no | default now() |
| current_login_at | timestamp | yes | active session's login time |
| last_login_at | timestamp | yes | previous session's login time |
| theme | varchar(10) | no | default `light`; identity-level preference |

### RefreshToken
| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | |
| user_id | UUID | no | FK → User.id |
| token_hash | varchar(255) | no | |
| expires_at | timestamp | no | |
| revoked_at | timestamp | yes | |

### Instrument
Shared market data (Inception). One row per tradable symbol, not duplicated per tenant.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | bigint | PK | autoincrement |
| symbol | varchar(50) | no | unique (e.g. `ADANIENT_I`) |
| underlying_symbol | varchar(50) | yes | `_I`/`_II` suffix stripped; joins to tenant `Stock.symbol` |
| instrument_type | varchar(20) | no | `EQ` \| `FUT_CONTINUOUS` \| … |
| display_name | varchar(200) | yes | |
| first_traded_date | date | yes | |
| last_traded_date | date | yes | |
| is_active | boolean | no | default true |

Indexes: `ix_instrument_underlying (underlying_symbol)`

### TradingCalendar
| Column | Type | Null | Notes |
|---|---|---|---|
| calendar_date | date | PK | |
| is_trading_day | boolean | no | populated from observed EodBar dates |

### EodBar
Canonical raw daily bar — upserted as the vendor sends it, never recalculated. PK makes re-uploads overwrite in place.

| Column | Type | Null | Notes |
|---|---|---|---|
| instrument_id | bigint | PK | FK → Instrument.id |
| trade_date | date | PK | |
| open, high, low, close | decimal(14,4) | no | |
| volume | bigint | no | |
| open_interest | bigint | yes | null for cash equities |
| source | varchar(30) | no | default `eqldata` |
| ingested_at | timestamp | no | default now() |
| avg_rate, patp, pwatp, pmatp, cwatp, cmatp | decimal(14,4) | yes | ATP figures, synced from admin tenant's LmvDailySnapshot |
| day_to, pdto, cwto, pwto | decimal(14,4) | yes | turnover figures, same sync |
| call_strike_highest_oi, call_strike_with_second_highest_oi, put_strike_with_second_highest_oi, today_put_highest_strike, max_pain | decimal(14,4) | yes | options OI / max pain, same sync |
| vah, poc, val | decimal(14,4) | yes | Market Profile, same sync |
| or_high, or_low | decimal(14,4) | yes | Opening Range, synced from tenant OpeningRangeCapture |

Indexes: `ix_eod_bar_date (trade_date)`. Sync logic: `app/services/inception_admin_sync_service.py`.

---

## Tenant schema (`<tenant>_dss`)

### Stock
| Column | Type | Null | Notes |
|---|---|---|---|
| id | int | PK | autoincrement |
| symbol | varchar(50) | no | unique (plain underlying, e.g. `ADANIENT`) |
| display_name | varchar(200) | yes | |
| is_active | boolean | no | default true |

### Metric
Registry of LMV column names, shared by HistoricalStockValue and LmvDailySnapshot.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | int | PK | autoincrement |
| name | varchar(100) | no | unique (e.g. `AvgRate`) |
| data_type | varchar(10) | no | `number` \| `text` |
| is_active | boolean | no | default true |
| created_at | timestamp | no | default now() |

### Holiday
| Column | Type | Null | Notes |
|---|---|---|---|
| id | int | PK | autoincrement |
| holiday_date | date | no | unique |
| name | varchar(200) | no | |

### HistoricalStockValue (EAV)
Canonical raw inputs (Open/High/Low/Close/AvgRate/Quantity/DiffPcnt) that the client's formula engine recomputes from.

| Column | Type | Null | Notes |
|---|---|---|---|
| trade_date | date | PK | |
| stock_id | int | PK | FK → Stock.id |
| metric_id | int | PK | FK → Metric.id |
| value_number | decimal(18,4) | yes | |
| value_text | varchar(200) | yes | |
| updated_at | timestamp | no | default now() |

Indexes: `ix_hsv_stock_metric_date (stock_id, metric_id, trade_date)`, `ix_hsv_date (trade_date)`

### LmvDailySnapshot (EAV)
Full daily archive of the LMV grid (imported + formula columns, excluding strategy columns). Audit only — never read back for recomputation.

Same columns as HistoricalStockValue. Indexes: `ix_lds_stock_metric_date (stock_id, metric_id, trade_date)`, `ix_lds_date (trade_date)`

### LmvDailySnapshotWide
Pre-pivoted read model of LmvDailySnapshot, written alongside it on every daily upload; serves `/lmv-snapshot/range`. Rebuild: `scripts/backfill_lmv_wide.py`.

| Column | Type | Null | Notes |
|---|---|---|---|
| trade_date | date | PK | |
| stock_id | int | PK | FK → Stock.id |
| symbol | varchar(50) | no | denormalized |
| display_name | varchar(200) | yes | denormalized |
| metrics | JSONB | no | `{metric_name: value}` |
| updated_at | timestamp | no | default now() |

Indexes: `ix_ldsw_date (trade_date)`

### OpeningRangeCapture
Highest High / lowest Low shown in LMV during the opening window of each trading day.

| Column | Type | Null | Notes |
|---|---|---|---|
| trade_date | date | PK | |
| stock_id | int | PK | FK → Stock.id |
| high | decimal(18,4) | no | |
| low | decimal(18,4) | no | |
| window_minutes | int | no | client-configured window length at capture time |
| updated_at | timestamp | no | default now() |

Indexes: `ix_orc_date (trade_date)`

### SavedStrategy
LMV Strategy Builder strategy, private per user.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | client-owned id |
| user_id | UUID | no | |
| name | varchar(200) | no | |
| active | boolean | no | default true |
| category | varchar(100) | no | default `Daily` |
| columns | JSONB | no | formula token trees |
| row_filter | JSONB | no | formula token tree |
| created_at / updated_at | timestamp | no | |

Indexes: `ix_saved_strategy_user (user_id)`

### InceptionStrategy
Inception Strategy Builder strategy — same shape as SavedStrategy, deliberately a separate table. Indexes: `ix_inception_strategy_user (user_id)`

### FormulaVariable
Reusable named `{Variable}` formula, private per user.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | |
| user_id | UUID | no | |
| name | varchar(200) | no | |
| formula | JSONB | no | token tree |
| created_at / updated_at | timestamp | no | |

Indexes: `ix_formula_variable_user (user_id)`

### InceptionFormulaVariable
Same shape as FormulaVariable, for Inception. Indexes: `ix_inception_formula_variable_user (user_id)`

### UserSetting
Generic per-user key → JSON store mirroring the client's `config_store` (everything except theme).

| Column | Type | Null | Notes |
|---|---|---|---|
| user_id | UUID | PK | |
| key | varchar(100) | PK | |
| value | JSONB | no | |
| updated_at | timestamp | no | |

### StrategySignal
Durable record of notification-worthy strategy events (entry, target hit, stop-out, intraday close). Pending signals are never stored. Strategy name/direction/sector are denormalized at write time.

| Column | Type | Null | Notes |
|---|---|---|---|
| id | UUID | PK | client-generated at entry; later updates upsert the same row |
| user_id | UUID | no | |
| strategy_id | UUID | no | |
| strategy_name | varchar(200) | no | snapshot at write time |
| symbol | varchar(50) | no | |
| sector | varchar(100) | yes | |
| direction | varchar(10) | no | `BUY` \| `SELL` |
| status | varchar(30) | no | `open` \| `stopped_out` \| `all_targets_achieved` \| `trade_cancelled` \| `intraday_closed` |
| entry_time | timestamp | yes | |
| entry_price | decimal(18,4) | yes | |
| resolved_at | timestamp | yes | |
| exit_price | decimal(18,4) | yes | tick price at resolution |
| running_high / running_low | decimal(18,4) | yes | day high/low, includes pre-signal prices |
| high_after_signal / low_after_signal | decimal(18,4) | yes | extremes after the signal (#127) |
| active_since | timestamp | yes | when the trigger first turned true (#127) |
| score | decimal(18,4) | yes | |
| risk_reward | JSONB | yes | |
| metrics | JSONB | no | SL/target metrics etc. |
| event_time | timestamp | no | resolved_at if resolved else entry_time; sort/filter key |
| created_at / updated_at | timestamp | no | |

Indexes: `ix_strategy_signal_user_event (user_id, event_time)`, plus single-column indexes on `strategy_id`, `symbol`, `sector`, `status`, `direction`.

---

## Ask Fuku (chat) temporary objects

Created per request inside the chat SQL transaction (`app/services/chat/sql_runner.py`) — not persisted. The model only sees these names, never real tables:

| Object | Kind | Source |
|---|---|---|
| `stocks`, `stock_sectors` | TEMP VIEW | tenant Stock + sector mapping |
| `eod_daily`, `eod_futures_bars` | TEMP VIEW | EodBar / Instrument |
| `lmv_daily` | TEMP VIEW | LmvDailySnapshotWide |
| `strategy_signals`, `my_strategies` | TEMP VIEW | StrategySignal / SavedStrategy (current user) |
| `market_holidays` | TEMP VIEW | Holiday |
| `inception_levels` | TEMP VIEW | every Inception Group A code computed in SQL (`app/services/chat/inception_levels.py`) |
| `lmv_live` | TEMP TABLE (`ON COMMIT DROP`) | live LMV rows sent by the client with the request |

---

## Changing the schema

- **Central table:** add an Alembic revision under `migrations/central/versions/`.
- **New tenant table:** add the model to `app/models/tenant.py`; `create_all()` creates it on each tenant's next request.
- **New column on an existing tenant table:** `create_all()` will NOT alter it. Write a script in `scripts/` (see `scripts/add_strategy_signal_after_signal_columns.py`) that loops all tenant schemas with a short `lock_timeout`, run it before deploying the code, and keep the column nullable.
