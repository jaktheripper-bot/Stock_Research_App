import os
import re
import json
import difflib
import logging
import time
from typing import Optional
from normalizer import clean_ticker

logger = logging.getLogger("equity_research.bse_master")

PRIMARY_BSE_MAP = {
    "ONIDA": "500279",
    "MIRC": "500279",
    "MIRC ELECTRONICS": "500279",
    "ZOMATO": "543320", "ETERNAL": "543320", "PAYTM": "543396", "ONE97": "543396",
    "NYKAA": "543384", "DMART": "540376", "POLICYBAZAAR": "543390", "DELHIVERY": "543529",
    "JIOFIN": "543940", "RELIANCE": "500325", "TCS": "532540", "HDFCBANK": "500180",
    "INFY": "500209", "ICICIBANK": "532174", "ITC": "500875", "SBIN": "500112",
    "TATAMOTORS": "500570", "OLAELEC": "544225", "ATHERENERGY": "544397",
    "WIPRO": "507685", "HCL": "532281", "HCLTECH": "532281", "HCL TECHNOLOGIES": "532281",
    "BHARTIARTL": "532454", "AIRTEL": "532454", "LT": "500510", "LARSEN": "500510",
    "KOTAKBANK": "500247", "KOTAK": "500247", "AXISBANK": "532215", "MARUTI": "532500",
    "TITAN": "500114", "SUNPHARMA": "524715", "TATASTEEL": "500470",
    "LTIM": "540005", "LTIMINDTREE": "540005"
}

# Under SEBI SECC / Depositories Regulations, exchanges and depositories affiliated with BSE
# list exclusively on NSE (cannot self-list on BSE). Guard against substring name collisions
# with BSE-listed Sensex ETFs (e.g. 'Kotak S&P BSE Sensex ETF' -> SENSEX1 / 532985).
NSE_ONLY_EQUITIES = {
    "BSE": "BSE",
    "BSE LIMITED": "BSE",
    "BSE LTD": "BSE",
    "CDSL": "CDSL",
    "CENTRAL DEPOSITORY SERVICES": "CDSL",
    "CENTRAL DEPOSITORY SERVICES (INDIA)": "CDSL",
    "CENTRAL DEPOSITORY SERVICES (INDIA) LIMITED": "CDSL",
    "CENTRAL DEPOSITORY SERVICES INDIA": "CDSL",
}

_ALIASES_CACHE = {"data": None, "mtime": 0}
_SCRIPS_CACHE = {"data": None, "mtime": 0}
_SUGGESTION_CANDIDATES = {"list": [], "scrips_mtime": -1, "alias_mtime": -1}

def get_dynamic_aliases() -> dict:
    """Learned ticker/name -> BSE scrip code aliases, stored in the `learned_scrip_aliases` table (v052).

    Replaces the retired dynamic_aliases.json file; see core/db/scrip_aliases.py.
    """
    from core.db.scrip_aliases import cache_version, get_learned_aliases

    data = get_learned_aliases()
    _ALIASES_CACHE["data"] = data
    _ALIASES_CACHE["mtime"] = cache_version()
    return data

def get_bse_scrips_cache() -> dict:
    """Loads and caches bse_scrips_cache.json in-memory with file mtime validation."""
    path = "bse_scrips_cache.json"
    if not os.path.exists(path):
        return {}
    try:
        mtime = os.path.getmtime(path)
        if _SCRIPS_CACHE["data"] is not None and _SCRIPS_CACHE["mtime"] == mtime:
            return _SCRIPS_CACHE["data"]
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            _SCRIPS_CACHE["data"] = data
            _SCRIPS_CACHE["mtime"] = mtime
            return data
    except Exception:
        return _SCRIPS_CACHE["data"] or {}


def resolve_scrip_from_supabase(query: str) -> str:
    """Queries Supabase bse_scrip_master via resolve_scrip() stored procedure."""
    conn = None
    cur = None
    try:
        from db import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT scrip_code FROM resolve_scrip(%s);", (query.strip(),))
        row = cur.fetchone()
        if row and row[0]:
            return str(row[0]).strip()
    except Exception:
        pass
    finally:
        if cur:
            try:
                cur.close()
            except Exception:
                pass
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return None

def _get_active_flash_model(client) -> str:
    """Discovers active Gemini Flash-Lite model for lightweight scrip lookups."""
    try:
        from core.analysis.dossier_report_synthesis import get_light_flash_model
        model = get_light_flash_model(client)
        if model:
            return model
    except Exception:
        pass
    return "gemini-3.5-flash-lite"

# Names the Gemini lookup found no BSE code for, with when to try again (monotonic seconds).
# Bond issuers and unlisted names never get a code, so without this every page or PDF that
# mentions them pays a few seconds per name again and again.
_JIT_MISSES: dict = {}
_JIT_MISS_TTL_SECONDS = 24 * 3600
_JIT_MISS_MAX = 5000


def _remember_jit_miss(name: str) -> None:
    if len(_JIT_MISSES) >= _JIT_MISS_MAX:
        _JIT_MISSES.clear()
    _JIT_MISSES[name] = time.monotonic() + _JIT_MISS_TTL_SECONDS


def resolve_scrip_via_gemini_jit(query: str) -> str:
    """
    Tier 5: Just-In-Time Gemini Grounded Search.
    Discovers official 6-digit BSE scrip codes for newly listed IPOs or unindexed companies.
    """
    if os.environ.get("TESTING") == "1":
        return None
    from core.runtime import slow_ai_lookups_allowed

    if not slow_ai_lookups_allowed():
        logger.debug("Gemini scrip lookup skipped for %r inside a time-boxed job", query)
        return None
    miss_key = clean_ticker(query)
    miss_until = _JIT_MISSES.get(miss_key)
    if miss_until and miss_until > time.monotonic():
        return None
    try:
        from google import genai
        from core.config import get_secret
        api_key = get_secret("GEMINI_API_KEY")
        if not api_key:
            return None

        from core.analysis.dossier_report_synthesis import _resolve_vertex_kwarg

        client = genai.Client(
            api_key=api_key,
            http_options={"timeout": 30000},
            **_resolve_vertex_kwarg(api_key),
        )
        prompt = (
            f"What is the official 6-digit BSE (Bombay Stock Exchange) security/scrip code for '{query}'? "
            "Reply strictly with only the 6-digit number. If not found, reply N/A."
        )
        model_name = _get_active_flash_model(client)
        chat = client.chats.create(
            model=model_name,
            config=genai.types.GenerateContentConfig(
                tools=[{"google_search": {}}],
                temperature=0.0
            )
        )
        response = chat.send_message(prompt)
        text = response.text if hasattr(response, "text") and response.text else ""
        match = re.search(r"\b(5\d{5})\b", text)
        if match:
            code = match.group(1)
            # Persist to learned_scrip_aliases for fast Tier-2 resolution on subsequent queries (all machines)
            from core.db.scrip_aliases import SOURCE_GEMINI, save_learned_alias

            save_learned_alias(clean_ticker(query), code, SOURCE_GEMINI)
            return code
        _remember_jit_miss(miss_key)
    except Exception as jit_err:
        logger.warning("Gemini scrip lookup failed for %r: %s", query, jit_err)
    return None

def is_synthetic_test_symbol(query: str) -> bool:
    """Detects test stub symbols, timestamped test runs, and synthetic mock fixtures."""
    if not query:
        return False
    clean = str(query).strip().upper()
    if any(clean.startswith(p) for p in ("COAL_", "UNITCOAL_", "TEST_", "UNIT_", "ZZTEST", "TESTCORP", "TESTPEER", "COALESCE_", "FAKE_", "MOCK_", "DUMMY_", "STATUS_TEST")):
        return True
    if "_TEST_" in clean or clean.endswith("_TEST"):
        return True
    if clean in ("TESTCORP", "TESTPEER", "ZZTESTONLY", "COALESCE_TEST"):
        return True
    if bool(re.search(r"_\d{9,}", clean)):
        return True
    return False

def resolve_bse_scrip_code(query: str) -> str:
    """
    5-Tier BSE Resolution Hierarchy:
    1. Direct 6-digit numeric check.
    2. Learned aliases (learned_scrip_aliases table, v052).
    3. Static PRIMARY_BSE_MAP and Supabase master universe (resolve_scrip RPC).
    4. Active Master Universe local cache (bse_scrips_cache.json).
    5. Just-In-Time Gemini Grounded Search.
    """
    if not query:
        return None

    clean = clean_ticker(query)
    if is_synthetic_test_symbol(clean):
        return None
    if clean in NSE_ONLY_EQUITIES:
        return None

    # 1. Direct 6-digit code
    if clean.isdigit() and len(clean) == 6:
        return clean

    # 2. Dynamic aliases
    dyn = get_dynamic_aliases()
    if clean in dyn:
        return str(dyn[clean]).strip()

    # 3. In-memory fast path
    if clean in PRIMARY_BSE_MAP:
        return PRIMARY_BSE_MAP[clean]

    # Supabase Stored Procedure
    scrip_from_db = resolve_scrip_from_supabase(clean)
    if scrip_from_db:
        return scrip_from_db

    # 4. Local master cache fallback (offline universe)
    cached = get_bse_scrips_cache()
    if cached:
        symbols = cached.get("symbols", {})
        names = cached.get("names", {})
        if clean in symbols:
            return symbols[clean]
        if clean in names:
            return names[clean]
        pattern = re.compile(rf"\b{re.escape(clean)}\b", re.IGNORECASE)
        for comp_name, code in names.items():
            if pattern.search(comp_name):
                return code

    # 5. Just-In-Time Gemini Grounded Search
    jit_code = resolve_scrip_via_gemini_jit(clean)
    if jit_code:
        return jit_code

    return None

def resolve_canonical_symbol(query: str) -> str:
    """Resolves an alias or scrip code to its canonical exchange ticker symbol (e.g. 'HCL' or '532281' -> 'HCLTECH')."""
    if not query:
        return ""
    clean = clean_ticker(query)
    if is_synthetic_test_symbol(clean):
        return clean
    if clean in NSE_ONLY_EQUITIES:
        return NSE_ONLY_EQUITIES[clean]
    scrip = resolve_bse_scrip_code(clean)
    if not scrip:
        return clean
    cached = get_bse_scrips_cache()
    if cached:
        symbols = cached.get("symbols", {})
        for sym, code in symbols.items():
            if str(code).strip() == str(scrip).strip():
                return sym
    return clean

def _get_cached_candidates() -> list:
    scrips_mtime = _SCRIPS_CACHE.get("mtime", 0)
    from core.db.scrip_aliases import cache_version, get_learned_aliases

    get_learned_aliases()  # refresh (TTL-cached) so a newly learned alias bumps the version
    alias_mtime = cache_version()
    if (
        _SUGGESTION_CANDIDATES["list"]
        and _SUGGESTION_CANDIDATES["scrips_mtime"] == scrips_mtime
        and _SUGGESTION_CANDIDATES["alias_mtime"] == alias_mtime
    ):
        return _SUGGESTION_CANDIDATES["list"]

    candidates = set(PRIMARY_BSE_MAP.keys())
    dyn = get_dynamic_aliases()
    if dyn:
        candidates.update(dyn.keys())

    cached = get_bse_scrips_cache()
    if cached:
        symbols = cached.get("symbols", {})
        names = cached.get("names", {})
        candidates.update(symbols.keys())
        candidates.update(names.keys())

    cand_list = list(candidates)
    _SUGGESTION_CANDIDATES["list"] = cand_list
    _SUGGESTION_CANDIDATES["scrips_mtime"] = _SCRIPS_CACHE.get("mtime", 0)
    _SUGGESTION_CANDIDATES["alias_mtime"] = alias_mtime
    return cand_list

def get_ticker_suggestions(query: str, n: int = 3, limit: Optional[int] = None) -> list:
    """Finds closest matching ticker symbols or company names using fuzzy string matching."""
    if not query:
        return []
    clean = clean_ticker(query)
    if is_synthetic_test_symbol(clean):
        return []
    if limit is not None:
        n = limit
    candidates = _get_cached_candidates()
    return difflib.get_close_matches(clean, candidates, n=n, cutoff=0.5)
