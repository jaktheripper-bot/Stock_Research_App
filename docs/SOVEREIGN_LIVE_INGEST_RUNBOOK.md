# Sovereign live ingestion: first-run checklist

Applies to the RBI auction ingester (`core/ingestion/rbi_auctions.py`, schema v055). Ingestion is off until
`SOVEREIGN_LIVE_INGEST=1` is set on the Render cron jobs that run `refresh_daily_sovereign_benchmarks`
(close-run, close-run-backup). Set it on one job first.

## Before enabling
1. Confirm `dev` is merged to `main` and the deploy finished (v055 applies on first boot).
2. Check the migration landed:
   `SELECT version FROM schema_migrations WHERE version = 'v055_sovereign_provenance';` returns one row.
3. Check the new columns exist: `sovereign_benchmarks.source_ref`, `sovereign_sdl_spreads.source`,
   `sovereign_curve_history.source`, and the table `sovereign_ingest_log`.

## First run (watch the job logs)
- Expect `Ingesting RBI auction results` then `RBI auction ingestion: {...}` with `rss_ok: True`.
- The first run scans about 60 recent release pages (one second apart), so allow a minute or two.
- `withheld > 0` means a release failed a structural check and will be retried next run; read the warning above it.
- `SOVEREIGN_STALE` at ERROR level means no verified observation in 10 days.
- `RBI press-release feed unavailable` means nothing was written; the next run retries.

## Verify the data
```sql
SELECT tenor_label, cut_off_yield, auction_date, source, source_ref FROM sovereign_benchmarks ORDER BY maturity_years;
SELECT state_name, tenor_years, cut_off_yield, spread_over_gsec_bps, observed_date FROM sovereign_sdl_spreads WHERE source = 'RBI_AUCTION_CUTOFF';
SELECT status, count(*) FROM sovereign_ingest_log GROUP BY status;
SELECT snapshot_key, count(*) FROM sovereign_curve_history GROUP BY snapshot_key ORDER BY snapshot_key DESC LIMIT 10;
```
Spot-check three rows against the RBI press release named in `source_ref`.

## Expected behaviour
- Rows still labelled `STATIC_BASELINE_REFERENCE (Unverified Offline Seed)` are hidden or flagged until replaced.
- `10Y_GSEC` stays a fallback until RBI auctions a bond whose residual tenor is exactly 10 years.
- SDL states without a bracketing G-Sec point within 14 days are skipped, not defaulted.
- A verified curve point older than 45 days stops being used as an anchor.

## Roll back
Unset `SOVEREIGN_LIVE_INGEST`. Verified rows stay; nothing else changes.
