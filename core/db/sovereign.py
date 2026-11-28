"""Database repository and data access layer for Sovereign Risk-Free Benchmarks,
RBI Yield Curves (T-Bills, G-Sec, SDL), and the National ETF Performance & Liquidity Matrix.

Complies with SEBI Source-Grounded and dual-binding rules (PostgreSQL / SQLite).
"""

import json
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime
from core.db.connection import get_db_connection, get_supabase_url, get_placeholder, IST, is_postgres_connection

logger = logging.getLogger("equity_research.core.db.sovereign")

# Curated, authoritative baseline sovereign yield curve based on latest RBI auction cut-offs
ANCHOR_MAX_AGE_DAYS = 45  # a verified curve observation older than this stops being an anchor

UNVERIFIED_SEED_SOURCE = "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"

DEFAULT_SOVEREIGN_BENCHMARKS = [
    {
        "tenor_label": "91D_TBILL",
        "instrument_type": "TBILL",
        "maturity_years": 0.25,
        "cut_off_yield": 6.84,
        "auction_date": "2026-10-01",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "182D_TBILL",
        "instrument_type": "TBILL",
        "maturity_years": 0.50,
        "cut_off_yield": 6.92,
        "auction_date": "2026-10-01",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "364D_TBILL",
        "instrument_type": "TBILL",
        "maturity_years": 1.00,
        "cut_off_yield": 6.96,
        "auction_date": "2026-10-01",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "2Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 2.00,
        "cut_off_yield": 7.02,
        "auction_date": "2026-09-26",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "3Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 3.00,
        "cut_off_yield": 7.05,
        "auction_date": "2026-09-26",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "5Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 5.00,
        "cut_off_yield": 7.08,
        "auction_date": "2026-09-26",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "5Y_SGRB",
        "instrument_type": "SGRB",
        "maturity_years": 5.00,
        "cut_off_yield": 7.05,
        "auction_date": "2026-09-26",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "7Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 7.00,
        "cut_off_yield": 7.10,
        "auction_date": "2026-09-26",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "10Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 10.00,
        "cut_off_yield": 7.12,
        "auction_date": "2026-10-03",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "10Y_SGRB",
        "instrument_type": "SGRB",
        "maturity_years": 10.00,
        "cut_off_yield": 7.08,
        "auction_date": "2026-10-03",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "10Y_SDL",
        "instrument_type": "SDL",
        "maturity_years": 10.00,
        "cut_off_yield": 7.45,
        "auction_date": "2026-09-30",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "14Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 14.00,
        "cut_off_yield": 7.18,
        "auction_date": "2026-09-19",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "20Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 20.00,
        "cut_off_yield": 7.21,
        "auction_date": "2026-09-19",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "30Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 30.00,
        "cut_off_yield": 7.24,
        "auction_date": "2026-09-19",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "40Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 40.00,
        "cut_off_yield": 7.32,
        "auction_date": "2026-09-19",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "tenor_label": "50Y_GSEC",
        "instrument_type": "GSEC",
        "maturity_years": 50.00,
        "cut_off_yield": 7.46,
        "auction_date": "2026-09-12",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    }
]

# State Development Loans (SDL) Fiscal Disparity Matrix
DEFAULT_SDL_MATRIX = [
    {
        "state_name": "Maharashtra",
        "state_code": "MH",
        "tenor_years": 10.0,
        "cut_off_yield": 7.40,
        "spread_over_gsec_bps": 28.0,
        "fiscal_tier": "TIER_1_PRUDENT",
        "debt_to_gsdp_pct": 18.2,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Gujarat",
        "state_code": "GJ",
        "tenor_years": 10.0,
        "cut_off_yield": 7.41,
        "spread_over_gsec_bps": 29.0,
        "fiscal_tier": "TIER_1_PRUDENT",
        "debt_to_gsdp_pct": 16.5,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Karnataka",
        "state_code": "KA",
        "tenor_years": 10.0,
        "cut_off_yield": 7.42,
        "spread_over_gsec_bps": 30.0,
        "fiscal_tier": "TIER_1_PRUDENT",
        "debt_to_gsdp_pct": 22.8,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Tamil Nadu",
        "state_code": "TN",
        "tenor_years": 10.0,
        "cut_off_yield": 7.44,
        "spread_over_gsec_bps": 32.0,
        "fiscal_tier": "TIER_1_PRUDENT",
        "debt_to_gsdp_pct": 26.4,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Uttar Pradesh",
        "state_code": "UP",
        "tenor_years": 10.0,
        "cut_off_yield": 7.48,
        "spread_over_gsec_bps": 36.0,
        "fiscal_tier": "TIER_2_MODERATE",
        "debt_to_gsdp_pct": 31.0,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Andhra Pradesh",
        "state_code": "AP",
        "tenor_years": 10.0,
        "cut_off_yield": 7.51,
        "spread_over_gsec_bps": 39.0,
        "fiscal_tier": "TIER_2_MODERATE",
        "debt_to_gsdp_pct": 33.5,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Rajasthan",
        "state_code": "RJ",
        "tenor_years": 10.0,
        "cut_off_yield": 7.53,
        "spread_over_gsec_bps": 41.0,
        "fiscal_tier": "TIER_2_MODERATE",
        "debt_to_gsdp_pct": 37.2,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "West Bengal",
        "state_code": "WB",
        "tenor_years": 10.0,
        "cut_off_yield": 7.62,
        "spread_over_gsec_bps": 50.0,
        "fiscal_tier": "TIER_3_STRESSED",
        "debt_to_gsdp_pct": 38.6,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Punjab",
        "state_code": "PB",
        "tenor_years": 10.0,
        "cut_off_yield": 7.68,
        "spread_over_gsec_bps": 56.0,
        "fiscal_tier": "TIER_3_STRESSED",
        "debt_to_gsdp_pct": 47.6,
        "auction_date": "2026-09-30"
    },
    {
        "state_name": "Kerala",
        "state_code": "KL",
        "tenor_years": 10.0,
        "cut_off_yield": 7.72,
        "spread_over_gsec_bps": 60.0,
        "fiscal_tier": "TIER_3_STRESSED",
        "debt_to_gsdp_pct": 39.1,
        "auction_date": "2026-09-30"
    }
]

# Policy Corridor and Macro Rates (offline baseline reference; live observations override `source` upon verification)
DEFAULT_MACRO_RATES = [
    {
        "metric_key": "repo_rate",
        "metric_name": "Policy Repo Rate",
        "indicator_name": "Policy Repo Rate",
        "metric_value": 6.50,
        "unit": "%",
        "period_label": "Current Stance (Neutral / Withdrawal of Accommodation)",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "metric_key": "sdf_rate",
        "metric_name": "Standing Deposit Facility (SDF)",
        "indicator_name": "Standing Deposit Facility (SDF)",
        "metric_value": 6.25,
        "unit": "%",
        "period_label": "Corridor Floor (Uncollateralized Absorption)",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "metric_key": "msf_rate",
        "metric_name": "Marginal Standing Facility (MSF)",
        "indicator_name": "Marginal Standing Facility (MSF)",
        "metric_value": 6.75,
        "unit": "%",
        "period_label": "Corridor Ceiling (Emergency Liquidity Window)",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "metric_key": "cpi_inflation",
        "metric_name": "Headline CPI Retail Inflation",
        "indicator_name": "Headline CPI Retail Inflation",
        "metric_value": 3.65,
        "unit": "%",
        "period_label": "Baseline Reference Deflator (Target: 4.0% +/- 2%)",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "metric_key": "net_laf_liquidity_cr",
        "metric_name": "Net LAF Banking System Liquidity",
        "indicator_name": "Net LAF Banking System Liquidity",
        "metric_value": 125400.0,
        "unit": "₹ Cr",
        "period_label": "Daily System Liquidity Surplus",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    },
    {
        "metric_key": "real_10y_yield",
        "metric_name": "10-Year Real Risk-Free Yield",
        "indicator_name": "10-Year Real Risk-Free Yield",
        "metric_value": 3.47,
        "unit": "%",
        "period_label": "Nominal 10Y (7.12%) minus Headline CPI (3.65%)",
        "source": "STATIC_BASELINE_REFERENCE (Unverified Offline Seed)"
    }
]

# Historical Curve Snapshots for Multi-Curve Overlays
DEFAULT_HISTORICAL_CURVES = {
    "current": [
        {"maturity_years": 0.25, "yield_pct": 6.84, "tenor_label": "91D"},
        {"maturity_years": 0.50, "yield_pct": 6.92, "tenor_label": "182D"},
        {"maturity_years": 1.00, "yield_pct": 6.96, "tenor_label": "364D"},
        {"maturity_years": 2.00, "yield_pct": 7.02, "tenor_label": "2Y"},
        {"maturity_years": 3.00, "yield_pct": 7.05, "tenor_label": "3Y"},
        {"maturity_years": 5.00, "yield_pct": 7.08, "tenor_label": "5Y"},
        {"maturity_years": 7.00, "yield_pct": 7.10, "tenor_label": "7Y"},
        {"maturity_years": 10.00, "yield_pct": 7.12, "tenor_label": "10Y"},
        {"maturity_years": 14.00, "yield_pct": 7.18, "tenor_label": "14Y"},
        {"maturity_years": 20.00, "yield_pct": 7.21, "tenor_label": "20Y"},
        {"maturity_years": 30.00, "yield_pct": 7.24, "tenor_label": "30Y"},
        {"maturity_years": 40.00, "yield_pct": 7.32, "tenor_label": "40Y"},
        {"maturity_years": 50.00, "yield_pct": 7.46, "tenor_label": "50Y"}
    ],
    "one_month_ago": [
        {"maturity_years": 0.25, "yield_pct": 6.88, "tenor_label": "91D"},
        {"maturity_years": 0.50, "yield_pct": 6.95, "tenor_label": "182D"},
        {"maturity_years": 1.00, "yield_pct": 7.01, "tenor_label": "364D"},
        {"maturity_years": 2.00, "yield_pct": 7.08, "tenor_label": "2Y"},
        {"maturity_years": 3.00, "yield_pct": 7.10, "tenor_label": "3Y"},
        {"maturity_years": 5.00, "yield_pct": 7.14, "tenor_label": "5Y"},
        {"maturity_years": 7.00, "yield_pct": 7.16, "tenor_label": "7Y"},
        {"maturity_years": 10.00, "yield_pct": 7.18, "tenor_label": "10Y"},
        {"maturity_years": 14.00, "yield_pct": 7.22, "tenor_label": "14Y"},
        {"maturity_years": 20.00, "yield_pct": 7.26, "tenor_label": "20Y"},
        {"maturity_years": 30.00, "yield_pct": 7.29, "tenor_label": "30Y"},
        {"maturity_years": 40.00, "yield_pct": 7.36, "tenor_label": "40Y"},
        {"maturity_years": 50.00, "yield_pct": 7.50, "tenor_label": "50Y"}
    ],
    "one_year_ago": [
        {"maturity_years": 0.25, "yield_pct": 6.95, "tenor_label": "91D"},
        {"maturity_years": 0.50, "yield_pct": 7.10, "tenor_label": "182D"},
        {"maturity_years": 1.00, "yield_pct": 7.15, "tenor_label": "364D"},
        {"maturity_years": 2.00, "yield_pct": 7.22, "tenor_label": "2Y"},
        {"maturity_years": 3.00, "yield_pct": 7.24, "tenor_label": "3Y"},
        {"maturity_years": 5.00, "yield_pct": 7.28, "tenor_label": "5Y"},
        {"maturity_years": 7.00, "yield_pct": 7.32, "tenor_label": "7Y"},
        {"maturity_years": 10.00, "yield_pct": 7.36, "tenor_label": "10Y"},
        {"maturity_years": 14.00, "yield_pct": 7.42, "tenor_label": "14Y"},
        {"maturity_years": 20.00, "yield_pct": 7.48, "tenor_label": "20Y"},
        {"maturity_years": 30.00, "yield_pct": 7.52, "tenor_label": "30Y"},
        {"maturity_years": 40.00, "yield_pct": 7.58, "tenor_label": "40Y"},
        {"maturity_years": 50.00, "yield_pct": 7.70, "tenor_label": "50Y"}
    ]
}

from core.db.etf_universe import CANONICAL_ETF_UNIVERSE

# Baseline ETF Matrix covering 140+ benchmark Indian ETFs across 9 categories
DEFAULT_ETF_MATRIX = CANONICAL_ETF_UNIVERSE


def ensure_sovereign_provenance_columns(cursor, is_pg: bool) -> None:
    """Schema v055 (additive, idempotent): provenance for curve, SDL and history rows + ingest log."""
    unv = UNVERIFIED_SEED_SOURCE
    if is_pg:
        cursor.execute("ALTER TABLE sovereign_benchmarks ADD COLUMN IF NOT EXISTS security_name VARCHAR(120);")
        cursor.execute("ALTER TABLE sovereign_benchmarks ADD COLUMN IF NOT EXISTS source_ref VARCHAR(240);")
        cursor.execute(f"ALTER TABLE sovereign_curve_history ADD COLUMN IF NOT EXISTS source VARCHAR(100) DEFAULT '{unv}';")
        cursor.execute(f"ALTER TABLE sovereign_sdl_spreads ADD COLUMN IF NOT EXISTS source VARCHAR(100) DEFAULT '{unv}';")
        cursor.execute("ALTER TABLE sovereign_sdl_spreads ADD COLUMN IF NOT EXISTS source_ref VARCHAR(240);")
        cursor.execute("ALTER TABLE sovereign_sdl_spreads ADD COLUMN IF NOT EXISTS observed_date VARCHAR(20);")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sovereign_ingest_log (
                prid INTEGER PRIMARY KEY,
                category VARCHAR(30) NOT NULL,
                status VARCHAR(30) NOT NULL,
                observed_date VARCHAR(20),
                source_ref VARCHAR(240),
                scanned_at TIMESTAMPTZ DEFAULT now()
            );
        """)
        return
    def _add(table: str, col: str, ddl: str) -> None:
        cols = {r[1] for r in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl};")
    _add("sovereign_benchmarks", "security_name", "TEXT")
    _add("sovereign_benchmarks", "source_ref", "TEXT")
    _add("sovereign_curve_history", "source", f"TEXT DEFAULT '{unv}'")
    _add("sovereign_sdl_spreads", "source", f"TEXT DEFAULT '{unv}'")
    _add("sovereign_sdl_spreads", "source_ref", "TEXT")
    _add("sovereign_sdl_spreads", "observed_date", "TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sovereign_ingest_log (
            prid INTEGER PRIMARY KEY,
            category TEXT NOT NULL,
            status TEXT NOT NULL,
            observed_date TEXT,
            source_ref TEXT,
            scanned_at TEXT DEFAULT (datetime('now'))
        );
    """)


def save_verified_benchmark_observation(obs: Dict[str, Any]) -> bool:
    """Upserts one dated, officially sourced observation. An older auction never replaces a newer one,
    and a row without a source reference or a valid ISO auction date is refused."""
    try:
        obs_date = datetime.strptime(str(obs.get("auction_date")), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        logger.warning("Refused benchmark observation without ISO auction date: %s", obs.get("tenor_label"))
        return False
    if not obs.get("source_ref") or not _is_verified_source_label(obs.get("source")):
        logger.warning("Refused benchmark observation without verified source/reference: %s", obs.get("tenor_label"))
        return False
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url()) or is_postgres_connection(conn)
    now_expr = "now()" if is_pg else "(datetime('now', '+5 hours', '+30 minutes') || '+05:30')"
    excl = "EXCLUDED" if is_pg else "excluded"
    try:
        cursor.execute(f"SELECT auction_date, source FROM sovereign_benchmarks WHERE tenor_label = {p}", (obs["tenor_label"],))
        prev = cursor.fetchone()
        if prev and _is_verified_source_label(prev[1]):
            try:
                if datetime.strptime(str(prev[0]), "%Y-%m-%d").date() > obs_date:
                    return False
            except ValueError:
                pass
        cursor.execute(
            f"""INSERT INTO sovereign_benchmarks (tenor_label, instrument_type, maturity_years, cut_off_yield,
                    auction_date, source, security_name, source_ref, updated_at)
                VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{now_expr})
                ON CONFLICT (tenor_label) DO UPDATE SET
                    instrument_type = {excl}.instrument_type, maturity_years = {excl}.maturity_years,
                    cut_off_yield = {excl}.cut_off_yield, auction_date = {excl}.auction_date,
                    source = {excl}.source, security_name = {excl}.security_name,
                    source_ref = {excl}.source_ref, updated_at = {now_expr}""",
            (obs["tenor_label"], obs["instrument_type"], float(obs["maturity_years"]), float(obs["cut_off_yield"]),
             obs_date.isoformat(), str(obs["source"]), obs.get("security_name"), str(obs["source_ref"])),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error saving verified benchmark {obs.get('tenor_label')}: {e}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def save_sdl_observation(obs: Dict[str, Any]) -> bool:
    """Upserts a state's latest officially sourced SDL observation. Fiscal tier and debt/GSDP are marked
    NOT_SOURCED (they are not part of any RBI auction release) and must not be rendered as ratings."""
    try:
        obs_date = datetime.strptime(str(obs.get("observed_date")), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    if not obs.get("source_ref") or not _is_verified_source_label(obs.get("source")):
        return False
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url()) or is_postgres_connection(conn)
    now_expr = "now()" if is_pg else "(datetime('now', '+5 hours', '+30 minutes') || '+05:30')"
    excl = "EXCLUDED" if is_pg else "excluded"
    try:
        cursor.execute(f"SELECT observed_date, source FROM sovereign_sdl_spreads WHERE state_name = {p}", (obs["state_name"],))
        prev = cursor.fetchone()
        if prev and prev[0] and _is_verified_source_label(prev[1]) and str(prev[0]) > obs_date.isoformat():
            return False
        code = obs.get("state_code") or str(obs["state_name"]).upper()[:2]
        cursor.execute(
            f"""INSERT INTO sovereign_sdl_spreads (state_name, state_code, tenor_years, cut_off_yield, spread_over_gsec_bps,
                    fiscal_tier, debt_to_gsdp_pct, auction_date, source, source_ref, observed_date, updated_at)
                VALUES ({p},{p},{p},{p},{p},'NOT_SOURCED',0.0,{p},{p},{p},{p},{now_expr})
                ON CONFLICT (state_name) DO UPDATE SET
                    state_code = {excl}.state_code, tenor_years = {excl}.tenor_years, cut_off_yield = {excl}.cut_off_yield,
                    spread_over_gsec_bps = {excl}.spread_over_gsec_bps, fiscal_tier = 'NOT_SOURCED', debt_to_gsdp_pct = 0.0,
                    auction_date = {excl}.auction_date, source = {excl}.source, source_ref = {excl}.source_ref,
                    observed_date = {excl}.observed_date, updated_at = {now_expr}""",
            (obs["state_name"], code, float(obs["tenor_years"]), float(obs["cut_off_yield"]),
             float(obs["spread_over_gsec_bps"]), obs_date.isoformat(), str(obs["source"]), str(obs["source_ref"]),
             obs_date.isoformat()),
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error saving SDL observation {obs.get('state_name')}: {e}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def save_sovereign_benchmark(bench: Dict[str, Any]) -> bool:
    """Inserts or updates a sovereign benchmark yield entry."""
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url())

    try:
        if is_pg:
            query = f"""
                INSERT INTO sovereign_benchmarks (
                    tenor_label, instrument_type, maturity_years, cut_off_yield,
                    auction_date, source, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, now())
                ON CONFLICT (tenor_label) DO UPDATE SET
                    instrument_type = EXCLUDED.instrument_type,
                    maturity_years = EXCLUDED.maturity_years,
                    updated_at = CASE
                        WHEN ABS(sovereign_benchmarks.cut_off_yield - EXCLUDED.cut_off_yield) >= 0.000001
                          OR COALESCE(sovereign_benchmarks.auction_date, '') <> COALESCE(EXCLUDED.auction_date, '')
                          OR COALESCE(sovereign_benchmarks.source, '') <> COALESCE(EXCLUDED.source, '')
                        THEN now()
                        ELSE sovereign_benchmarks.updated_at
                    END,
                    cut_off_yield = EXCLUDED.cut_off_yield,
                    auction_date = EXCLUDED.auction_date,
                    source = EXCLUDED.source;
            """
        else:
            query = f"""
                INSERT INTO sovereign_benchmarks (
                    tenor_label, instrument_type, maturity_years, cut_off_yield,
                    auction_date, source, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, (datetime('now', '+5 hours', '+30 minutes') || '+05:30'))
                ON CONFLICT (tenor_label) DO UPDATE SET
                    instrument_type = excluded.instrument_type,
                    maturity_years = excluded.maturity_years,
                    updated_at = CASE
                        WHEN ABS(sovereign_benchmarks.cut_off_yield - excluded.cut_off_yield) >= 0.000001
                          OR COALESCE(sovereign_benchmarks.auction_date, '') <> COALESCE(excluded.auction_date, '')
                          OR COALESCE(sovereign_benchmarks.source, '') <> COALESCE(excluded.source, '')
                        THEN (datetime('now', '+5 hours', '+30 minutes') || '+05:30')
                        ELSE sovereign_benchmarks.updated_at
                    END,
                    cut_off_yield = excluded.cut_off_yield,
                    auction_date = excluded.auction_date,
                    source = excluded.source;
            """
        params = (
            bench["tenor_label"],
            bench["instrument_type"],
            float(bench["maturity_years"]),
            float(bench["cut_off_yield"]),
            # Never stamp "today" as an auction date: a missing date stays blank (column is NOT NULL until v052).
            (str(bench["auction_date"]) if bench.get("auction_date") else ""),
            # Anything saved without an explicit source is an unverified seed, never an official cut-off.
            str(bench.get("source") or UNVERIFIED_SEED_SOURCE),
        )
        cursor.execute(query, params)
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error saving sovereign benchmark {bench.get('tenor_label')}: {e}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def get_sovereign_yield_curve(auto_seed: bool = False) -> List[Dict[str, Any]]:
    """Returns the persisted sovereign yield curve sorted ascending by maturity.

    Read-only: it never inserts seed rows and never substitutes assumed values when the table
    is empty or the database is unreachable (returns []). `auto_seed` is accepted only so older
    callers keep working; it has no effect.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("""
            SELECT id, tenor_label, instrument_type, maturity_years, cut_off_yield,
                   auction_date, source, updated_at, security_name, source_ref
            FROM sovereign_benchmarks
            ORDER BY maturity_years ASC, instrument_type ASC;
        """)
        rows = cursor.fetchall()
        results = []
        for r in rows:
            results.append({
                "id": r[0],
                "tenor_label": r[1],
                "instrument_type": r[2],
                "maturity_years": float(r[3]),
                "cut_off_yield": float(r[4]),
                "auction_date": str(r[5]) if r[5] is not None else None,
                "source": r[6],
                "updated_at": str(r[7]),
                "security_name": r[8],
                "source_ref": r[9],
            })
        return results
    except Exception as e:
        logger.error(f"Error fetching sovereign yield curve: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


get_all_sovereign_benchmarks = get_sovereign_yield_curve


def fetch_live_rbi_ccil_yield_curve(data_source: str = "RBI_AUCTION_CUTOFF") -> Dict[str, Any]:
    """Pulls official RBI auction results (T-bill, G-Sec, SDL) into the database.

    The name is kept for the reality-audit gate. Behind `SOVEREIGN_LIVE_INGEST=1` it runs the RBI press-release
    ingester (core/ingestion/rbi_auctions.py); otherwise it is inert and reports STATUTORY_BASELINE. CCIL is not
    used: its terms of use forbid automated collection and commercial use.
    """
    from core.ingestion.rbi_auctions import ingest_enabled, ingest_rbi_auctions

    if not ingest_enabled():
        return {"status": "STATUTORY_BASELINE", "data_source": "STATIC_BASELINE_REFERENCE",
                "live_benchmarks": [], "is_live": False, "ingest": {"enabled": False}}
    logger.info("Ingesting RBI auction results (T-bill, G-Sec, SDL)...")
    summary = ingest_rbi_auctions()
    wrote = int(summary.get("benchmarks", 0)) + int(summary.get("sdl", 0))
    return {
        "status": "LIVE_FETCHED" if wrote else ("FEED_UNAVAILABLE" if not summary.get("rss_ok") else "NO_NEW_OBSERVATIONS"),
        "data_source": "RBI_AUCTION_CUTOFF",
        "live_benchmarks": [],
        "is_live": bool(wrote),
        "ingest": summary,
    }


def save_sovereign_curve_snapshot(edition_date: Optional[str] = None) -> int:
    """Records verified curve observations into sovereign_curve_history, keyed by each observation's own
    auction date (never by the run date), so a stale point is never re-stamped as today's curve.
    Idempotent via UNIQUE(snapshot_key, tenor_label). Returns the number of points written.
    """
    curve = [pt for pt in get_sovereign_yield_curve() if _is_verified_source_label(pt.get("source"))]
    points = []
    for pt in curve:
        try:
            key = datetime.strptime(str(pt.get("auction_date")), "%Y-%m-%d").date().isoformat()
        except (TypeError, ValueError):
            continue
        points.append((key, pt))
    if not points:
        logger.info("No verified, dated sovereign curve points; skipping history snapshot.")
        return 0

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url()) or is_postgres_connection(conn)
    excl = "EXCLUDED" if is_pg else "excluded"
    saved = 0
    try:
        for key, pt in points:
            cursor.execute(
                f"""INSERT INTO sovereign_curve_history (snapshot_key, tenor_label, maturity_years, yield_pct, source)
                    VALUES ({p}, {p}, {p}, {p}, {p})
                    ON CONFLICT (snapshot_key, tenor_label) DO UPDATE SET
                        maturity_years = {excl}.maturity_years, yield_pct = {excl}.yield_pct, source = {excl}.source;""",
                (key, pt["tenor_label"], float(pt["maturity_years"]), float(pt["cut_off_yield"]), str(pt["source"])),
            )
            saved += 1
        conn.commit()
        logger.info(f"Recorded {saved} verified sovereign curve history points.")
    except Exception as e:
        logger.error(f"Error saving sovereign curve snapshot: {e}")
        conn.rollback()
        saved = 0
    finally:
        cursor.close()
        conn.close()
    return saved


def get_sovereign_curve_history(snapshot_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves sovereign yield curve term structure history from sovereign_curve_history."""
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        if snapshot_key:
            cursor.execute(f"""
                SELECT id, snapshot_key, tenor_label, maturity_years, yield_pct
                FROM sovereign_curve_history
                WHERE snapshot_key = {p}
                ORDER BY maturity_years ASC;
            """, (snapshot_key,))
        else:
            cursor.execute("""
                SELECT id, snapshot_key, tenor_label, maturity_years, yield_pct
                FROM sovereign_curve_history
                ORDER BY snapshot_key DESC, maturity_years ASC;
            """)
        rows = cursor.fetchall()
        return [
            {
                "id": r[0],
                "snapshot_key": r[1],
                "tenor_label": r[2],
                "maturity_years": float(r[3]),
                "yield_pct": float(r[4])
            }
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error querying sovereign_curve_history: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


def refresh_daily_sovereign_benchmarks(edition_date: Optional[str] = None) -> Dict[str, Any]:
    """Synchronizes the Sovereign Yield Curve and SDL Disparity Matrix for the daily edition.
    Guarantees Source-Grounded: Does NOT overwrite historical auction_date unless verified
    live auction cut-offs are fetched from CCIL / RBI.
    """
    if not edition_date:
        edition_date = datetime.now(IST).strftime("%Y-%m-%d")

    logger.info(f"Synchronizing statutory sovereign benchmarks for edition date: {edition_date}...")
    
    # Official RBI auction ingestion (inert unless SOVEREIGN_LIVE_INGEST=1)
    live_feed = fetch_live_rbi_ccil_yield_curve()
    active_source = live_feed.get("data_source", "STATIC_BASELINE_REFERENCE")
    is_live = bool(live_feed.get("is_live", False))

    existing_bench_map = {
        pt["tenor_label"]: pt for pt in get_sovereign_yield_curve()
    }
    benchmarks_updated = 0
    for bench in DEFAULT_SOVEREIGN_BENCHMARKS:
        if bench["tenor_label"] in existing_bench_map:
            benchmarks_updated += 1  # keep whatever is persisted (verified observation or earlier seed)
            continue
        b_copy = dict(bench)
        b_copy["source"] = UNVERIFIED_SEED_SOURCE
        if save_sovereign_benchmark(b_copy):
            benchmarks_updated += 1

    # SDL rows come only from official auction results (ingester); seeds are never written here.
    sdl_updated = int((live_feed.get("ingest") or {}).get("sdl", 0))

    # Synchronize macro monetary corridor rates without restamping updated_at or reverting live updates
    macro_updated = 0
    live_macro = fetch_live_rbi_mospi_macro_corridor()
    live_macro_map = live_macro.get("rates", {})
    is_live_macro = bool(live_macro.get("is_live"))

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url()) or is_postgres_connection(conn)
    now_expr = "now()" if is_pg else "(datetime('now', '+5 hours', '+30 minutes') || '+05:30')"
    excl = "EXCLUDED" if is_pg else "excluded"
    try:
        cursor.execute("SELECT metric_key, metric_value, updated_at FROM sovereign_macro_rates;")
        existing_macro = {str(r[0]): (float(r[1]), r[2]) for r in cursor.fetchall() if r and r[0]}

        for m in DEFAULT_MACRO_RATES:
            m_key = m["metric_key"]
            metric_name_val = m.get("metric_name") or m.get("indicator_name", "")
            live_override = live_macro_map.get(m_key)
            prev_entry = existing_macro.get(m_key)

            # Never revert an existing DB macro observation with static baseline defaults when offline
            if prev_entry is not None and not (is_live_macro and live_override):
                continue

            val_to_save = float(live_override["metric_value"]) if live_override else float(m["metric_value"])
            period_to_save = str(live_override.get("period_label") or m["period_label"]) if live_override else m["period_label"]
            source_to_save = str(live_override.get("source") or m["source"]) if live_override else m["source"]

            value_changed = prev_entry is None or abs(prev_entry[0] - val_to_save) >= 1e-6

            if prev_entry is None or value_changed or (is_live_macro and live_override):
                q_macro = f"""
                    INSERT INTO sovereign_macro_rates (metric_key, metric_name, metric_value, unit, period_label, source, updated_at)
                    VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {now_expr})
                    ON CONFLICT (metric_key) DO UPDATE SET
                        metric_name = {excl}.metric_name,
                        metric_value = {excl}.metric_value,
                        unit = {excl}.unit,
                        period_label = {excl}.period_label,
                        source = {excl}.source,
                        updated_at = {now_expr};
                """
                cursor.execute(q_macro, (m_key, metric_name_val, val_to_save, m["unit"], period_to_save, source_to_save))
                macro_updated += 1
        conn.commit()
    except Exception as macro_err:
        logger.warning(f"Macro monetary corridor sync notice: {macro_err}")
        conn.rollback()
    finally:
        cursor.close()
        conn.close()

    # Record daily term-structure snapshot into sovereign_curve_history
    curve_snapshots = save_sovereign_curve_snapshot(edition_date)

    from core.ingestion.rbi_auctions import ingest_enabled as _ingest_on

    newest_verified = max(
        (pt["auction_date"] for pt in get_sovereign_yield_curve()
         if _is_verified_source_label(pt.get("source")) and pt.get("auction_date")),
        default=None,
    )
    stale_days = None
    if newest_verified:
        try:
            stale_days = (datetime.now(IST).date() - datetime.strptime(newest_verified[:10], "%Y-%m-%d").date()).days
        except ValueError:
            stale_days = None
    if _ingest_on() and (newest_verified is None or stale_days is None or stale_days > 10):
        logger.error("SOVEREIGN_STALE: no verified sovereign observation in the last 10 days (newest=%s).", newest_verified)

    summary = {
        "status": "SUCCESS",
        "newest_verified_observation": newest_verified,
        "stale_days": stale_days,
        "edition_date": edition_date,
        "data_source": active_source,
        "is_live": is_live,
        "benchmarks_updated": benchmarks_updated,
        "sdl_spreads_updated": sdl_updated,
        "curve_snapshots_saved": curve_snapshots,
        "total_tenors": len(DEFAULT_SOVEREIGN_BENCHMARKS),
        "total_sdls": len(DEFAULT_SDL_MATRIX)
    }
    logger.info(f"Sovereign benchmark refresh complete: {benchmarks_updated} tenors ({active_source}), {sdl_updated} SDLs, {curve_snapshots} curve snapshots for {edition_date}.")
    return summary
def get_sovereign_curve_analytics() -> Dict[str, Any]:
    """Computes key sovereign curve macro metrics: slope, credit spread, and real yield."""
    curve = get_sovereign_yield_curve()
    tenor_map = {item["tenor_label"]: item["cut_off_yield"] for item in curve}

    tbill_91d = tenor_map.get("91D_TBILL", 6.84)
    gsec_2y = tenor_map.get("2Y_GSEC", 7.02)
    gsec_10y = tenor_map.get("10Y_GSEC", 7.12)
    gsec_30y = tenor_map.get("30Y_GSEC", 7.24)
    gsec_50y = tenor_map.get("50Y_GSEC", 7.46)
    sgrb_10y = tenor_map.get("10Y_SGRB", 7.08)
    sdl_10y = tenor_map.get("10Y_SDL", 7.45)

    # 10Y G-Sec vs 91D T-Bill slope (Term Spread in basis points)
    term_spread_bps = round((gsec_10y - tbill_91d) * 100, 1)

    # Policy Transmission Slope (10Y minus 2Y)
    policy_slope_bps = round((gsec_10y - gsec_2y) * 100, 1)

    # Long-Duration Risk Premium (30Y minus 10Y)
    long_premium_bps = round((gsec_30y - gsec_10y) * 100, 1)

    # Sovereign Greenium (10Y G-Sec minus 10Y Green Bond)
    greenium_bps = round((gsec_10y - sgrb_10y) * 100, 1)

    # 10Y State Development Loan (SDL) vs Central G-Sec spread
    sdl_spread_bps = round((sdl_10y - gsec_10y) * 100, 1)

    return {
        "benchmark_10y_gsec": gsec_10y,
        "risk_free_short_tbill": tbill_91d,
        "gsec_2y": gsec_2y,
        "gsec_30y": gsec_30y,
        "gsec_50y": gsec_50y,
        "sgrb_10y": sgrb_10y,
        "sdl_state_yield": sdl_10y,
        "term_spread_bps": term_spread_bps,
        "policy_slope_bps": policy_slope_bps,
        "long_premium_bps": long_premium_bps,
        "greenium_bps": greenium_bps,
        "sdl_credit_spread_bps": sdl_spread_bps,
        "curve_shape": "Normal (Upward Sloping)" if term_spread_bps > 15 else ("Flat" if term_spread_bps >= -10 else "Inverted"),
        "curve_points": curve
    }


def save_sovereign_sdl_item(item: Dict[str, Any]) -> bool:
    """Inserts or updates a state development loan benchmark."""
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url())

    try:
        if is_pg:
            query = f"""
                INSERT INTO sovereign_sdl_spreads (
                    state_name, state_code, tenor_years, cut_off_yield,
                    spread_over_gsec_bps, fiscal_tier, debt_to_gsdp_pct,
                    auction_date, source, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, now())
                ON CONFLICT (state_name) DO UPDATE SET
                    source = EXCLUDED.source,
                    state_code = EXCLUDED.state_code,
                    tenor_years = EXCLUDED.tenor_years,
                    cut_off_yield = EXCLUDED.cut_off_yield,
                    spread_over_gsec_bps = EXCLUDED.spread_over_gsec_bps,
                    fiscal_tier = EXCLUDED.fiscal_tier,
                    debt_to_gsdp_pct = EXCLUDED.debt_to_gsdp_pct,
                    auction_date = EXCLUDED.auction_date,
                    updated_at = now();
            """
        else:
            query = f"""
                INSERT INTO sovereign_sdl_spreads (
                    state_name, state_code, tenor_years, cut_off_yield,
                    spread_over_gsec_bps, fiscal_tier, debt_to_gsdp_pct,
                    auction_date, source, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, (datetime('now', '+5 hours', '+30 minutes') || '+05:30'))
                ON CONFLICT (state_name) DO UPDATE SET
                    source = excluded.source,
                    state_code = excluded.state_code,
                    tenor_years = excluded.tenor_years,
                    cut_off_yield = excluded.cut_off_yield,
                    spread_over_gsec_bps = excluded.spread_over_gsec_bps,
                    fiscal_tier = excluded.fiscal_tier,
                    debt_to_gsdp_pct = excluded.debt_to_gsdp_pct,
                    auction_date = excluded.auction_date,
                    updated_at = (datetime('now', '+5 hours', '+30 minutes') || '+05:30');
            """
        params = (
            item["state_name"],
            item["state_code"],
            float(item.get("tenor_years", 10.0)),
            float(item["cut_off_yield"]),
            float(item["spread_over_gsec_bps"]),
            item.get("fiscal_tier", "TIER_1_PRUDENT"),
            float(item.get("debt_to_gsdp_pct", 0.0)),
            str(item.get("auction_date") or ""),
            str(item.get("source") or UNVERIFIED_SEED_SOURCE),
        )
        cursor.execute(query, params)
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error saving SDL benchmark {item.get('state_name')}: {e}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def get_sovereign_sdl_matrix(verified_only: bool = True) -> List[Dict[str, Any]]:
    """Returns State Development Loan observations ranked by spread.

    Read-only. By default only rows with a verified, referenced source are returned, so seeded rows
    are hidden (Pending) until an official RBI auction result replaces them.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("""
            SELECT id, state_name, state_code, tenor_years, cut_off_yield,
                   spread_over_gsec_bps, fiscal_tier, debt_to_gsdp_pct,
                   auction_date, updated_at, source, source_ref, observed_date
            FROM sovereign_sdl_spreads
            ORDER BY spread_over_gsec_bps ASC;
        """)
        results = []
        for r in cursor.fetchall():
            verified = _is_verified_source_label(r[10])
            if verified_only and not verified:
                continue
            results.append({
                "id": r[0],
                "state_name": r[1],
                "state_code": r[2],
                "tenor_years": float(r[3]),
                "cut_off_yield": float(r[4]),
                "spread_over_gsec_bps": float(r[5]),
                "fiscal_tier": r[6],
                "debt_to_gsdp_pct": float(r[7]),
                "auction_date": str(r[8]),
                "updated_at": str(r[9]),
                "source": r[10],
                "source_ref": r[11],
                "observed_date": r[12],
                "is_verified": verified,
            })
        return results
    except Exception as e:
        logger.error(f"Error fetching SDL matrix: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


get_sdl_state_spreads = get_sovereign_sdl_matrix



def get_macro_monetary_corridor(auto_seed: bool = False) -> Dict[str, Any]:
    """Returns policy rates (Repo, SDF, MSF), CPI inflation, and real yield metrics.

    Read-only: never inserts baseline figures nor substitutes assumed values on error.
    `auto_seed` is accepted for backward compatibility and ignored.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("""
            SELECT metric_key, metric_name, metric_value, unit, period_label, source
            FROM sovereign_macro_rates;
        """)
        rows = cursor.fetchall()

        result_dict = {}
        for r in rows:
            src_str = str(r[5] or "").strip()
            is_unverified_seed = (
                not src_str
                or "FALLBACK" in src_str.upper()
                or "ASSUMED" in src_str.upper()
                or "UNVERIFIED" in src_str.upper()
                or "STATIC_BASELINE" in src_str.upper()
            )
            result_dict[r[0]] = {
                "key": r[0],
                "name": r[1],
                "indicator_name": r[1],
                "value": float(r[2]),
                "unit": r[3],
                "period": r[4],
                "period_label": r[4],
                "source": src_str or "UNVERIFIED_MACRO_ROW",
                "is_fallback": is_unverified_seed,
            }
        return result_dict
    except Exception as e:
        logger.error(f"Error fetching macro rates: {e}")
        return {}
    finally:
        cursor.close()
        conn.close()


def parse_rbi_current_rates(page: str) -> Dict[str, float]:
    """Parses the RBI homepage 'Current Rates' block. Returns {} unless repo, SDF and MSF are all present,
    each within range, and correctly ordered (SDF < repo < MSF); a partial or inverted corridor is never used."""
    import html as _html
    import re

    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page or "", flags=re.S | re.I)
    text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", text)))
    found: Dict[str, float] = {}
    for key, label in (("repo_rate", r"Policy Repo Rate"), ("sdf_rate", r"Standing Deposit Facility Rate"),
                       ("msf_rate", r"Marginal Standing Facility Rate")):
        m = re.search(label + r"\s*:\s*(\d{1,2}\.\d{1,4})\s*%", text)
        if not m:
            return {}
        v = float(m.group(1))
        if not 2.0 <= v <= 12.0:
            return {}
        found[key] = round(v, 2)
    if not (found["sdf_rate"] < found["repo_rate"] < found["msf_rate"]):
        return {}
    return found


def fetch_live_rbi_mospi_macro_corridor() -> Dict[str, Any]:
    """Reads the RBI policy corridor (repo, SDF, MSF) from the RBI homepage 'Current Rates' block.
    Fails closed: any fetch or parse doubt returns no rates. CPI is not fetched here (MOSPI feed is a later phase)."""
    import os
    import certifi
    import requests

    if os.environ.get("TESTING") == "1":
        return {"status": "SKIPPED_TEST_MODE", "is_live": False, "rates": {}}

    headers = {"User-Agent": "MoatnomicsMacroVerifier/1.0", "Accept": "text/html,*/*"}
    parsed_rates: Dict[str, Dict[str, Any]] = {}
    try:
        resp = requests.get("https://www.rbi.org.in", headers=headers, timeout=5, verify=certifi.where())
        if resp.status_code == 200 and resp.text:
            found = parse_rbi_current_rates(resp.text)
            observed = datetime.now(IST).strftime("%d %b %Y")
            labels = {"repo_rate": "RBI Monetary Policy Committee (Live Verified)",
                      "sdf_rate": "Reserve Bank of India (Live Verified)",
                      "msf_rate": "Reserve Bank of India (Live Verified)"}
            for key, val in found.items():
                parsed_rates[key] = {"metric_value": val, "source": labels[key],
                                     "period_label": f"RBI website Current Rates, read {observed}"}
        else:
            logger.warning("RBI homepage returned HTTP %s; corridor not refreshed.", resp.status_code)
    except Exception as exc:
        logger.warning("Live RBI macro corridor probe notice: %s. Existing rows are kept as they are.", exc)

    return {
        "status": "LIVE_VERIFIED" if parsed_rates else "STATUTORY_BASELINE",
        "is_live": bool(parsed_rates),
        "rates": parsed_rates,
    }


def _is_verified_source_label(source_val: Any) -> bool:
    """Returns True only when a persisted macro/curve row carries a verified non-fallback source."""
    s = str(source_val or "").strip()
    if not s:
        return False
    upper = s.upper()
    for unverified_tok in ("FALLBACK", "ASSUMED", "UNVERIFIED", "STATIC_BASELINE", "MOCK", "PLACEHOLDER"):
        if unverified_tok in upper:
            return False
    return True


def get_live_macro_anchors() -> Dict[str, Any]:
    """Unified source-of-truth macro anchor feed consumed across /savings, /opportunities,
    /calculator/tax, and Setu so inflation assumptions and risk-free rates never drift.

    Epistemic Honesty Invariant:
    - Queries persisted DB tables with `auto_seed=False` so reading anchors NEVER writes
      assumed numbers into empty tables under official MOSPI / RBI labels.
    - When a macro or yield-curve observation is absent or unverified, explicitly flags
      `*_is_fallback = True`, `*_observed_pct = None`, and labels `*_source` as
      `ASSUMED_FALLBACK (Unverified — Observation Missing)` — NEVER as `MOSPI Gazette Release`
      or `RBI_AUCTION_CUTOFF`.
    """
    corridor = get_macro_monetary_corridor(auto_seed=False)
    curve = get_sovereign_yield_curve(auto_seed=False)
    tenor_map = {pt["tenor_label"]: pt for pt in curve if pt.get("tenor_label")}

    def _resolve_macro_entry(entry: Dict[str, Any], default_val: float) -> Dict[str, Any]:
        raw_val = entry.get("value") if isinstance(entry, dict) else None
        raw_src = entry.get("source") if isinstance(entry, dict) else None
        raw_period = entry.get("period_label") if isinstance(entry, dict) else None
        verified = (raw_val is not None) and _is_verified_source_label(raw_src) and not bool(entry.get("is_fallback"))
        num_val = round(float(raw_val), 2) if raw_val is not None else round(float(default_val), 2)
        if verified:
            return {
                "pct": num_val,
                "observed_pct": num_val,
                "is_fallback": False,
                "status": "available",
                "source": str(raw_src).strip(),
                "period_label": str(raw_period or "Verified Release").strip(),
            }
        return {
            "pct": num_val,
            "observed_pct": round(float(raw_val), 2) if raw_val is not None else None,
            "is_fallback": True,
            "status": "unverified_baseline" if raw_val is not None else "missing_assumed_fallback",
            "source": (
                str(raw_src).strip()
                if (raw_val is not None and raw_src and not _is_verified_source_label(raw_src))
                else "ASSUMED_FALLBACK (Unverified — Macro Observation Missing)"
            ),
            "period_label": (
                f"{raw_period} [Unverified Baseline]"
                if (raw_val is not None and raw_period)
                else "Assumed Modeling Fallback (Live Observation Missing)"
            ),
        }

    def _resolve_curve_point(pt: Dict[str, Any], default_val: float) -> Dict[str, Any]:
        raw_val = pt.get("cut_off_yield") if isinstance(pt, dict) else None
        raw_src = pt.get("source") if isinstance(pt, dict) else None
        raw_date = pt.get("auction_date") if isinstance(pt, dict) else None
        verified = (
            raw_val is not None
            and _is_verified_source_label(raw_src)
            and bool(str(raw_date or "").strip())
            and not bool(pt.get("is_fallback"))
        )
        if verified:
            try:
                age_days = (datetime.now(IST).date() - datetime.strptime(str(raw_date).strip()[:10], "%Y-%m-%d").date()).days
            except ValueError:
                age_days = None
            if age_days is None or age_days > ANCHOR_MAX_AGE_DAYS:
                logger.warning("Sovereign anchor %s is stale (observed %s); treated as unverified baseline.", pt.get("tenor_label"), raw_date)
                verified = False
        num_val = round(float(raw_val), 2) if raw_val is not None else round(float(default_val), 2)
        if verified:
            return {
                "pct": num_val,
                "observed_pct": num_val,
                "is_fallback": False,
                "status": "available",
                "source": str(raw_src).strip(),
                "auction_date": str(raw_date).strip(),
            }
        return {
            "pct": num_val,
            "observed_pct": round(float(raw_val), 2) if raw_val is not None else None,
            "is_fallback": True,
            "status": "unverified_baseline" if raw_val is not None else "missing_assumed_fallback",
            "source": (
                str(raw_src).strip()
                if (raw_val is not None and raw_src and not _is_verified_source_label(raw_src))
                else "ASSUMED_FALLBACK (Unverified — Curve Observation Missing)"
            ),
            "auction_date": str(raw_date).strip() if (raw_val is not None and raw_date) else None,
        }

    cpi_res = _resolve_macro_entry(corridor.get("cpi_inflation", {}), 3.65)
    repo_res = _resolve_macro_entry(corridor.get("repo_rate", {}), 6.50)
    sdf_res = _resolve_macro_entry(corridor.get("sdf_rate", {}), 6.25)
    msf_res = _resolve_macro_entry(corridor.get("msf_rate", {}), 6.75)

    g10_res = _resolve_curve_point(tenor_map.get("10Y_GSEC", {}), 7.12)
    t91_res = _resolve_curve_point(tenor_map.get("91D_TBILL", {}), 6.84)
    t182_res = _resolve_curve_point(tenor_map.get("182D_TBILL", {}), 6.92)
    t364_res = _resolve_curve_point(tenor_map.get("364D_TBILL", {}), 6.96)

    cpi_pct = cpi_res["pct"]
    gsec_10y_pct = g10_res["pct"]
    fisher_real_10y = (((1.0 + (gsec_10y_pct / 100.0)) / (1.0 + (cpi_pct / 100.0))) - 1.0) * 100.0
    any_fallback = any(
        r["is_fallback"] for r in (cpi_res, repo_res, g10_res, t91_res)
    )

    return {
        "cpi_inflation_pct": cpi_pct,
        "cpi_observed_pct": cpi_res["observed_pct"],
        "cpi_is_fallback": cpi_res["is_fallback"],
        "cpi_status": cpi_res["status"],
        "cpi_source": cpi_res["source"],
        "cpi_period_label": cpi_res["period_label"],
        "gsec_10y_pct": gsec_10y_pct,
        "gsec_10y_observed_pct": g10_res["observed_pct"],
        "gsec_10y_is_fallback": g10_res["is_fallback"],
        "gsec_10y_status": g10_res["status"],
        "gsec_10y_auction_date": g10_res["auction_date"],
        "gsec_10y_source": g10_res["source"],
        "tbill_91d_pct": t91_res["pct"],
        "tbill_91d_observed_pct": t91_res["observed_pct"],
        "tbill_91d_is_fallback": t91_res["is_fallback"],
        "tbill_91d_source": t91_res["source"],
        "tbill_91d_auction_date": t91_res["auction_date"],
        "tbill_182d_pct": t182_res["pct"],
        "tbill_182d_is_fallback": t182_res["is_fallback"],
        "tbill_364d_pct": t364_res["pct"],
        "tbill_364d_is_fallback": t364_res["is_fallback"],
        "repo_rate_pct": repo_res["pct"],
        "rbi_repo_rate_pct": repo_res["pct"],
        "repo_observed_pct": repo_res["observed_pct"],
        "repo_is_fallback": repo_res["is_fallback"],
        "repo_source": repo_res["source"],
        "sdf_rate_pct": sdf_res["pct"],
        "sdf_is_fallback": sdf_res["is_fallback"],
        "sdf_source": sdf_res["source"],
        "msf_rate_pct": msf_res["pct"],
        "msf_is_fallback": msf_res["is_fallback"],
        "msf_source": msf_res["source"],
        "real_10y_fisher_pct": round(fisher_real_10y, 2),
        "is_fallback": any_fallback,
        "as_of": g10_res["auction_date"] if not g10_res["is_fallback"] else "Unverified Fallback Assumption",
    }


def get_historical_sovereign_curves() -> Dict[str, List[Dict[str, Any]]]:
    """Returns multi-curve historical overlays (current, 1-month ago, 1-year ago)."""
    return DEFAULT_HISTORICAL_CURVES


def save_etf_matrix_item(item: Dict[str, Any]) -> bool:
    """Inserts or updates an entry in the national ETF matrix."""
    return save_etf_matrix_items([item]) > 0


def save_etf_matrix_items(items: List[Dict[str, Any]]) -> int:
    """Batch inserts or updates entries in the national ETF matrix in a single transaction."""
    if not items:
        return 0

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url())
    saved_count = 0

    try:
        if is_pg:
            query = f"""
                INSERT INTO etf_matrix (
                    symbol, scheme_name, category, underlying_index,
                    last_price, nav, premium_discount_pct, tracking_error_1y,
                    expense_ratio_pct, aum_crores, avg_daily_volume,
                    avg_daily_turnover_cr, liquidity_tier, scheme_code, isin, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, now())
                ON CONFLICT (symbol) DO UPDATE SET
                    scheme_name = EXCLUDED.scheme_name,
                    category = EXCLUDED.category,
                    underlying_index = EXCLUDED.underlying_index,
                    last_price = EXCLUDED.last_price,
                    nav = EXCLUDED.nav,
                    premium_discount_pct = EXCLUDED.premium_discount_pct,
                    tracking_error_1y = EXCLUDED.tracking_error_1y,
                    expense_ratio_pct = EXCLUDED.expense_ratio_pct,
                    aum_crores = EXCLUDED.aum_crores,
                    avg_daily_volume = EXCLUDED.avg_daily_volume,
                    avg_daily_turnover_cr = EXCLUDED.avg_daily_turnover_cr,
                    liquidity_tier = EXCLUDED.liquidity_tier,
                    scheme_code = COALESCE(EXCLUDED.scheme_code, etf_matrix.scheme_code),
                    isin = COALESCE(EXCLUDED.isin, etf_matrix.isin),
                    updated_at = now();
            """
        else:
            query = f"""
                INSERT INTO etf_matrix (
                    symbol, scheme_name, category, underlying_index,
                    last_price, nav, premium_discount_pct, tracking_error_1y,
                    expense_ratio_pct, aum_crores, avg_daily_volume,
                    avg_daily_turnover_cr, liquidity_tier, scheme_code, isin, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, (datetime('now', '+5 hours', '+30 minutes') || '+05:30'))
                ON CONFLICT (symbol) DO UPDATE SET
                    scheme_name = excluded.scheme_name,
                    category = excluded.category,
                    underlying_index = excluded.underlying_index,
                    last_price = excluded.last_price,
                    nav = excluded.nav,
                    premium_discount_pct = excluded.premium_discount_pct,
                    tracking_error_1y = excluded.tracking_error_1y,
                    expense_ratio_pct = excluded.expense_ratio_pct,
                    aum_crores = excluded.aum_crores,
                    avg_daily_volume = excluded.avg_daily_volume,
                    avg_daily_turnover_cr = excluded.avg_daily_turnover_cr,
                    liquidity_tier = excluded.liquidity_tier,
                    scheme_code = COALESCE(excluded.scheme_code, etf_matrix.scheme_code),
                    isin = COALESCE(excluded.isin, etf_matrix.isin),
                    updated_at = (datetime('now', '+5 hours', '+30 minutes') || '+05:30');
            """

        for item in items:
            lp = float(item.get("last_price", item.get("cmp_inr", 0.0)))
            nv = float(item.get("nav", item.get("nav_inr", 0.0)))
            prem_disc = round(((lp - nv) / nv) * 100, 2) if nv > 0 else 0.0

            params = (
                item["symbol"].upper(),
                item.get("scheme_name", item.get("name", item["symbol"])),
                item.get("category", "EQUITY_INDEX"),
                item.get("underlying_index", item.get("benchmark_index", "Nifty 50 TRI")),
                lp,
                nv,
                prem_disc,
                float(item.get("tracking_error_1y", item.get("tracking_error_pct", 0.05))),
                float(item.get("expense_ratio_pct", item.get("ter_pct", 0.10))),
                float(item.get("aum_crores", 1000.0)),
                float(item.get("avg_daily_volume", item.get("avg_daily_volume_shares", 500000.0))),
                float(item.get("avg_daily_turnover_cr", 10.0)),
                item.get("liquidity_tier", "HIGH_LIQUIDITY"),
                item.get("scheme_code"),
                item.get("isin"),
            )
            cursor.execute(query, params)
            saved_count += 1

        conn.commit()
        return saved_count
    except Exception as e:
        logger.error(f"Error batch saving ETF matrix items: {e}")
        conn.rollback()
        return 0
    finally:
        cursor.close()
        conn.close()


def get_etf_count() -> int:
    """Lightweight helper returning total number of ETFs in the matrix table."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) FROM etf_matrix;")
        row = cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception as e:
        logger.warning(f"Error querying ETF count: {e}")
        return 0
    finally:
        cursor.close()
        conn.close()


def get_etf_matrix(
    category: Optional[str] = None,
    query: Optional[str] = None,
    sort_by: Optional[str] = None,
    limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Retrieves all ETFs in the matrix with optional category filtering, text search, and sorting."""
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        where_clauses = []
        params = []

        if category and category.strip().upper() != "ALL":
            where_clauses.append(f"category = {p}")
            params.append(category.strip().upper())

        if query and query.strip():
            clean_q = f"%{query.strip().upper()}%"
            where_clauses.append(f"(UPPER(symbol) LIKE {p} OR UPPER(scheme_name) LIKE {p} OR UPPER(underlying_index) LIKE {p})")
            params.extend([clean_q, clean_q, clean_q])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        sort_map = {
            "aum_desc": "aum_crores DESC",
            "volume_desc": "avg_daily_volume DESC",
            "turnover_desc": "avg_daily_turnover_cr DESC",
            "tracking_error_asc": "tracking_error_1y ASC",
            "expense_ratio_asc": "expense_ratio_pct ASC",
            "nav_divergence_desc": "ABS(premium_discount_pct) DESC",
            "discount_desc": "premium_discount_pct ASC",
            "premium_desc": "premium_discount_pct DESC",
            "symbol_asc": "symbol ASC"
        }
        order_sql = sort_map.get(sort_by, "aum_crores DESC")

        if limit and isinstance(limit, int) and limit > 0:
            limit_sql = f"LIMIT {p}"
            params.append(int(limit))
        else:
            limit_sql = ""

        sql = f"""
            SELECT id, symbol, scheme_name, category, underlying_index,
                   last_price, nav, premium_discount_pct, tracking_error_1y,
                   expense_ratio_pct, aum_crores, avg_daily_volume,
                   avg_daily_turnover_cr, liquidity_tier, scheme_code, isin, updated_at
            FROM etf_matrix
            {where_sql}
            ORDER BY {order_sql}
            {limit_sql};
        """
        cursor.execute(sql, tuple(params))
        rows = cursor.fetchall()

        if not rows:
            cursor.execute("SELECT COUNT(*) FROM etf_matrix;")
            total_in_table = cursor.fetchone()[0]
            if total_in_table == 0:
                logger.info("ETF matrix table is empty. Initializing baseline canonical ETFs...")
                save_etf_matrix_items(DEFAULT_ETF_MATRIX)
                cursor.execute(sql, tuple(params))
                rows = cursor.fetchall()

        results = []
        for r in rows:
            results.append({
                "id": r[0],
                "symbol": r[1],
                "scheme_name": r[2],
                "category": r[3],
                "underlying_index": r[4],
                "last_price": float(r[5]),
                "nav": float(r[6]),
                "premium_discount_pct": float(r[7]),
                "tracking_error_1y": float(r[8]),
                "expense_ratio_pct": float(r[9]),
                "aum_crores": float(r[10]),
                "avg_daily_volume": float(r[11]),
                "avg_daily_turnover_cr": float(r[12]),
                "liquidity_tier": r[13],
                "scheme_code": r[14],
                "isin": r[15],
                "updated_at": str(r[16]),
            })
        return results
    except Exception as e:
        logger.error(f"Error fetching ETF matrix: {e}")
        # Fallback to in-memory filter of canonical universe
        fallback = list(DEFAULT_ETF_MATRIX)
        if category and category.strip().upper() != "ALL":
            fallback = [x for x in fallback if x.get("category") == category.strip().upper()]
        if query and query.strip():
            cq = query.strip().upper()
            fallback = [x for x in fallback if cq in x.get("symbol", "").upper() or cq in x.get("scheme_name", "").upper()]
        return fallback
    finally:
        cursor.close()
        conn.close()


def get_etf_by_symbol(symbol: str) -> Optional[Dict[str, Any]]:
    """Retrieves a single ETF by its exchange symbol."""
    if not symbol:
        return None

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        query = f"""
            SELECT id, symbol, scheme_name, category, underlying_index,
                   last_price, nav, premium_discount_pct, tracking_error_1y,
                   expense_ratio_pct, aum_crores, avg_daily_volume,
                   avg_daily_turnover_cr, liquidity_tier, scheme_code, isin, updated_at
            FROM etf_matrix
            WHERE UPPER(symbol) = {p}
            LIMIT 1;
        """
        cursor.execute(query, (symbol.strip().upper(),))
        r = cursor.fetchone()
        if not r:
            # Check canonical universe
            for item in DEFAULT_ETF_MATRIX:
                if item["symbol"].upper() == symbol.strip().upper():
                    return dict(item)
            return None

        return {
            "id": r[0],
            "symbol": r[1],
            "scheme_name": r[2],
            "category": r[3],
            "underlying_index": r[4],
            "last_price": float(r[5]),
            "nav": float(r[6]),
            "premium_discount_pct": float(r[7]),
            "tracking_error_1y": float(r[8]),
            "expense_ratio_pct": float(r[9]),
            "aum_crores": float(r[10]),
            "avg_daily_volume": float(r[11]),
            "avg_daily_turnover_cr": float(r[12]),
            "liquidity_tier": r[13],
            "scheme_code": r[14],
            "isin": r[15],
            "updated_at": str(r[16]),
        }
    except Exception as e:
        logger.error(f"Error fetching ETF by symbol {symbol}: {e}")
        for item in DEFAULT_ETF_MATRIX:
            if item["symbol"].upper() == symbol.strip().upper():
                return dict(item)
        return None
    finally:
        cursor.close()
        conn.close()
