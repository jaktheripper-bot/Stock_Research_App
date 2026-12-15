"""RBI auction-result ingester (T-bills, G-Secs, State Development Loans).

Source: the Reserve Bank of India's public press releases. Releases are cited as text
(press release number, title, date); the pages are never framed, cached for display, or deep-linked,
in line with the RBI website disclaimer. Each release is fetched at most once (tracked in
`sovereign_ingest_log`), with an honest User-Agent and a pause between requests.

Fail-closed contract ("Pending over Potemkin"):
  * a parser returns nothing when ANY structural check fails (header changed, counts disagree,
    totals do not reconcile, yield out of range, date implausible);
  * nothing is ever substituted, interpolated across missing tenors, or defaulted;
  * the whole module is inert unless SOVEREIGN_LIVE_INGEST=1.
"""
from __future__ import annotations

import html
import logging
import os
import re
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

RSS_URL = "https://www.rbi.org.in/pressreleases_rss.xml"
RELEASE_URL = "https://www.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid={prid}"
USER_AGENT = "MoatnomicsMacroVerifier/1.0"
FETCH_TIMEOUT_SECONDS = 15
FETCH_PAUSE_SECONDS = 1.0
FIRST_RUN_LOOKBACK_PRIDS = 60
MAX_PRIDS_PER_RUN = 150

SOURCE_TBILL = "RBI_AUCTION_CUTOFF"
YIELD_RANGE = (2.0, 15.0)
GSEC_TENOR_YEARS = (2, 3, 5, 7, 10, 14, 20, 30, 40, 50)

CAT_TBILL = "TBILL_RESULT"
CAT_GSEC = "GSEC_CUTOFF"
CAT_SDL = "SDL_RESULT"
CAT_OTHER = "IGNORED"

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}


def ingest_enabled() -> bool:
    return os.environ.get("SOVEREIGN_LIVE_INGEST", "0") == "1"


# ---------------------------------------------------------------------------------------------
# Pure parsing (no network, no DB)
# ---------------------------------------------------------------------------------------------
def html_to_text(page: str) -> str:
    page = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()


def release_body(page_or_text: str) -> str:
    """Returns the release text from 'Date :' up to the archive navigation, or '' if absent."""
    text = html_to_text(page_or_text) if "<" in (page_or_text or "") else re.sub(r"\s+", " ", page_or_text or "")
    i = text.find("Date :")
    if i < 0:
        return ""
    j = text.find("All Months", i)
    return text[i:j if j > 0 else len(text)].strip()


def parse_release_date(body: str) -> Optional[date]:
    m = re.match(r"Date\s*:\s*([A-Z][a-z]{2}) (\d{1,2}), (\d{4})", body or "")
    if not m or m.group(1) not in _MONTHS:
        return None
    try:
        return date(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))
    except ValueError:
        return None


def parse_press_release_number(body: str) -> Optional[str]:
    m = re.search(r"Press Release:\s*(\d{4}-\d{4}/\d+)", body or "")
    return m.group(1) if m else None


def classify_release(body: str) -> str:
    rest = re.sub(r"^Date\s*:\s*[A-Z][a-z]{2} \d{1,2}, \d{4}\s*", "", body or "")
    if re.match(r"91-Day, 182-Day and 364-Day T-Bill Auction Result: Cut-off", rest):
        return CAT_TBILL
    if re.match(r"Government Stock - Auction Results: Cut-off", rest):
        return CAT_GSEC
    if re.match(r"Result of (?:Yield|Price)(?:/Price)?(?: Based)? Auction of State Government Securities", rest):
        return CAT_SDL
    return CAT_OTHER


def _plausible_date(d: Optional[date], today: date) -> bool:
    return bool(d) and 0 <= (today - d).days <= 400


def _yield_ok(y: float) -> bool:
    return YIELD_RANGE[0] <= y <= YIELD_RANGE[1]


def _cite(title: str, number: Optional[str], d: date) -> str:
    return f"RBI Press Release {number or 'n/a'}, {title}, {d.strftime('%d %b %Y')}"


def parse_tbill_result(body: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
    today = today or date.today()
    d = parse_release_date(body)
    if not _plausible_date(d, today) or classify_release(body) != CAT_TBILL:
        return []
    m_head = re.search(r"T-Bill\s+((?:\d+-Day\s*)+)I\.", body)
    if not m_head:
        return []
    days = re.findall(r"(\d+)-Day", m_head.group(1))
    if days != ["91", "182", "364"]:
        return []
    m_cut = re.search(r"Cut-off Price \(₹\) and Implicit Yield at Cut-Off Price\s+(.*?)\s+III\.", body)
    if not m_cut:
        return []
    pairs = re.findall(r"(\d+\.\d+)\s*\(YTM:\s*(\d+\.\d+)%\)", m_cut.group(1))
    if len(pairs) != 3:
        return []
    out = []
    for dd, (price, ytm) in zip(days, pairs):
        y = float(ytm)
        if not _yield_ok(y) or not (80.0 < float(price) <= 100.0):
            return []
        out.append({
            "tenor_label": f"{dd}D_TBILL", "instrument_type": "T_BILL",
            "maturity_years": round(int(dd) / 365.0, 4), "cut_off_yield": y,
            "auction_date": d.isoformat(), "source": SOURCE_TBILL,
            "security_name": f"{dd}-Day Treasury Bill",
            "source_ref": _cite("91-Day, 182-Day and 364-Day T-Bill Auction Result: Cut-off",
                                parse_press_release_number(body), d),
        })
    return out


def parse_gsec_cutoff(body: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Cut-off yields for dated G-Secs. Residual tenor is (maturity year - auction year) and is only
    accepted when it lands exactly on a canonical tenor, so a bond is never forced into a wrong bucket.
    Other instruments (green bonds, FRBs) are skipped, not guessed."""
    today = today or date.today()
    d = parse_release_date(body)
    if not _plausible_date(d, today) or classify_release(body) != CAT_GSEC:
        return []
    head, sep, tail = body.partition("I. Notified Amount")
    if not sep:
        return []
    secs = re.findall(r"(\d+\.\d+)%\s+(GS|GOI SGrB|GOI FRB|FRB)\s+(\d{4})", head)
    m_cut = re.search(r"Implicit Yield at cut-off\s+(.*?)\s+III\.", tail)
    if secs and m_cut:
        pairs = re.findall(r"(\d+\.\d+)/(\d+\.\d+)%", m_cut.group(1))
    else:
        # A first-time (new) issue has no coupon yet: RBI names it "New GS <year>" and reports a
        # yield-based "Cut off Yield" with no price. Accept it only when the header names nothing
        # but new GS issues and there is exactly one yield per issue.
        new_years = re.findall(r"\bNew\s+GS\s+(\d{4})\b", head)
        m_cut = re.search(r"Cut[- ]off Yield\s+(.*?)\s+III\.", tail)
        if not new_years or not m_cut or re.search(r"\d+\.\d+%", head):
            return []
        secs = [("New", "GS", y) for y in new_years]
        pairs = [(None, y) for y in re.findall(r"(\d+\.\d+)%", m_cut.group(1))]
    if not secs or len(pairs) != len(secs):
        return []
    out = []
    for (coupon, kind, year), (price, ytm) in zip(secs, pairs):
        y = float(ytm)
        if not _yield_ok(y):
            return []
        if kind != "GS":
            continue
        residual = int(year) - d.year
        if residual not in GSEC_TENOR_YEARS:
            logger.info("G-Sec %s GS %s residual %sy is not a canonical tenor; skipped.", coupon, year, residual)
            continue
        out.append({
            "tenor_label": f"{residual}Y_GSEC", "instrument_type": "G_SEC",
            "maturity_years": float(residual), "cut_off_yield": y,
            "auction_date": d.isoformat(), "source": SOURCE_TBILL,
            "security_name": f"New GS {year}" if coupon == "New" else f"{coupon}% GS {year}",
            "source_ref": _cite("Government Stock - Auction Results: Cut-off",
                                parse_press_release_number(body), d),
        })
    return out


_SDL_ENTRY = re.compile(
    r"(?P<amt>\d+(?:\.\d+)?)\s+(?P<acc>\d+(?:\.\d+)?|-)\s+"
    r"(?:(?P<price>\d+\.\d+)/(?P<py>\d+\.\d+)(?=\s)|(?P<yy>\d+\.\d+)\s+(?P<ten>\d{1,2})(?!\d)|-)"
    r"(?:\s+Re-issue of [^,]*?SGS\s+(?P<year>\d{4}), issued on [A-Za-z]+ \d+, \d{4})?"
)


def parse_sdl_result(body: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """One observation per state: the accepted line whose tenor is closest to 10 years. Fails closed
    unless the accepted amounts reconcile with the release's own total."""
    today = today or date.today()
    d = parse_release_date(body)
    if not _plausible_date(d, today) or classify_release(body) != CAT_SDL:
        return []
    m_start = re.search(r"Tenor \(Year\)\s+(.*?)\s+Total\s+([\d.]+)\s+([\d.]+)", body)
    if not m_start:
        return []
    table, total_acc = m_start.group(1), float(m_start.group(3))
    chunks = re.split(r"(?:(?<=\s)|^)(?=\d{1,2}\.\s+[A-Z][A-Za-z]+)", table)
    states: Dict[str, List[Dict[str, float]]] = {}
    summed = 0.0
    for chunk in chunks:
        m = re.match(r"(\d{1,2})\.\s+([A-Z][A-Za-z ]*?)\s*[*@$#]*\s+(?=\d)", chunk)
        if not m:
            continue
        name, rest = m.group(2).strip(), chunk[m.end():]
        for e in _SDL_ENTRY.finditer(rest):
            if e.group("acc") in (None, "-"):
                continue
            acc = float(e.group("acc"))
            if acc <= 0 or acc > float(e.group("amt")) + 1e-6:
                return []
            if e.group("py"):
                y = float(e.group("py"))
                if not e.group("year"):
                    return []
                tenor = int(e.group("year")) - d.year
            elif e.group("yy"):
                y, tenor = float(e.group("yy")), int(e.group("ten"))
            else:
                return []
            if not _yield_ok(y) or not 1 <= tenor <= 50:
                return []
            summed += acc
            states.setdefault(name, []).append({"yield": y, "tenor": float(tenor), "accepted": acc})
    if not states or abs(summed - total_acc) > 0.01:
        logger.warning("SDL result totals do not reconcile (parsed %.3f vs release %.3f); withheld.", summed, total_acc)
        return []
    cite = _cite("Result of Yield/Price Based Auction of State Government Securities",
                 parse_press_release_number(body), d)
    out = []
    for name, lines in states.items():
        best = sorted(lines, key=lambda x: (abs(x["tenor"] - 10.0), -x["accepted"], -x["tenor"]))[0]
        out.append({"state_name": name, "tenor_years": best["tenor"], "cut_off_yield": best["yield"],
                    "auction_date": d.isoformat(), "observed_date": d.isoformat(), "source": SOURCE_TBILL,
                    "source_ref": cite})
    return out


def parse_rss(xml: str) -> List[Dict[str, Any]]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml or "", flags=re.S):
        m = re.search(r"prid=(\d+)", item)
        t = re.search(r"<title><!\[CDATA\[(.*?)\]\]>|<title>(.*?)</title>", item, re.S)
        if m:
            out.append({"prid": int(m.group(1)), "title": (t.group(1) or t.group(2) or "").strip() if t else ""})
    return out


def interpolate_gsec_yield(tenor: float, points: List[Tuple[float, float, str]], observed: date,
                           max_age_days: int = 14) -> Optional[float]:
    """Linear interpolation between verified G-Sec points that bracket `tenor` and were observed within
    `max_age_days` of `observed`. Returns None (never extrapolates) when it cannot be done honestly."""
    fresh = []
    for mat, y, obs in points:
        try:
            od = date.fromisoformat(obs)
        except (TypeError, ValueError):
            continue
        if abs((observed - od).days) <= max_age_days:
            fresh.append((mat, y))
    fresh.sort()
    for (m0, y0), (m1, y1) in zip(fresh, fresh[1:]):
        if m0 <= tenor <= m1:
            return y0 if m1 == m0 else y0 + (y1 - y0) * (tenor - m0) / (m1 - m0)
    return None


# ---------------------------------------------------------------------------------------------
# Network + persistence orchestration
# ---------------------------------------------------------------------------------------------
def _get(url: str) -> Optional[str]:
    import certifi
    import requests

    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=FETCH_TIMEOUT_SECONDS,
                         verify=certifi.where(), allow_redirects=False)
    except Exception as exc:  # network failure: report, never substitute
        logger.warning("RBI fetch failed for %s: %s", url.split("?")[0], exc)
        return None
    if r.status_code != 200 or not r.text:
        logger.warning("RBI fetch %s returned HTTP %s", url.split("?")[0], r.status_code)
        return None
    return r.text


def _scanned_prids(cursor, placeholder: str, lo: int, hi: int) -> set:
    cursor.execute(f"SELECT prid FROM sovereign_ingest_log WHERE prid >= {placeholder} AND prid <= {placeholder}", (lo, hi))
    return {int(r[0]) for r in cursor.fetchall()}


def _log_prid(cursor, p: str, prid: int, category: str, status: str, observed: Optional[str], ref: Optional[str], is_pg: bool) -> None:
    now = "now()" if is_pg else "datetime('now')"
    cursor.execute(
        f"""INSERT INTO sovereign_ingest_log (prid, category, status, observed_date, source_ref, scanned_at)
            VALUES ({p},{p},{p},{p},{p},{now})
            ON CONFLICT (prid) DO UPDATE SET category = {'EXCLUDED' if is_pg else 'excluded'}.category,
                status = {'EXCLUDED' if is_pg else 'excluded'}.status,
                observed_date = {'EXCLUDED' if is_pg else 'excluded'}.observed_date,
                source_ref = {'EXCLUDED' if is_pg else 'excluded'}.source_ref,
                scanned_at = {now}""",
        (prid, category, status, observed, ref),
    )


def ingest_rbi_auctions(today: Optional[date] = None, fetch=_get, pause: float = FETCH_PAUSE_SECONDS) -> Dict[str, Any]:
    """Ingests any unseen T-bill / G-Sec / SDL auction results. Inert unless SOVEREIGN_LIVE_INGEST=1."""
    from core.db.connection import get_db_connection, get_placeholder, get_supabase_url, is_postgres_connection
    from core.db.sovereign import (
        get_sovereign_yield_curve,
        save_sdl_observation,
        save_verified_benchmark_observation,
    )

    summary: Dict[str, Any] = {"enabled": ingest_enabled(), "benchmarks": 0, "sdl": 0, "scanned": 0, "withheld": 0,
                               "rss_ok": False}
    if not summary["enabled"]:
        return summary
    today = today or datetime.now().date()

    xml = fetch(RSS_URL)
    rss = parse_rss(xml) if xml else []
    summary["rss_ok"] = bool(rss)
    if not rss:
        logger.warning("RBI press-release feed unavailable; no sovereign observations ingested this run.")
        return summary
    max_prid = max(i["prid"] for i in rss)

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    is_pg = bool(get_supabase_url()) or is_postgres_connection(conn)
    try:
        cursor.execute("SELECT MAX(prid) FROM sovereign_ingest_log")
        row = cursor.fetchone()
        watermark = int(row[0]) if row and row[0] is not None else max_prid - FIRST_RUN_LOOKBACK_PRIDS
        # Re-check the newest releases that were never logged as done (withheld or unreachable), so a
        # release that failed validation really is retried next run instead of falling behind the watermark.
        lo = max(min(watermark - 5, max_prid - FIRST_RUN_LOOKBACK_PRIDS), max_prid - MAX_PRIDS_PER_RUN)
        seen = _scanned_prids(cursor, p, lo, max_prid)
        todo = [x for x in range(lo, max_prid + 1) if x not in seen]
        pending_sdl: List[Dict[str, Any]] = []
        for prid in todo:
            page = fetch(RELEASE_URL.format(prid=prid))
            summary["scanned"] += 1
            if pause:
                time.sleep(pause)
            if page is None:
                continue  # not logged: retried next run
            body = release_body(page)
            category = classify_release(body) if body else CAT_OTHER
            rel_date = parse_release_date(body) if body else None
            obs: List[Dict[str, Any]] = []
            if category == CAT_TBILL:
                obs = parse_tbill_result(body, today)
            elif category == CAT_GSEC:
                obs = parse_gsec_cutoff(body, today)
            elif category == CAT_SDL:
                pending_sdl.append({"prid": prid, "body": body, "date": rel_date})
                continue
            if category in (CAT_TBILL, CAT_GSEC) and not obs:
                summary["withheld"] += 1
                logger.warning("RBI release %s (%s) failed validation; withheld, will retry next run.", prid, category)
                continue  # not logged as done
            written = sum(1 for o in obs if save_verified_benchmark_observation(o))
            summary["benchmarks"] += written
            _log_prid(cursor, p, prid, category, "INGESTED" if obs else "IGNORED",
                      rel_date.isoformat() if rel_date else None, obs[0]["source_ref"] if obs else None, is_pg)
            conn.commit()

        # SDLs last, so spreads use the G-Sec points ingested above in the same run.
        gsec_points = [
            (float(pt["maturity_years"]), float(pt["cut_off_yield"]), str(pt.get("auction_date") or ""))
            for pt in get_sovereign_yield_curve()
            if str(pt["tenor_label"]).endswith("_GSEC") and str(pt.get("source")) == SOURCE_TBILL
        ]
        for item in pending_sdl:
            rows = parse_sdl_result(item["body"], today)
            if not rows:
                summary["withheld"] += 1
                continue
            saved = 0
            for r in rows:
                g = interpolate_gsec_yield(r["tenor_years"], gsec_points, date.fromisoformat(r["observed_date"]))
                if g is None:
                    continue  # no honest benchmark to spread against: skip this state, never default
                r = dict(r, spread_over_gsec_bps=round((r["cut_off_yield"] - g) * 100, 1))
                if save_sdl_observation(r):
                    saved += 1
            summary["sdl"] += saved
            _log_prid(cursor, p, item["prid"], CAT_SDL, "INGESTED" if saved else "NO_SPREAD_BENCHMARK",
                      item["date"].isoformat() if item["date"] else None, rows[0]["source_ref"], is_pg)
            conn.commit()
    except Exception as exc:
        logger.error("RBI auction ingestion error: %s", exc)
        conn.rollback()
        summary["error"] = str(exc)
    finally:
        cursor.close()
        conn.close()
    logger.info("RBI auction ingestion: %s", summary)
    return summary
