"""Database connection, connection pooling, and schema migration engine."""

import logging
import os
import threading
from datetime import datetime, timezone, timedelta
from core.config import get_secret

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_iso() -> str:
    """Returns current timestamp formatted in ISO-8601 IST with explicit +05:30 offset."""
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S+05:30")
logger = logging.getLogger("equity_research.core.db.connection")

_DB_INITIALIZED = False
_INITIALIZED_DBS = set()
_DB_INIT_LOCK = threading.Lock()

_CACHED_SUPABASE_URL = None
_SUPABASE_URL_RESOLVED = False
_PG_AVAILABLE = None  # None = untested, True = alive, False = failed
_PG_LAST_FAIL = 0.0
_PG_FAIL_COOLDOWN = 60.0  # retry failed postgres after 60s cooldown


class AuthoritativeDatabaseUnavailable(RuntimeError):
    """Raised when PostgreSQL is configured or required in production, but unreachable."""
    pass


def is_hosted_production_runtime() -> bool:
    """Returns True when running in a hosted cloud environment where local SQLite fallback is forbidden."""
    return bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("FLY_APP_NAME")
        or os.environ.get("K_SERVICE")
        or os.environ.get("ENVIRONMENT", "").strip().lower() == "production"
        or os.environ.get("APP_ENV", "").strip().lower() == "production"
    )


def _is_unit_test_runtime() -> bool:
    """Detects active unittest/pytest runners or isolated audit test subprocesses (shared definition)."""
    from core.runtime import is_test_runtime

    return is_test_runtime()


_LOCAL_DSN_MARKERS = ("127.0.0.1", "localhost", "[::1]")
_PRODUCTION_DB_BLOCK_WARNED = False


def _remote_db_permitted(url: str | None, hosted_prod: bool) -> str | None:
    """Returns `url` only where this process may use a remote (production) database.

    A laptop holds the production DSN in `.env`, so without this guard any local command (a dev
    server, a script, a test file run directly) would connect to production and run migrations.
    Hosted services always may; local databases always may; anything else must opt in with
    `ALLOW_PRODUCTION_DB=1`, and otherwise falls back to local SQLite.
    """
    global _PRODUCTION_DB_BLOCK_WARNED
    if not url:
        return None
    if hosted_prod or any(marker in url for marker in _LOCAL_DSN_MARKERS):
        return url
    if os.environ.get("ALLOW_PRODUCTION_DB") == "1":
        return url
    if not _PRODUCTION_DB_BLOCK_WARNED:
        _PRODUCTION_DB_BLOCK_WARNED = True
        logger.warning(
            "A production database address is configured, but this is not a hosted service, so local "
            "SQLite is used instead. Set ALLOW_PRODUCTION_DB=1 for a command that must reach production."
        )
    return None


def get_configured_supabase_url() -> str | None:
    """Returns configured Supabase DB URL from secrets or environment, or None in unit tests, explicit
    local-only mode, or on a non-hosted machine that has not opted in with ALLOW_PRODUCTION_DB=1."""
    hosted_prod = is_hosted_production_runtime()
    if not hosted_prod and os.environ.get("FORCE_LOCAL_SQLITE") == "1":
        return None
    if "SUPABASE_DB_URL" in os.environ:
        explicit_url = os.environ["SUPABASE_DB_URL"].strip()
        if not explicit_url:
            return None
        if _is_unit_test_runtime() and os.environ.get("TEST_SUPABASE") != "1":
            if "127.0.0.1" in explicit_url or "localhost" in explicit_url:
                return explicit_url
            return None
        return _remote_db_permitted(explicit_url, hosted_prod)
    if _is_unit_test_runtime() and os.environ.get("TEST_SUPABASE") != "1":
        return None
    if not hosted_prod and os.environ.get("TESTING") == "1" and os.environ.get("TEST_SUPABASE") != "1":
        return None
    global _CACHED_SUPABASE_URL, _SUPABASE_URL_RESOLVED
    if not _SUPABASE_URL_RESOLVED:
        url = get_secret("SUPABASE_DB_URL")
        _CACHED_SUPABASE_URL = url
        _SUPABASE_URL_RESOLVED = True
    return _remote_db_permitted(_CACHED_SUPABASE_URL, hosted_prod)

def is_postgres_active() -> bool:
    """Returns True if PostgreSQL is configured and active, False if fallen back to SQLite."""
    global _PG_AVAILABLE, _PG_LAST_FAIL
    raw_url = get_configured_supabase_url()
    if not raw_url:
        return False
    if _PG_AVAILABLE is False:
        import time
        if time.time() - _PG_LAST_FAIL < _PG_FAIL_COOLDOWN:
            return False
        _PG_AVAILABLE = None  # Cooldown passed, allow retry
    return True

def get_supabase_url() -> str | None:
    """Returns active Supabase DB URL if PostgreSQL is reachable, None if running on SQLite fallback."""
    raw_url = get_configured_supabase_url()
    if not raw_url or not is_postgres_active():
        return None
    return raw_url

def get_placeholder() -> str:
    """Returns '%s' for PostgreSQL/Supabase or '?' for SQLite."""
    return "%s" if get_supabase_url() else "?"

def is_postgres_connection(conn) -> bool:
    """Returns True if the connection is an active PostgreSQL connection, False for SQLite."""
    if conn is None:
        return False
    try:
        import sqlite3
        if isinstance(conn, sqlite3.Connection):
            return False
    except Exception as e:
        logger.debug(f"Direct connection check note: {e}")
    if hasattr(conn, "_conn"):
        try:
            import sqlite3
            if isinstance(conn._conn, sqlite3.Connection):
                return False
        except Exception as e:
            logger.debug(f"Inner connection check note: {e}")
    # Must have cursor that supports mogrify (psycopg2 specific)
    try:
        cur = conn.cursor()
        has_pg = hasattr(cur, "mogrify")
        try:
            cur.close()
        except Exception as e:
            logger.debug(f"Mogrify check cleanup note: {e}")
        return has_pg
    except Exception as e:
        logger.debug("Failed mogrify check on connection: %s", e)
        return False

def _normalize_pg_dsn(dsn: str) -> str:
    """Ensures sslmode=require for cloud Postgres hosts if not specified."""
    if not dsn or not isinstance(dsn, str):
        return dsn
    dsn = dsn.strip()
    cloud_hosts = ("supabase.co", "supabase.com", "neon.tech", "render.com", "aws.com")
    if any(h in dsn for h in cloud_hosts) and "sslmode=" not in dsn:
        sep = "&" if "?" in dsn else "?"
        dsn = f"{dsn}{sep}sslmode=require"
    return dsn

import re

_SQL_SINGLE_QUOTE_RE = re.compile(r"'(?:''|[^'])*'")


def _escape_pg_literal_percents(query: str) -> str:
    """Escapes standalone literal '%' as '%%' inside single-quoted SQL literals for psycopg2 parameterized queries."""
    if not isinstance(query, str) or "%" not in query or "'" not in query:
        return query
    return _SQL_SINGLE_QUOTE_RE.sub(
        lambda m: re.sub(r"(?<!%)%(?!%)", "%%", m.group(0)),
        query,
    )


class _SafePgCursorProxy:
    """Wraps a psycopg2 cursor so empty param tuples do not trigger mogrify and literal '%' inside SQL quotes are escaped."""
    def __init__(self, cur):
        self._cur = cur

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def execute(self, query, vars=None):
        if vars is not None and len(vars) == 0:
            return self._cur.execute(query)
        if vars is not None and isinstance(query, str):
            query = _escape_pg_literal_percents(query)
        return self._cur.execute(query, vars)

    def __iter__(self):
        return iter(self._cur)

    def __enter__(self):
        self._cur.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._cur.__exit__(exc_type, exc_val, exc_tb)


class _PooledConnectionProxy:
    """Proxy wrapper around a psycopg2 connection checked out from ThreadedConnectionPool.
    Calling .close() returns the connection to the pool rather than terminating the TCP/SSL socket."""
    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn
        self._returned = False

    def cursor(self, *args, **kwargs):
        return _SafePgCursorProxy(self._conn.cursor(*args, **kwargs))

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        if not self._returned:
            self._returned = True
            is_healthy = True
            try:
                if not self._conn.closed:
                    self._conn.rollback()
            except Exception as e:
                logger.debug(f"Connection proxy rollback notice: {e}")
                is_healthy = False
            try:
                if self._pool is not None:
                    # Guard: only return to pool if this socket actually belongs to the pool
                    pool_conns = set(getattr(self._pool, "_pool", ()) or ()) | set(
                        getattr(self._pool, "_used", {}).values() if hasattr(self._pool, "_used") else ()
                    )
                    if pool_conns and self._conn not in pool_conns:
                        self._conn.close()
                    elif not is_healthy or self._conn.closed != 0:
                        _CONN_LAST_OK.pop(id(self._conn), None)
                        _CONN_TZ_SET.discard(id(self._conn))
                        self._pool.putconn(self._conn, close=True)
                    else:
                        import time
                        _CONN_LAST_OK[id(self._conn)] = time.monotonic()
                        self._pool.putconn(self._conn)
                else:
                    self._conn.close()
            except Exception as e:
                logger.debug(f"Connection pool return notice: {e}")
                try:
                    self._conn.close()
                except Exception as close_err:
                    logger.debug(f"Connection direct close notice: {close_err}")

    def __del__(self):
        """Guarantees connection is returned to pool without deadlocking non-reentrant pool locks during GC."""
        try:
            if not self._returned:
                logger.warning("Unclosed pooled connection collected by GC; auto-releasing back to ThreadedConnectionPool.")
                pool_lock = getattr(self._pool, "_lock", None) if self._pool is not None else None
                if pool_lock is not None and pool_lock.locked():
                    threading.Thread(target=self.close, daemon=True).start()
                else:
                    self.close()
        except Exception as gc_err:
            logger.debug(f"Connection GC finalizer notice: {gc_err}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

from contextlib import contextmanager
import atexit


def _is_web_server_runtime() -> bool:
    """Returns True when running inside an ASGI/WSGI web server process rather than a CLI worker."""
    if os.environ.get("WEB_SERVER_RUNTIME") == "1":
        return True
    import sys
    argv_joined = " ".join(sys.argv).lower()
    return any(srv in argv_joined for srv in ("uvicorn", "gunicorn", "hypercorn"))


_DEFAULT_POOL_MIN = "1"
_DEFAULT_POOL_MAX = "8"

DB_POOL_MIN = int(os.environ.get("DB_POOL_MIN", _DEFAULT_POOL_MIN))
DB_POOL_MAX = max(DB_POOL_MIN, int(os.environ.get("DB_POOL_MAX", _DEFAULT_POOL_MAX)))

_PG_POOLS = {}
_PG_POOL_LOCK = threading.Lock()
_CONN_LAST_OK = {}
_CONN_TZ_SET = set()
_CONN_FRESH_PROBE_TTL_SECONDS = 10.0


def _is_transaction_pooler_conn(conn) -> bool:
    """Detects Supavisor transaction-mode port (:6543) where session state resets across commits."""
    dsn_str = str(getattr(conn, "dsn", "") or "")
    return "port=6543" in dsn_str or ":6543" in dsn_str


def _ensure_pg_ist_timezone(conn) -> None:
    """Sets PostgreSQL session timezone to Asia/Kolkata so NOW()/CURRENT_TIMESTAMP use IST.
    Caches per socket on session ports (:5432), and re-applies on every checkout for transaction poolers (:6543)."""
    cid = id(conn)
    is_tx_pooler = _is_transaction_pooler_conn(conn)
    if not is_tx_pooler and cid in _CONN_TZ_SET:
        return
    with conn.cursor() as cur:
        cur.execute("SET TIME ZONE 'Asia/Kolkata';")
    conn.commit()
    if not is_tx_pooler:
        _CONN_TZ_SET.add(cid)


def close_all_pg_pools() -> None:
    """Cleanly closes all pooled PostgreSQL connections on process teardown to prevent EMAXCONNSESSION leaks."""
    with _PG_POOL_LOCK:
        pools = list(_PG_POOLS.values())
        _PG_POOLS.clear()
        _CONN_LAST_OK.clear()
        _CONN_TZ_SET.clear()
    for pool in pools:
        try:
            pool.closeall()
        except Exception as close_err:
            logger.debug(f"Pool teardown notice: {close_err}")


atexit.register(close_all_pg_pools)

def _get_pg_pool(dsn: str):
    """Thread-safe singleton ThreadedConnectionPool without Streamlit runtime dependency."""
    global _PG_POOLS
    if dsn not in _PG_POOLS:
        with _PG_POOL_LOCK:
            if dsn not in _PG_POOLS:
                import psycopg2.pool
                # Enable TCP keepalive to improve connection reliability
                _PG_POOLS[dsn] = psycopg2.pool.ThreadedConnectionPool(
                    minconn=DB_POOL_MIN,
                    maxconn=DB_POOL_MAX,
                    dsn=dsn,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=5,
                    connect_timeout=10,
                )
    return _PG_POOLS[dsn]

def _acquire_connection_from_pool(pool):
    import time
    for attempt in range(5):
        conn = None
        try:
            conn = pool.getconn()
            if conn.closed != 0:
                _CONN_LAST_OK.pop(id(conn), None)
                _CONN_TZ_SET.discard(id(conn))
                try:
                    pool.putconn(conn, close=True)
                except Exception as e:
                    logger.debug(f"Stale connection return notice: {e}")
                continue
            now_mono = time.monotonic()
            last_ok = _CONN_LAST_OK.get(id(conn), 0.0)
            if (now_mono - last_ok) >= _CONN_FRESH_PROBE_TTL_SECONDS:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
                try:
                    conn.rollback()
                except Exception as rb_err:
                    logger.debug(f"Connection pool post-probe rollback notice: {rb_err}")
                _ensure_pg_ist_timezone(conn)
                _CONN_LAST_OK[id(conn)] = now_mono
            elif id(conn) not in _CONN_TZ_SET:
                _ensure_pg_ist_timezone(conn)
            return conn
        except Exception:
            if conn:
                _CONN_LAST_OK.pop(id(conn), None)
                _CONN_TZ_SET.discard(id(conn))
                try:
                    pool.putconn(conn, close=True)
                except Exception as e:
                    logger.debug(f"Connection pool retry putconn notice: {e}")
    import psycopg2
    supabase_url = get_configured_supabase_url()
    direct = psycopg2.connect(_normalize_pg_dsn(supabase_url), connect_timeout=10)
    try:
        _ensure_pg_ist_timezone(direct)
    except Exception as tz_err:
        logger.debug(f"Direct PG timezone init notice: {tz_err}")
    return direct

def get_db_path() -> str:
    """Returns the SQLite database path based on environment."""
    if os.environ.get("TESTING") == "1":
        return os.environ.get("TEST_DB_PATH", "test_reports.db")
    if os.environ.get("DB_PATH"):
        return os.environ["DB_PATH"]
    if _is_unit_test_runtime():
        return os.environ.get("TEST_DB_PATH", "test_reports.db")
    return "reports.db"

DB_NAME = "reports.db"

def _get_raw_connection():
    """Returns an unwrapped direct PostgreSQL or SQLite connection.
    Fails closed (raises AuthoritativeDatabaseUnavailable) if PostgreSQL is required or configured
    and cannot be reached, preventing split-brain writes to container-local SQLite.
    """
    global _PG_AVAILABLE, _PG_LAST_FAIL
    raw_url = get_configured_supabase_url()
    pg_required = is_hosted_production_runtime() or bool(raw_url)

    if pg_required and not raw_url:
        raise AuthoritativeDatabaseUnavailable(
            "Production environment requires SUPABASE_DB_URL, but no PostgreSQL DSN is configured."
        )

    can_try_pg = bool(raw_url)
    if _PG_AVAILABLE is False:
        import time
        if time.time() - _PG_LAST_FAIL < _PG_FAIL_COOLDOWN:
            if pg_required:
                raise AuthoritativeDatabaseUnavailable(
                    "Primary PostgreSQL database is in failure cooldown. Refusing local SQLite fallback."
                )
            can_try_pg = False
        else:
            _PG_AVAILABLE = None  # Cooldown passed; retry PG

    if can_try_pg:
        norm_url = _normalize_pg_dsn(raw_url)
        try:
            pool = _get_pg_pool(norm_url)
            raw_conn = _acquire_connection_from_pool(pool)
            _PG_AVAILABLE = True
            pool_conns = set(getattr(pool, "_pool", ()) or ()) | set(
                getattr(pool, "_used", {}).values() if hasattr(pool, "_used") else ()
            )
            bound_pool = None if (pool_conns and raw_conn not in pool_conns) else pool
            return _PooledConnectionProxy(bound_pool, raw_conn)
        except Exception as e:
            logger.warning(f"Pooled PostgreSQL connection failed: {e}. Attempting direct fallback...")
            try:
                import psycopg2
                direct_conn = psycopg2.connect(norm_url, connect_timeout=10)
                try:
                    _ensure_pg_ist_timezone(direct_conn)
                except Exception as tz_err:
                    logger.debug(f"Direct PG fallback timezone init notice: {tz_err}")
                _PG_AVAILABLE = True
                return _PooledConnectionProxy(None, direct_conn)
            except Exception as direct_err:
                import time
                _PG_AVAILABLE = False
                _PG_LAST_FAIL = time.time()
                logger.error(
                    "Direct PostgreSQL connection failed: %s. Failing closed (SQLite fallback disabled when PG is configured).",
                    direct_err,
                )
                raise AuthoritativeDatabaseUnavailable(
                    "Primary PostgreSQL database is temporarily unreachable."
                ) from direct_err

    import sqlite3
    db_path = get_db_path()
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
    except Exception as e:
        logger.debug(f"SQLite PRAGMA configuration notice: {e}")
    return conn

@contextmanager
def get_db_context():
    """Context manager ensuring safe acquisition and pool return inside a finally block."""
    conn = get_db_connection()
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception as e:
            logger.debug(f"Failed closing connection in get_db_context: {e}")

def get_db_connection():
    """Returns a pooled PostgreSQL connection or local/test SQLite connection."""
    raw_url = get_configured_supabase_url()
    pg_required = is_hosted_production_runtime() or bool(raw_url)
    target_key = "postgres" if pg_required else get_db_path()

    if target_key not in _INITIALIZED_DBS:
        init_db()

    return _get_raw_connection()

# Alias for standard DB connection access
get_connection = get_db_connection


def init_db(force: bool = False):
    """Initializes tables and executes incremental schema migrations (v001 - v043)."""
    global _DB_INITIALIZED, _INITIALIZED_DBS

    raw_url = get_configured_supabase_url()
    pg_required = is_hosted_production_runtime() or bool(raw_url)
    target_key = "postgres" if pg_required else get_db_path()

    if (target_key in _INITIALIZED_DBS) and not force:
        return

    with _DB_INIT_LOCK:
        if (target_key in _INITIALIZED_DBS) and not force:
            return

        conn = _get_raw_connection()
        cursor = None
        try:
            is_pg = is_postgres_connection(conn)
            supabase_url = get_configured_supabase_url() if is_pg else None
            cursor = conn.cursor()

            # Schema Migration Engine: Ensure migrations table exists
            if supabase_url:
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    );
                ''')
            else:
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    );
                ''')
            conn.commit()

            cursor.execute("SELECT version FROM schema_migrations;")
            applied = {row[0] for row in cursor.fetchall()}

            # Migration v001: Core schema
            if "v001_core_schema" not in applied:
                logger.info("Applying schema migration: v001_core_schema...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS reports (
                            ticker TEXT PRIMARY KEY,
                            short_name TEXT,
                            report_text TEXT,
                            timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            baseline_price NUMERIC,
                            baseline_pe TEXT,
                            baseline_mcap NUMERIC,
                            latest_announcement TEXT
                        );
                    ''')
                    for col, col_type in [("baseline_price", "NUMERIC"), ("baseline_pe", "TEXT"), ("baseline_mcap", "NUMERIC"), ("latest_announcement", "TEXT")]:
                        cursor.execute(f"ALTER TABLE reports ADD COLUMN IF NOT EXISTS {col} {col_type};")

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS report_revisions (
                            id SERIAL PRIMARY KEY,
                            ticker TEXT NOT NULL,
                            short_name TEXT,
                            report_text TEXT NOT NULL,
                            timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            baseline_price NUMERIC,
                            baseline_pe TEXT,
                            baseline_mcap NUMERIC,
                            latest_announcement TEXT,
                            revision_trigger TEXT
                        );
                    ''')
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS watchlist (
                            id SERIAL PRIMARY KEY,
                            ticker TEXT UNIQUE NOT NULL,
                            short_name TEXT,
                            scrip_code TEXT,
                            added_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            alert_material BOOLEAN DEFAULT TRUE,
                            alert_fundamental BOOLEAN DEFAULT TRUE,
                            alert_valuation BOOLEAN DEFAULT TRUE,
                            digest_mode TEXT DEFAULT 'instant',
                            last_scanned_price NUMERIC,
                            last_scanned_announcement TEXT,
                            last_scanned_at TIMESTAMPTZ
                        );
                    ''')
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS alert_events (
                            id SERIAL PRIMARY KEY,
                            ticker TEXT NOT NULL,
                            category TEXT NOT NULL,
                            severity TEXT DEFAULT 'medium',
                            title TEXT NOT NULL,
                            details TEXT,
                            timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            is_read BOOLEAN DEFAULT FALSE,
                            source TEXT DEFAULT 'BSE Polling Engine'
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_alert_events_ticker ON alert_events (ticker, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_alert_events_unread ON alert_events (is_read, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_report_revisions_ticker ON report_revisions (ticker);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v001_core_schema') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS reports (
                            ticker TEXT PRIMARY KEY,
                            short_name TEXT,
                            report_text TEXT,
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                            baseline_price REAL,
                            baseline_pe TEXT,
                            baseline_mcap REAL,
                            latest_announcement TEXT
                        );
                    ''')
                    cursor.execute("PRAGMA table_info(reports);")
                    existing_cols = [c[1] for c in cursor.fetchall()]
                    for col, col_type in [("baseline_price", "REAL"), ("baseline_pe", "TEXT"), ("baseline_mcap", "REAL"), ("latest_announcement", "TEXT")]:
                        if col not in existing_cols:
                            try:
                                cursor.execute(f"ALTER TABLE reports ADD COLUMN {col} {col_type};")
                            except Exception as e:
                                logger.debug(f"Column '{col}' migration notice: {e}")

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS report_revisions (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticker TEXT NOT NULL,
                            short_name TEXT,
                            report_text TEXT NOT NULL,
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                            baseline_price REAL,
                            baseline_pe TEXT,
                            baseline_mcap REAL,
                            latest_announcement TEXT,
                            revision_trigger TEXT
                        );
                    ''')
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS watchlist (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticker TEXT UNIQUE NOT NULL,
                            short_name TEXT,
                            scrip_code TEXT,
                            added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            alert_material INTEGER DEFAULT 1,
                            alert_fundamental INTEGER DEFAULT 1,
                            alert_valuation INTEGER DEFAULT 1,
                            digest_mode TEXT DEFAULT 'instant',
                            last_scanned_price REAL,
                            last_scanned_announcement TEXT,
                            last_scanned_at DATETIME
                        );
                    ''')
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS alert_events (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticker TEXT NOT NULL,
                            category TEXT NOT NULL,
                            severity TEXT DEFAULT 'medium',
                            title TEXT NOT NULL,
                            details TEXT,
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                            is_read INTEGER DEFAULT 0,
                            source TEXT DEFAULT 'BSE Polling Engine'
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_alert_events_ticker ON alert_events (ticker, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_alert_events_unread ON alert_events (is_read, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_report_revisions_ticker ON report_revisions (ticker);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v001_core_schema\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v002: SEBI Compliance & Retention Audit Trail
            if "v002_compliance_audit_log" not in applied:
                logger.info("Applying schema migration: v002_compliance_audit_log...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS compliance_audit_log (
                            id SERIAL PRIMARY KEY,
                            ticker TEXT NOT NULL,
                            disclaimer_version TEXT NOT NULL,
                            disclaimer_hash TEXT NOT NULL,
                            timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_compliance_audit_ticker ON compliance_audit_log (ticker, timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v002_compliance_audit_log') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS compliance_audit_log (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticker TEXT NOT NULL,
                            disclaimer_version TEXT NOT NULL,
                            disclaimer_hash TEXT NOT NULL,
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_compliance_audit_ticker ON compliance_audit_log (ticker, timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v002_compliance_audit_log\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v003: Backend Site Usage Measurements & Telemetry Analytics
            if "v003_site_usage_analytics" not in applied:
                logger.info("Applying schema migration: v003_site_usage_analytics...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS site_usage_events (
                            id SERIAL PRIMARY KEY,
                            event_type VARCHAR(50) NOT NULL,
                            ticker VARCHAR(20),
                            latency_ms REAL DEFAULT 0.0,
                            cost_saved_usd REAL DEFAULT 0.0,
                            details TEXT,
                            timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_event_type ON site_usage_events (event_type, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_ticker ON site_usage_events (ticker, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_timestamp ON site_usage_events (timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v003_site_usage_analytics') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS site_usage_events (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            event_type TEXT NOT NULL,
                            ticker TEXT,
                            latency_ms REAL DEFAULT 0.0,
                            cost_saved_usd REAL DEFAULT 0.0,
                            details TEXT,
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_event_type ON site_usage_events (event_type, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_ticker ON site_usage_events (ticker, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_timestamp ON site_usage_events (timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v003_site_usage_analytics\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v004: Traffic Attribution, Visitor Demographics & Session Tracking
            if "v004_traffic_attribution_and_session_tracking" not in applied:
                logger.info("Applying schema migration: v004_traffic_attribution_and_session_tracking...")
                if supabase_url:
                    cursor.execute('''
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS session_id VARCHAR(64);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS traffic_source VARCHAR(100);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS referrer TEXT;
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS country VARCHAR(20);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS device_type VARCHAR(30);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS browser VARCHAR(50);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS os VARCHAR(50);
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_session ON site_usage_events (session_id, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_source ON site_usage_events (traffic_source, timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v004_traffic_attribution_and_session_tracking') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute("PRAGMA table_info(site_usage_events);")
                    existing_cols = [c[1] for c in cursor.fetchall()]
                    for col, col_type in [
                        ("session_id", "TEXT"),
                        ("traffic_source", "TEXT"),
                        ("referrer", "TEXT"),
                        ("country", "TEXT"),
                        ("device_type", "TEXT"),
                        ("browser", "TEXT"),
                        ("os", "TEXT")
                    ]:
                        if col not in existing_cols:
                            try:
                                cursor.execute(f"ALTER TABLE site_usage_events ADD COLUMN {col} {col_type};")
                            except Exception as e:
                                logger.debug(f"Column '{col}' migration notice: {e}")
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_session ON site_usage_events (session_id, timestamp DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_site_usage_source ON site_usage_events (traffic_source, timestamp DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v004_traffic_attribution_and_session_tracking\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v005: System Settings & Dynamic Configuration
            if "v005_system_settings" not in applied:
                logger.info("Applying schema migration: v005_system_settings...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS system_settings (
                            key VARCHAR(64) PRIMARY KEY,
                            value TEXT NOT NULL,
                            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v005_system_settings') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS system_settings (
                            key TEXT PRIMARY KEY,
                            value TEXT NOT NULL,
                            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v005_system_settings\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v006: Visual Source Attribution & Footnote Citations Engine
            if "v006_report_citations" not in applied:
                logger.info("Applying schema migration: v006_report_citations...")
                if supabase_url:
                    cursor.execute("ALTER TABLE reports ADD COLUMN IF NOT EXISTS citations_json TEXT;")
                    cursor.execute("ALTER TABLE report_revisions ADD COLUMN IF NOT EXISTS citations_json TEXT;")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v006_report_citations') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute("PRAGMA table_info(reports);")
                    existing_rep_cols = [c[1] for c in cursor.fetchall()]
                    if "citations_json" not in existing_rep_cols:
                        try:
                            cursor.execute("ALTER TABLE reports ADD COLUMN citations_json TEXT;")
                        except Exception as e:
                            logger.debug("Migration v006 reports column citations_json notice: %s", e)
                    cursor.execute("PRAGMA table_info(report_revisions);")
                    existing_rev_cols = [c[1] for c in cursor.fetchall()]
                    if "citations_json" not in existing_rev_cols:
                        try:
                            cursor.execute("ALTER TABLE report_revisions ADD COLUMN citations_json TEXT;")
                        except Exception as e:
                            logger.debug("Migration v006 report_revisions column citations_json notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v006_report_citations\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v007: User Accounts, Credits, Transactions & Usage Ledger
            if "v007_user_accounts_and_credits" not in applied:
                logger.info("Applying schema migration: v007_user_accounts_and_credits...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS user_accounts (
                            id TEXT PRIMARY KEY,
                            email TEXT UNIQUE NOT NULL,
                            full_name TEXT,
                            avatar_url TEXT,
                            credits_balance NUMERIC DEFAULT 2.0,
                            subscription_tier TEXT DEFAULT 'free',
                            subscription_expires_at TIMESTAMPTZ,
                            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            last_login_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_user_accounts_email ON user_accounts (email);')

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS credit_transactions (
                            id TEXT PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            amount_inr NUMERIC NOT NULL,
                            credits_added NUMERIC NOT NULL,
                            payment_gateway TEXT DEFAULT 'razorpay',
                            gateway_order_id TEXT,
                            gateway_payment_id TEXT,
                            status TEXT DEFAULT 'success',
                            pack_type TEXT NOT NULL,
                            invoice_number TEXT,
                            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_transactions_user ON credit_transactions (user_id, created_at DESC);')
                    cursor.execute('''
                        CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                        ON credit_transactions(gateway_payment_id)
                        WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';
                    ''')

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS credit_usage_ledger (
                            id SERIAL PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            action_type TEXT NOT NULL,
                            credits_consumed NUMERIC NOT NULL,
                            balance_after NUMERIC NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_usage_user ON credit_usage_ledger (user_id, created_at DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_usage_ticker ON credit_usage_ledger (ticker, created_at DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v007_user_accounts_and_credits') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS user_accounts (
                            id TEXT PRIMARY KEY,
                            email TEXT UNIQUE NOT NULL,
                            full_name TEXT,
                            avatar_url TEXT,
                            credits_balance REAL DEFAULT 2.0,
                            subscription_tier TEXT DEFAULT 'free',
                            subscription_expires_at DATETIME,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            last_login_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_user_accounts_email ON user_accounts (email);')

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS credit_transactions (
                            id TEXT PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            amount_inr REAL NOT NULL,
                            credits_added REAL NOT NULL,
                            payment_gateway TEXT DEFAULT 'razorpay',
                            gateway_order_id TEXT,
                            gateway_payment_id TEXT,
                            status TEXT DEFAULT 'success',
                            pack_type TEXT NOT NULL,
                            invoice_number TEXT,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_transactions_user ON credit_transactions (user_id, created_at DESC);')
                    cursor.execute('''
                        CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                        ON credit_transactions(gateway_payment_id)
                        WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';
                    ''')

                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS credit_usage_ledger (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            action_type TEXT NOT NULL,
                            credits_consumed REAL NOT NULL,
                            balance_after REAL NOT NULL,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_usage_user ON credit_usage_ledger (user_id, created_at DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_credit_usage_ticker ON credit_usage_ledger (ticker, created_at DESC);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v007_user_accounts_and_credits\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v008: Morning Discovery Reel & Under-the-Radar Cohort
            if "v008_discovery_reel" not in applied:
                logger.info("Applying schema migration: v008_discovery_reel...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS discovery_reel (
                            id SERIAL PRIMARY KEY,
                            edition_date DATE NOT NULL,
                            ticker TEXT NOT NULL,
                            company_name TEXT NOT NULL,
                            sector TEXT NOT NULL,
                            market_cap_tier TEXT DEFAULT 'Small-Cap',
                            current_price NUMERIC,
                            pe_ratio TEXT,
                            roce_pct NUMERIC,
                            debt_to_equity NUMERIC,
                            sales_growth_3y NUMERIC,
                            ria_thesis TEXT NOT NULL,
                            catalyst_headline TEXT,
                            key_metrics_json TEXT,
                            is_active BOOLEAN DEFAULT TRUE,
                            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_discovery_reel_edition ON discovery_reel (edition_date, is_active);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_discovery_reel_ticker ON discovery_reel (ticker);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v008_discovery_reel') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS discovery_reel (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            edition_date TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            company_name TEXT NOT NULL,
                            sector TEXT NOT NULL,
                            market_cap_tier TEXT DEFAULT 'Small-Cap',
                            current_price REAL,
                            pe_ratio TEXT,
                            roce_pct REAL,
                            debt_to_equity REAL,
                            sales_growth_3y REAL,
                            ria_thesis TEXT NOT NULL,
                            catalyst_headline TEXT,
                            key_metrics_json TEXT,
                            is_active INTEGER DEFAULT 1,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_discovery_reel_edition ON discovery_reel (edition_date, is_active);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_discovery_reel_ticker ON discovery_reel (ticker);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v008_discovery_reel\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v009: Support Tickets, User Grievances & Redressal Ledger
            if "v009_support_tickets_and_feedback" not in applied:
                logger.info("Applying schema migration: v009_support_tickets_and_feedback...")
                if supabase_url:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS support_tickets (
                            id SERIAL PRIMARY KEY,
                            ticket_id TEXT UNIQUE NOT NULL,
                            user_email TEXT NOT NULL,
                            user_name TEXT,
                            category TEXT NOT NULL DEFAULT 'general',
                            subject TEXT NOT NULL,
                            message TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'open',
                            admin_notes TEXT,
                            source TEXT DEFAULT 'web_contact',
                            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets (status, created_at DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_support_tickets_email ON support_tickets (user_email);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v009_support_tickets_and_feedback') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute('''
                        CREATE TABLE IF NOT EXISTS support_tickets (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticket_id TEXT UNIQUE NOT NULL,
                            user_email TEXT NOT NULL,
                            user_name TEXT,
                            category TEXT NOT NULL DEFAULT 'general',
                            subject TEXT NOT NULL,
                            message TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'open',
                            admin_notes TEXT,
                            source TEXT DEFAULT 'web_contact',
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                        );
                    ''')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets (status, created_at DESC);')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_support_tickets_email ON support_tickets (user_email);')
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v009_support_tickets_and_feedback\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v010: User Usage Attribution & Billables Audit Ledger
            if "v010_user_usage_and_billables_audit" not in applied:
                logger.info("Applying schema migration: v010_user_usage_and_billables_audit...")
                if supabase_url:
                    cursor.execute('''
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS user_id VARCHAR(64);
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS user_email VARCHAR(255);
                        CREATE INDEX IF NOT EXISTS idx_site_usage_user ON site_usage_events (user_id, timestamp DESC);
                        CREATE INDEX IF NOT EXISTS idx_site_usage_email ON site_usage_events (user_email, timestamp DESC);

                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS customer_email TEXT;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS customer_name TEXT;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS base_amount_inr NUMERIC DEFAULT 0.0;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS tax_gst_inr NUMERIC DEFAULT 0.0;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS sac_code TEXT DEFAULT '998314';
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS refund_amount_inr NUMERIC DEFAULT 0.0;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS refund_reason TEXT;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS gateway_refund_id TEXT;
                        ALTER TABLE credit_transactions ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ;
                        CREATE INDEX IF NOT EXISTS idx_credit_transactions_status ON credit_transactions (status, created_at DESC);
                        CREATE INDEX IF NOT EXISTS idx_credit_transactions_invoice ON credit_transactions (invoice_number);
                        INSERT INTO schema_migrations (version) VALUES ('v010_user_usage_and_billables_audit') ON CONFLICT DO NOTHING;
                    ''')
                else:
                    # SQLite alter table columns wrapped safely
                    for col_def in [
                        ("site_usage_events", "user_id TEXT"),
                        ("site_usage_events", "user_email TEXT"),
                        ("credit_transactions", "customer_email TEXT"),
                        ("credit_transactions", "customer_name TEXT"),
                        ("credit_transactions", "base_amount_inr REAL DEFAULT 0.0"),
                        ("credit_transactions", "tax_gst_inr REAL DEFAULT 0.0"),
                        ("credit_transactions", "sac_code TEXT DEFAULT '998314'"),
                        ("credit_transactions", "refund_amount_inr REAL DEFAULT 0.0"),
                        ("credit_transactions", "refund_reason TEXT"),
                        ("credit_transactions", "gateway_refund_id TEXT"),
                        ("credit_transactions", "refunded_at DATETIME"),
                    ]:
                        try:
                            cursor.execute(f"ALTER TABLE {col_def[0]} ADD COLUMN {col_def[1]};")
                        except Exception as e:
                            logger.debug("Migration v010 add column notice for %s: %s", col_def[1], e)
                    try:
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_site_usage_user ON site_usage_events (user_id, timestamp DESC);")
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_site_usage_email ON site_usage_events (user_email, timestamp DESC);")
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_credit_transactions_status ON credit_transactions (status, created_at DESC);")
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_credit_transactions_invoice ON credit_transactions (invoice_number);")
                    except Exception as e:
                        logger.debug("Migration v010 index creation notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v010_user_usage_and_billables_audit\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v011: MSME Firms table
            if "v011_msme_firms" not in applied:
                logger.info("Applying schema migration: v011_msme_firms...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS msme_firms (
                            uin VARCHAR PRIMARY KEY,
                            name TEXT NOT NULL,
                            sector_code VARCHAR,
                            sector_name TEXT,
                            city TEXT,
                            state TEXT,
                            annual_turnover NUMERIC,
                            employee_count INTEGER,
                            registration_date DATE,
                            source VARCHAR NOT NULL,
                            last_updated TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_msme_sector ON msme_firms(sector_name);
                        CREATE INDEX IF NOT EXISTS idx_msme_state ON msme_firms(state);
                        INSERT INTO schema_migrations (version) VALUES ('v011_msme_firms') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS msme_firms (
                            uin TEXT PRIMARY KEY,
                            name TEXT NOT NULL,
                            sector_code TEXT,
                            sector_name TEXT,
                            city TEXT,
                            state TEXT,
                            annual_turnover REAL,
                            employee_count INTEGER,
                            registration_date TEXT,
                            source TEXT NOT NULL,
                            last_updated TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_msme_sector ON msme_firms(sector_name);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_msme_state ON msme_firms(state);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v011_msme_firms\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v012: Corporate Debt Securities and Credit Rating Events
            if "v012_corporate_debt_and_credit_ratings" not in applied:
                logger.info("Applying schema migration: v012_corporate_debt_and_credit_ratings...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS corporate_debt_securities (
                            isin VARCHAR(20) PRIMARY KEY,
                            ticker VARCHAR(50) NOT NULL,
                            scrip_code VARCHAR(20),
                            series VARCHAR(20),
                            instrument_name TEXT NOT NULL,
                            instrument_type VARCHAR(50) NOT NULL,
                            seniority_tier VARCHAR(50) NOT NULL,
                            face_value NUMERIC NOT NULL DEFAULT 10000.0,
                            coupon_rate_pct NUMERIC NOT NULL,
                            coupon_frequency VARCHAR(20) NOT NULL DEFAULT 'ANNUAL',
                            issue_date DATE,
                            maturity_date DATE NOT NULL,
                            credit_rating VARCHAR(50) NOT NULL,
                            credit_rating_agency VARCHAR(50) NOT NULL,
                            asset_cover_ratio NUMERIC DEFAULT 1.0,
                            is_listed BOOLEAN DEFAULT TRUE,
                            exchange VARCHAR(20) DEFAULT 'BSE',
                            is_sdi BOOLEAN DEFAULT FALSE,
                            originator TEXT,
                            fldg_pct NUMERIC DEFAULT 0.0,
                            last_traded_price NUMERIC,
                            ytm_pct NUMERIC,
                            macaulay_duration_years NUMERIC,
                            modified_duration_years NUMERIC,
                            metadata_json TEXT DEFAULT '{}',
                            created_at TIMESTAMPTZ DEFAULT now(),
                            last_updated TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_debt_ticker ON corporate_debt_securities(ticker);
                        CREATE INDEX IF NOT EXISTS idx_debt_type ON corporate_debt_securities(instrument_type);
                        CREATE INDEX IF NOT EXISTS idx_debt_seniority ON corporate_debt_securities(seniority_tier);
                        CREATE INDEX IF NOT EXISTS idx_debt_rating ON corporate_debt_securities(credit_rating);

                        CREATE TABLE IF NOT EXISTS credit_rating_events (
                            id SERIAL PRIMARY KEY,
                            isin VARCHAR(20) NOT NULL,
                            ticker VARCHAR(50) NOT NULL,
                            rating_agency VARCHAR(50) NOT NULL,
                            rating_symbol VARCHAR(20) NOT NULL,
                            outlook VARCHAR(30) DEFAULT 'STABLE',
                            action_type VARCHAR(30) NOT NULL,
                            event_date DATE NOT NULL,
                            action_rationale TEXT,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_rating_isin ON credit_rating_events(isin);
                        CREATE INDEX IF NOT EXISTS idx_rating_ticker ON credit_rating_events(ticker);
                        CREATE INDEX IF NOT EXISTS idx_rating_date ON credit_rating_events(event_date);

                        INSERT INTO schema_migrations (version) VALUES ('v012_corporate_debt_and_credit_ratings') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS corporate_debt_securities (
                            isin TEXT PRIMARY KEY,
                            ticker TEXT NOT NULL,
                            scrip_code TEXT,
                            series TEXT,
                            instrument_name TEXT NOT NULL,
                            instrument_type TEXT NOT NULL,
                            seniority_tier TEXT NOT NULL,
                            face_value REAL NOT NULL DEFAULT 10000.0,
                            coupon_rate_pct REAL NOT NULL,
                            coupon_frequency TEXT NOT NULL DEFAULT 'ANNUAL',
                            issue_date TEXT,
                            maturity_date TEXT NOT NULL,
                            credit_rating TEXT NOT NULL,
                            credit_rating_agency TEXT NOT NULL,
                            asset_cover_ratio REAL DEFAULT 1.0,
                            is_listed INTEGER DEFAULT 1,
                            exchange TEXT DEFAULT 'BSE',
                            is_sdi INTEGER DEFAULT 0,
                            originator TEXT,
                            fldg_pct REAL DEFAULT 0.0,
                            last_traded_price REAL,
                            ytm_pct REAL,
                            macaulay_duration_years REAL,
                            modified_duration_years REAL,
                            metadata_json TEXT DEFAULT '{}',
                            created_at TEXT DEFAULT (datetime('now')),
                            last_updated TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_debt_ticker ON corporate_debt_securities(ticker);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_debt_type ON corporate_debt_securities(instrument_type);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_debt_seniority ON corporate_debt_securities(seniority_tier);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_debt_rating ON corporate_debt_securities(credit_rating);")

                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS credit_rating_events (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            isin TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            rating_agency TEXT NOT NULL,
                            rating_symbol TEXT NOT NULL,
                            outlook TEXT DEFAULT 'STABLE',
                            action_type TEXT NOT NULL,
                            event_date TEXT NOT NULL,
                            action_rationale TEXT,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rating_isin ON credit_rating_events(isin);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rating_ticker ON credit_rating_events(ticker);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rating_date ON credit_rating_events(event_date);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v012_corporate_debt_and_credit_ratings\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v013: Mutual Fund Schemes and Granular Holdings Portfolio
            if "v013_mutual_fund_schemes_and_portfolios" not in applied:
                logger.info("Applying schema migration: v013_mutual_fund_schemes_and_portfolios...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS mutual_fund_schemes (
                            scheme_code VARCHAR(50) PRIMARY KEY,
                            scheme_name TEXT NOT NULL,
                            fund_house VARCHAR(100) NOT NULL,
                            category VARCHAR(100) NOT NULL,
                            broad_category VARCHAR(50) NOT NULL,
                            benchmark_index VARCHAR(150) NOT NULL,
                            aum_crores NUMERIC DEFAULT 0.0,
                            nav NUMERIC DEFAULT 0.0,
                            ter_direct_pct NUMERIC DEFAULT 0.0,
                            ter_regular_pct NUMERIC DEFAULT 0.0,
                            portfolio_turnover_ratio_pct NUMERIC DEFAULT 0.0,
                            active_share_pct NUMERIC DEFAULT 0.0,
                            risk_grade VARCHAR(50) DEFAULT 'Very High',
                            fund_manager VARCHAR(150),
                            metadata_json TEXT DEFAULT '{}',
                            last_portfolio_date DATE,
                            created_at TIMESTAMPTZ DEFAULT now(),
                            last_updated TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_mf_category ON mutual_fund_schemes(category);
                        CREATE INDEX IF NOT EXISTS idx_mf_broad_category ON mutual_fund_schemes(broad_category);
                        CREATE INDEX IF NOT EXISTS idx_mf_fund_house ON mutual_fund_schemes(fund_house);

                        CREATE TABLE IF NOT EXISTS mutual_fund_holdings (
                            id SERIAL PRIMARY KEY,
                            scheme_code VARCHAR(50) NOT NULL,
                            holding_type VARCHAR(50) NOT NULL,
                            identifier VARCHAR(50) NOT NULL,
                            holding_name TEXT NOT NULL,
                            weight_pct NUMERIC NOT NULL,
                            sector_or_rating VARCHAR(100),
                            instrument_details TEXT DEFAULT '{}',
                            portfolio_date DATE NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_mf_holdings_scheme ON mutual_fund_holdings(scheme_code);
                        CREATE INDEX IF NOT EXISTS idx_mf_holdings_ident ON mutual_fund_holdings(identifier);
                        CREATE INDEX IF NOT EXISTS idx_mf_holdings_type ON mutual_fund_holdings(holding_type);
                        CREATE UNIQUE INDEX IF NOT EXISTS uq_mf_holdings_scheme_type_ident ON mutual_fund_holdings(scheme_code, holding_type, identifier);

                        INSERT INTO schema_migrations (version) VALUES ('v013_mutual_fund_schemes_and_portfolios') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS mutual_fund_schemes (
                            scheme_code TEXT PRIMARY KEY,
                            scheme_name TEXT NOT NULL,
                            fund_house TEXT NOT NULL,
                            category TEXT NOT NULL,
                            broad_category TEXT NOT NULL,
                            benchmark_index TEXT NOT NULL,
                            aum_crores REAL DEFAULT 0.0,
                            nav REAL DEFAULT 0.0,
                            ter_direct_pct REAL DEFAULT 0.0,
                            ter_regular_pct REAL DEFAULT 0.0,
                            portfolio_turnover_ratio_pct REAL DEFAULT 0.0,
                            active_share_pct REAL DEFAULT 0.0,
                            risk_grade TEXT DEFAULT 'Very High',
                            fund_manager TEXT,
                            metadata_json TEXT DEFAULT '{}',
                            last_portfolio_date TEXT,
                            created_at TEXT DEFAULT (datetime('now')),
                            last_updated TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_category ON mutual_fund_schemes(category);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_broad_category ON mutual_fund_schemes(broad_category);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_fund_house ON mutual_fund_schemes(fund_house);")

                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS mutual_fund_holdings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            scheme_code TEXT NOT NULL,
                            holding_type TEXT NOT NULL,
                            identifier TEXT NOT NULL,
                            holding_name TEXT NOT NULL,
                            weight_pct REAL NOT NULL,
                            sector_or_rating TEXT,
                            instrument_details TEXT DEFAULT '{}',
                            portfolio_date TEXT NOT NULL,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_holdings_scheme ON mutual_fund_holdings(scheme_code);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_holdings_ident ON mutual_fund_holdings(identifier);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_mf_holdings_type ON mutual_fund_holdings(holding_type);")
                    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_mf_holdings_scheme_type_ident ON mutual_fund_holdings(scheme_code, holding_type, identifier);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v013_mutual_fund_schemes_and_portfolios\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v014: Administrator Whitelist, Roles & Immutable Audit Trail
            if "v014_admin_users_and_audit_trail" not in applied:
                logger.info("Applying schema migration: v014_admin_users_and_audit_trail...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS admin_users (
                            id VARCHAR(64) PRIMARY KEY,
                            email VARCHAR(255) UNIQUE NOT NULL,
                            role VARCHAR(32) NOT NULL DEFAULT 'admin',
                            totp_secret VARCHAR(64),
                            totp_enabled BOOLEAN DEFAULT FALSE,
                            invited_by VARCHAR(255),
                            created_at TIMESTAMPTZ DEFAULT now(),
                            updated_at TIMESTAMPTZ DEFAULT now(),
                            last_login_at TIMESTAMPTZ
                        );

                        CREATE TABLE IF NOT EXISTS admin_audit_log (
                            id VARCHAR(64) PRIMARY KEY,
                            admin_email VARCHAR(255) NOT NULL,
                            action VARCHAR(64) NOT NULL,
                            target_type VARCHAR(64),
                            target_id VARCHAR(255),
                            details TEXT,
                            ip_address VARCHAR(64),
                            user_agent TEXT,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_log(created_at DESC);
                        CREATE INDEX IF NOT EXISTS idx_admin_audit_email ON admin_audit_log(admin_email);

                        INSERT INTO admin_users (id, email, role, totp_enabled, created_at, updated_at)
                        VALUES ('adm_owner_primary', 'admin@moatnomics.com', 'owner', FALSE, now(), now())
                        ON CONFLICT (email) DO NOTHING;

                        INSERT INTO schema_migrations (version) VALUES ('v014_admin_users_and_audit_trail') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS admin_users (
                            id TEXT PRIMARY KEY,
                            email TEXT UNIQUE NOT NULL,
                            role TEXT NOT NULL DEFAULT 'admin',
                            totp_secret TEXT,
                            totp_enabled INTEGER DEFAULT 0,
                            invited_by TEXT,
                            created_at TEXT DEFAULT (datetime('now')),
                            updated_at TEXT DEFAULT (datetime('now')),
                            last_login_at TEXT
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS admin_audit_log (
                            id TEXT PRIMARY KEY,
                            admin_email TEXT NOT NULL,
                            action TEXT NOT NULL,
                            target_type TEXT,
                            target_id TEXT,
                            details TEXT,
                            ip_address TEXT,
                            user_agent TEXT,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_created ON admin_audit_log(created_at DESC);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_email ON admin_audit_log(admin_email);")
                    cursor.execute("""
                        INSERT INTO admin_users (id, email, role, totp_enabled)
                        VALUES ('adm_owner_primary', 'admin@moatnomics.com', 'owner', 0)
                        ON CONFLICT (email) DO NOTHING;
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v014_admin_users_and_audit_trail\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v015: Always-On Asset Scan Runs & Multi-Asset Audit Ledger
            if "v015_asset_scan_runs" not in applied:
                logger.info("Applying schema migration: v015_asset_scan_runs...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS asset_scan_runs (
                            id SERIAL PRIMARY KEY,
                            scan_id VARCHAR(64) UNIQUE NOT NULL,
                            scan_type VARCHAR(50) NOT NULL,
                            status VARCHAR(20) NOT NULL,
                            items_scanned INTEGER DEFAULT 0,
                            items_added INTEGER DEFAULT 0,
                            items_updated INTEGER DEFAULT 0,
                            items_archived INTEGER DEFAULT 0,
                            details_json TEXT DEFAULT '{}',
                            triggered_by VARCHAR(50) DEFAULT 'scheduled_cron',
                            started_at TIMESTAMPTZ DEFAULT now(),
                            completed_at TIMESTAMPTZ,
                            error_message TEXT
                        );
                        CREATE INDEX IF NOT EXISTS idx_scan_runs_type ON asset_scan_runs(scan_type, started_at DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v015_asset_scan_runs') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS asset_scan_runs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            scan_id TEXT UNIQUE NOT NULL,
                            scan_type TEXT NOT NULL,
                            status TEXT NOT NULL,
                            items_scanned INTEGER DEFAULT 0,
                            items_added INTEGER DEFAULT 0,
                            items_updated INTEGER DEFAULT 0,
                            items_archived INTEGER DEFAULT 0,
                            details_json TEXT DEFAULT '{}',
                            triggered_by TEXT DEFAULT 'scheduled_cron',
                            started_at TEXT DEFAULT (datetime('now')),
                            completed_at TEXT,
                            error_message TEXT
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_scan_runs_type ON asset_scan_runs(scan_type, started_at DESC);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v015_asset_scan_runs\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v016: Sovereign benchmarks and ETF matrix (Priority 3)
            if "v016_sovereign_benchmarks_and_etfs" not in applied:
                logger.info("Applying schema migration: v016_sovereign_benchmarks_and_etfs...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_benchmarks (
                            id SERIAL PRIMARY KEY,
                            tenor_label VARCHAR(64) UNIQUE NOT NULL,
                            instrument_type VARCHAR(20) NOT NULL,
                            maturity_years NUMERIC NOT NULL,
                            cut_off_yield NUMERIC NOT NULL,
                            auction_date VARCHAR(20) NOT NULL,
                            source VARCHAR(64) DEFAULT 'RBI_AUCTION_CUTOFF',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE TABLE IF NOT EXISTS etf_matrix (
                            id SERIAL PRIMARY KEY,
                            symbol VARCHAR(64) UNIQUE NOT NULL,
                            scheme_name VARCHAR(255) NOT NULL,
                            category VARCHAR(50) NOT NULL,
                            underlying_index VARCHAR(100) NOT NULL,
                            last_price NUMERIC NOT NULL,
                            nav NUMERIC NOT NULL,
                            premium_discount_pct NUMERIC DEFAULT 0.0,
                            tracking_error_1y NUMERIC DEFAULT 0.0,
                            expense_ratio_pct NUMERIC DEFAULT 0.0,
                            aum_crores NUMERIC DEFAULT 0.0,
                            avg_daily_volume NUMERIC DEFAULT 0.0,
                            avg_daily_turnover_cr NUMERIC DEFAULT 0.0,
                            liquidity_tier VARCHAR(30) DEFAULT 'HIGH_LIQUIDITY',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        INSERT INTO schema_migrations (version) VALUES ('v016_sovereign_benchmarks_and_etfs') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_benchmarks (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            tenor_label TEXT UNIQUE NOT NULL,
                            instrument_type TEXT NOT NULL,
                            maturity_years REAL NOT NULL,
                            cut_off_yield REAL NOT NULL,
                            auction_date TEXT NOT NULL,
                            source TEXT DEFAULT 'RBI_AUCTION_CUTOFF',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS etf_matrix (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            symbol TEXT UNIQUE NOT NULL,
                            scheme_name TEXT NOT NULL,
                            category TEXT NOT NULL,
                            underlying_index TEXT NOT NULL,
                            last_price REAL NOT NULL,
                            nav REAL NOT NULL,
                            premium_discount_pct REAL DEFAULT 0.0,
                            tracking_error_1y REAL DEFAULT 0.0,
                            expense_ratio_pct REAL DEFAULT 0.0,
                            aum_crores REAL DEFAULT 0.0,
                            avg_daily_volume REAL DEFAULT 0.0,
                            avg_daily_turnover_cr REAL DEFAULT 0.0,
                            liquidity_tier TEXT DEFAULT 'HIGH_LIQUIDITY',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v016_sovereign_benchmarks_and_etfs\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v017: SM REITs, InvITs, and SGB tranches (Priority 4)
            if "v017_sm_reits_invits_and_sgb" not in applied:
                logger.info("Applying schema migration: v017_sm_reits_invits_and_sgb...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS reits_and_invits (
                            id SERIAL PRIMARY KEY,
                            symbol VARCHAR(64) UNIQUE NOT NULL,
                            name VARCHAR(255) NOT NULL,
                            structure_type VARCHAR(50) NOT NULL,
                            current_price NUMERIC NOT NULL,
                            nav_per_unit NUMERIC NOT NULL,
                            discount_to_nav_pct NUMERIC DEFAULT 0.0,
                            distribution_yield_pct NUMERIC DEFAULT 0.0,
                            occupancy_pct NUMERIC DEFAULT 0.0,
                            ndcf_payout_purity_pct NUMERIC DEFAULT 100.0,
                            ltv_ratio_pct NUMERIC DEFAULT 0.0,
                            wale_years NUMERIC DEFAULT 0.0,
                            sponsor_holding_pct NUMERIC DEFAULT 0.0,
                            sebi_compliant BOOLEAN DEFAULT TRUE,
                            details_json TEXT DEFAULT '{}',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE TABLE IF NOT EXISTS sgb_tranches (
                            id SERIAL PRIMARY KEY,
                            symbol VARCHAR(64) UNIQUE NOT NULL,
                            series_name VARCHAR(255) NOT NULL,
                            issue_price NUMERIC NOT NULL,
                            market_price NUMERIC NOT NULL,
                            spot_gold_price NUMERIC NOT NULL,
                            discount_to_spot_pct NUMERIC DEFAULT 0.0,
                            annual_coupon_rate NUMERIC DEFAULT 2.50,
                            maturity_date VARCHAR(20) NOT NULL,
                            ytm_annualized_pct NUMERIC DEFAULT 0.0,
                            tax_treatment VARCHAR(100) DEFAULT '100% Tax-Free Capital Gains (Sec 47(viic))',
                            etf_tax_adjusted_spread_pct NUMERIC DEFAULT 0.0,
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        INSERT INTO schema_migrations (version) VALUES ('v017_sm_reits_invits_and_sgb') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS reits_and_invits (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            symbol TEXT UNIQUE NOT NULL,
                            name TEXT NOT NULL,
                            structure_type TEXT NOT NULL,
                            current_price REAL NOT NULL,
                            nav_per_unit REAL NOT NULL,
                            discount_to_nav_pct REAL DEFAULT 0.0,
                            distribution_yield_pct REAL DEFAULT 0.0,
                            occupancy_pct REAL DEFAULT 0.0,
                            ndcf_payout_purity_pct REAL DEFAULT 100.0,
                            ltv_ratio_pct REAL DEFAULT 0.0,
                            wale_years REAL DEFAULT 0.0,
                            sponsor_holding_pct REAL DEFAULT 0.0,
                            sebi_compliant INTEGER DEFAULT 1,
                            details_json TEXT DEFAULT '{}',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sgb_tranches (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            symbol TEXT UNIQUE NOT NULL,
                            series_name TEXT NOT NULL,
                            issue_price REAL NOT NULL,
                            market_price REAL NOT NULL,
                            spot_gold_price REAL NOT NULL,
                            discount_to_spot_pct REAL DEFAULT 0.0,
                            annual_coupon_rate REAL DEFAULT 2.50,
                            maturity_date TEXT NOT NULL,
                            ytm_annualized_pct REAL DEFAULT 0.0,
                            tax_treatment TEXT DEFAULT '100% Tax-Free Capital Gains (Sec 47(viic))',
                            etf_tax_adjusted_spread_pct REAL DEFAULT 0.0,
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v017_sm_reits_invits_and_sgb\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v018: Retail alternative yield & shadow banking safety radar (Priority 5)
            if "v018_retail_safety_radar" not in applied:
                logger.info("Applying schema migration: v018_retail_safety_radar...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS alternative_yield_products (
                            id SERIAL PRIMARY KEY,
                            product_id VARCHAR(64) UNIQUE NOT NULL,
                            product_name VARCHAR(255) NOT NULL,
                            category VARCHAR(50) NOT NULL,
                            promoted_yield_pct NUMERIC NOT NULL,
                            danger_score INTEGER NOT NULL DEFAULT 50,
                            regulatory_status VARCHAR(50) NOT NULL,
                            counterparty_risk_level VARCHAR(30) NOT NULL,
                            principal_guarantee_validity BOOLEAN DEFAULT FALSE,
                            rbi_warning_circular TEXT DEFAULT '',
                            liquidity_lock_months INTEGER DEFAULT 0,
                            precedent_losses_summary TEXT DEFAULT '',
                            safe_alternative_recommendation TEXT DEFAULT '',
                            audit_matrix_json TEXT DEFAULT '{}',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        INSERT INTO schema_migrations (version) VALUES ('v018_retail_safety_radar') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS alternative_yield_products (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            product_id TEXT UNIQUE NOT NULL,
                            product_name TEXT NOT NULL,
                            category TEXT NOT NULL,
                            promoted_yield_pct REAL NOT NULL,
                            danger_score INTEGER NOT NULL DEFAULT 50,
                            regulatory_status TEXT NOT NULL,
                            counterparty_risk_level TEXT NOT NULL,
                            principal_guarantee_validity INTEGER DEFAULT 0,
                            rbi_warning_circular TEXT DEFAULT '',
                            liquidity_lock_months INTEGER DEFAULT 0,
                            precedent_losses_summary TEXT DEFAULT '',
                            safe_alternative_recommendation TEXT DEFAULT '',
                            audit_matrix_json TEXT DEFAULT '{}',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v018_retail_safety_radar\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v019: Email OTP authentication
            if "v019_auth_otps" not in applied:
                logger.info("Applying schema migration: v019_auth_otps...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS auth_otps (
                            email TEXT PRIMARY KEY,
                            otp_hash TEXT NOT NULL,
                            expires_at TIMESTAMPTZ NOT NULL,
                            attempts INTEGER DEFAULT 0,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v019_auth_otps') ON CONFLICT DO NOTHING;")
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS auth_otps (
                            email TEXT PRIMARY KEY,
                            otp_hash TEXT NOT NULL,
                            expires_at TEXT NOT NULL,
                            attempts INTEGER DEFAULT 0,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v019_auth_otps\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v020: Sovereign SDL fiscal spreads, macro policy corridor & curve history
            if "v020_sovereign_sdl_and_macro_rates" not in applied:
                logger.info("Applying schema migration: v020_sovereign_sdl_and_macro_rates...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_sdl_spreads (
                            id SERIAL PRIMARY KEY,
                            state_name VARCHAR(100) UNIQUE NOT NULL,
                            state_code VARCHAR(10) NOT NULL,
                            tenor_years NUMERIC NOT NULL DEFAULT 10.0,
                            cut_off_yield NUMERIC NOT NULL,
                            spread_over_gsec_bps NUMERIC NOT NULL,
                            fiscal_tier VARCHAR(30) NOT NULL DEFAULT 'TIER_1_PRUDENT',
                            debt_to_gsdp_pct NUMERIC DEFAULT 0.0,
                            auction_date VARCHAR(20) NOT NULL,
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE TABLE IF NOT EXISTS sovereign_macro_rates (
                            id SERIAL PRIMARY KEY,
                            metric_key VARCHAR(64) UNIQUE NOT NULL,
                            metric_name VARCHAR(120) NOT NULL,
                            metric_value NUMERIC NOT NULL,
                            unit VARCHAR(20) NOT NULL,
                            period_label VARCHAR(120) NOT NULL,
                            source VARCHAR(100) DEFAULT 'RBI_MONETARY_POLICY',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE TABLE IF NOT EXISTS sovereign_curve_history (
                            id SERIAL PRIMARY KEY,
                            snapshot_key VARCHAR(32) NOT NULL,
                            tenor_label VARCHAR(64) NOT NULL,
                            maturity_years NUMERIC NOT NULL,
                            yield_pct NUMERIC NOT NULL,
                            UNIQUE(snapshot_key, tenor_label)
                        );
                        INSERT INTO schema_migrations (version) VALUES ('v020_sovereign_sdl_and_macro_rates') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_sdl_spreads (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            state_name TEXT UNIQUE NOT NULL,
                            state_code TEXT NOT NULL,
                            tenor_years REAL NOT NULL DEFAULT 10.0,
                            cut_off_yield REAL NOT NULL,
                            spread_over_gsec_bps REAL NOT NULL,
                            fiscal_tier TEXT NOT NULL DEFAULT 'TIER_1_PRUDENT',
                            debt_to_gsdp_pct REAL DEFAULT 0.0,
                            auction_date TEXT NOT NULL,
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_macro_rates (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            metric_key TEXT UNIQUE NOT NULL,
                            metric_name TEXT NOT NULL,
                            metric_value REAL NOT NULL,
                            unit TEXT NOT NULL,
                            period_label TEXT NOT NULL,
                            source TEXT DEFAULT 'RBI_MONETARY_POLICY',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS sovereign_curve_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            snapshot_key TEXT NOT NULL,
                            tenor_label TEXT NOT NULL,
                            maturity_years REAL NOT NULL,
                            yield_pct REAL NOT NULL,
                            UNIQUE(snapshot_key, tenor_label)
                        );
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v020_sovereign_sdl_and_macro_rates\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v021: Mutual Fund 7-Pillar Look-Through Dossiers
            if "v021_fund_forensic_dossiers" not in applied:
                logger.info("Applying schema migration: v021_fund_forensic_dossiers...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS fund_forensic_dossiers (
                            id SERIAL PRIMARY KEY,
                            scheme_code VARCHAR(100) UNIQUE NOT NULL,
                            dossier_text TEXT NOT NULL,
                            composite_health_score NUMERIC NOT NULL,
                            weighted_moat_score NUMERIC NOT NULL,
                            accounting_risk_index NUMERIC NOT NULL,
                            margin_of_safety_pct NUMERIC NOT NULL,
                            promoter_pledge_exposure_pct NUMERIC NOT NULL,
                            active_share_pct NUMERIC NOT NULL,
                            top_risky_holdings_json TEXT,
                            top_quality_holdings_json TEXT,
                            audited_by VARCHAR(100) DEFAULT 'Gemini_Chief_Forensic_Officer',
                            last_audited_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_fund_dossier_code ON fund_forensic_dossiers(scheme_code);
                        INSERT INTO schema_migrations (version) VALUES ('v021_fund_forensic_dossiers') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS fund_forensic_dossiers (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            scheme_code TEXT UNIQUE NOT NULL,
                            dossier_text TEXT NOT NULL,
                            composite_health_score REAL NOT NULL,
                            weighted_moat_score REAL NOT NULL,
                            accounting_risk_index REAL NOT NULL,
                            margin_of_safety_pct REAL NOT NULL,
                            promoter_pledge_exposure_pct REAL NOT NULL,
                            active_share_pct REAL NOT NULL,
                            top_risky_holdings_json TEXT,
                            top_quality_holdings_json TEXT,
                            audited_by TEXT DEFAULT 'Gemini_Chief_Forensic_Officer',
                            last_audited_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_fund_dossier_code ON fund_forensic_dossiers(scheme_code);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v021_fund_forensic_dossiers\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v022: Autonomous Project-Wide System Audit Logs (google-antigravity-sdk)
            if "v022_project_audit_logs" not in applied:
                logger.info("Applying schema migration: v022_project_audit_logs...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS project_audit_logs (
                            id SERIAL PRIMARY KEY,
                            audit_id VARCHAR(100) UNIQUE NOT NULL,
                            overall_score NUMERIC NOT NULL,
                            strategy_score NUMERIC NOT NULL,
                            implementation_score NUMERIC NOT NULL,
                            uiux_score NUMERIC NOT NULL,
                            status VARCHAR(32) NOT NULL,
                            tests_total INTEGER NOT NULL DEFAULT 0,
                            tests_passed INTEGER NOT NULL DEFAULT 0,
                            tests_failed INTEGER NOT NULL DEFAULT 0,
                            endpoints_checked INTEGER NOT NULL DEFAULT 0,
                            endpoints_healthy INTEGER NOT NULL DEFAULT 0,
                            critical_violations_json TEXT,
                            recommendations_json TEXT,
                            pillar_breakdown_json TEXT,
                            full_markdown_report TEXT NOT NULL,
                            audit_engine VARCHAR(100) DEFAULT 'google-antigravity-sdk',
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_audit_log_id ON project_audit_logs(audit_id);
                        CREATE INDEX IF NOT EXISTS idx_audit_created_at ON project_audit_logs(created_at DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v022_project_audit_logs') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS project_audit_logs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            audit_id TEXT UNIQUE NOT NULL,
                            overall_score REAL NOT NULL,
                            strategy_score REAL NOT NULL,
                            implementation_score REAL NOT NULL,
                            uiux_score REAL NOT NULL,
                            status TEXT NOT NULL,
                            tests_total INTEGER NOT NULL DEFAULT 0,
                            tests_passed INTEGER NOT NULL DEFAULT 0,
                            tests_failed INTEGER NOT NULL DEFAULT 0,
                            endpoints_checked INTEGER NOT NULL DEFAULT 0,
                            endpoints_healthy INTEGER NOT NULL DEFAULT 0,
                            critical_violations_json TEXT,
                            recommendations_json TEXT,
                            pillar_breakdown_json TEXT,
                            full_markdown_report TEXT NOT NULL,
                            audit_engine TEXT DEFAULT 'google-antigravity-sdk',
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_id ON project_audit_logs(audit_id);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_created_at ON project_audit_logs(created_at DESC);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v022_project_audit_logs\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v023: Sitewide Autonomous Agent Conversations & Turn Transcripts
            if "v023_agent_transcripts_and_sessions" not in applied:
                logger.info("Applying schema migration: v023_agent_transcripts_and_sessions...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS agent_conversations (
                            id SERIAL PRIMARY KEY,
                            conversation_id VARCHAR(100) UNIQUE NOT NULL,
                            user_id VARCHAR(100),
                            agent_type VARCHAR(64) NOT NULL,
                            context_ticker VARCHAR(32),
                            turn_count INTEGER DEFAULT 0,
                            total_tokens INTEGER DEFAULT 0,
                            created_at TIMESTAMPTZ DEFAULT now(),
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_agent_conv_id ON agent_conversations(conversation_id);
                        CREATE INDEX IF NOT EXISTS idx_agent_conv_ticker ON agent_conversations(context_ticker);
                        CREATE INDEX IF NOT EXISTS idx_agent_conv_user ON agent_conversations(user_id);

                        CREATE TABLE IF NOT EXISTS agent_conversation_turns (
                            id SERIAL PRIMARY KEY,
                            conversation_id VARCHAR(100) NOT NULL,
                            turn_index INTEGER NOT NULL,
                            sender_role VARCHAR(32) NOT NULL,
                            content TEXT NOT NULL,
                            tool_calls_json TEXT,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_agent_turns_conv ON agent_conversation_turns(conversation_id);
                        INSERT INTO schema_migrations (version) VALUES ('v023_agent_transcripts_and_sessions') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS agent_conversations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            conversation_id TEXT UNIQUE NOT NULL,
                            user_id TEXT,
                            agent_type TEXT NOT NULL,
                            context_ticker TEXT,
                            turn_count INTEGER DEFAULT 0,
                            total_tokens INTEGER DEFAULT 0,
                            created_at TEXT DEFAULT (datetime('now')),
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_conv_id ON agent_conversations(conversation_id);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_conv_ticker ON agent_conversations(context_ticker);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_conv_user ON agent_conversations(user_id);")
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS agent_conversation_turns (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            conversation_id TEXT NOT NULL,
                            turn_index INTEGER NOT NULL,
                            sender_role TEXT NOT NULL,
                            content TEXT NOT NULL,
                            tool_calls_json TEXT,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_turns_conv ON agent_conversation_turns(conversation_id);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v023_agent_transcripts_and_sessions\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v024: Autonomous Proactive Event & Watcher Ledger
            if "v024_autonomous_event_ledger" not in applied:
                logger.info("Applying schema migration: v024_autonomous_event_ledger...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS autonomous_event_ledger (
                            id SERIAL PRIMARY KEY,
                            event_id VARCHAR(100) UNIQUE NOT NULL,
                            event_type VARCHAR(64) NOT NULL,
                            ticker VARCHAR(32),
                            trigger_source VARCHAR(64) NOT NULL,
                            action_taken VARCHAR(64) NOT NULL,
                            summary TEXT NOT NULL,
                            metadata_json TEXT,
                            created_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_event_ledger_id ON autonomous_event_ledger(event_id);
                        CREATE INDEX IF NOT EXISTS idx_event_ledger_type ON autonomous_event_ledger(event_type);
                        CREATE INDEX IF NOT EXISTS idx_event_ledger_ticker ON autonomous_event_ledger(ticker);
                        CREATE INDEX IF NOT EXISTS idx_event_ledger_created ON autonomous_event_ledger(created_at DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v024_autonomous_event_ledger') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS autonomous_event_ledger (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            event_id TEXT UNIQUE NOT NULL,
                            event_type TEXT NOT NULL,
                            ticker TEXT,
                            trigger_source TEXT NOT NULL,
                            action_taken TEXT NOT NULL,
                            summary TEXT NOT NULL,
                            metadata_json TEXT,
                            created_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_event_ledger_id ON autonomous_event_ledger(event_id);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_event_ledger_type ON autonomous_event_ledger(event_type);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_event_ledger_ticker ON autonomous_event_ledger(ticker);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_event_ledger_created ON autonomous_event_ledger(created_at DESC);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v024_autonomous_event_ledger\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v025: Landing Pages & Route Telemetry
            if "v025_landing_pages_telemetry" not in applied:
                logger.info("Applying schema migration: v025_landing_pages_telemetry...")
                if supabase_url:
                    cursor.execute("""
                        ALTER TABLE site_usage_events ADD COLUMN IF NOT EXISTS landing_page VARCHAR(255);
                        CREATE INDEX IF NOT EXISTS idx_site_usage_landing ON site_usage_events (landing_page, timestamp DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v025_landing_pages_telemetry') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("ALTER TABLE site_usage_events ADD COLUMN landing_page TEXT;")
                    except Exception as e:
                        logger.debug("Migration v025 column notice: %s", e)
                    try:
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_site_usage_landing ON site_usage_events (landing_page, timestamp DESC);")
                    except Exception as e:
                        logger.debug("Migration v025 index notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v025_landing_pages_telemetry\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v026: User Unlocked Dossiers (Tiered Paywall)
            if "v026_user_unlocked_dossiers" not in applied:
                logger.info("Applying schema migration: v026_user_unlocked_dossiers...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS user_unlocked_dossiers (
                            id SERIAL PRIMARY KEY,
                            user_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            unlocked_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE(user_id, ticker)
                        );
                        CREATE INDEX IF NOT EXISTS idx_unlocked_dossiers_user ON user_unlocked_dossiers (user_id, ticker);
                        INSERT INTO schema_migrations (version) VALUES ('v026_user_unlocked_dossiers') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS user_unlocked_dossiers (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            unlocked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE(user_id, ticker)
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_unlocked_dossiers_user ON user_unlocked_dossiers (user_id, ticker);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v026_user_unlocked_dossiers\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v027: Localized Fundamentals Cache for Peer Comparison & Fast-Path Resolution
            if "v027_cached_fundamentals" not in applied:
                logger.info("Applying schema migration: v027_cached_fundamentals...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS cached_fundamentals (
                            ticker VARCHAR(32) PRIMARY KEY,
                            company_name VARCHAR(255),
                            sector VARCHAR(100),
                            industry VARCHAR(100),
                            current_price NUMERIC,
                            market_cap NUMERIC,
                            pe_ratio VARCHAR(32),
                            forward_pe VARCHAR(32),
                            pb_ratio VARCHAR(32),
                            ev_ebitda VARCHAR(32),
                            roce NUMERIC,
                            roe NUMERIC,
                            operating_margin NUMERIC,
                            debt_to_equity NUMERIC,
                            fifty_two_week_high NUMERIC,
                            fifty_two_week_low NUMERIC,
                            source VARCHAR(64) DEFAULT 'LOCAL_DB_HARMONIZED',
                            updated_at TIMESTAMPTZ DEFAULT now()
                        );
                        CREATE INDEX IF NOT EXISTS idx_cached_fundamentals_ticker ON cached_fundamentals (ticker);
                        INSERT INTO schema_migrations (version) VALUES ('v027_cached_fundamentals') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS cached_fundamentals (
                            ticker TEXT PRIMARY KEY,
                            company_name TEXT,
                            sector TEXT,
                            industry TEXT,
                            current_price REAL,
                            market_cap REAL,
                            pe_ratio TEXT,
                            forward_pe TEXT,
                            pb_ratio TEXT,
                            ev_ebitda TEXT,
                            roce REAL,
                            roe REAL,
                            operating_margin REAL,
                            debt_to_equity REAL,
                            fifty_two_week_high REAL,
                            fifty_two_week_low REAL,
                            source TEXT DEFAULT 'LOCAL_DB_HARMONIZED',
                            updated_at TEXT DEFAULT (datetime('now'))
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cached_fundamentals_ticker ON cached_fundamentals (ticker);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v027_cached_fundamentals\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v028: National ETF Matrix Expansion (120+ AMFI ETFs & Full Universe)
            if "v028_etf_matrix_expansion" not in applied:
                logger.info("Applying schema migration: v028_etf_matrix_expansion...")
                if supabase_url:
                    cursor.execute("""
                        ALTER TABLE etf_matrix ADD COLUMN IF NOT EXISTS scheme_code VARCHAR(32);
                        ALTER TABLE etf_matrix ADD COLUMN IF NOT EXISTS isin VARCHAR(32);
                        CREATE INDEX IF NOT EXISTS idx_etf_matrix_category ON etf_matrix (category);
                        CREATE INDEX IF NOT EXISTS idx_etf_matrix_symbol ON etf_matrix (symbol);
                        CREATE INDEX IF NOT EXISTS idx_etf_matrix_aum ON etf_matrix (aum_crores DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v028_etf_matrix_expansion') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("ALTER TABLE etf_matrix ADD COLUMN scheme_code TEXT;")
                    except Exception as e:
                        logger.debug("Migration v028 scheme_code column notice: %s", e)
                    try:
                        cursor.execute("ALTER TABLE etf_matrix ADD COLUMN isin TEXT;")
                    except Exception as e:
                        logger.debug("Migration v028 isin column notice: %s", e)
                    try:
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_etf_matrix_category ON etf_matrix (category);")
                    except Exception as e:
                        logger.debug("Migration v028 category index notice: %s", e)
                    try:
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_etf_matrix_symbol ON etf_matrix (symbol);")
                    except Exception as e:
                        logger.debug("Migration v028 symbol index notice: %s", e)
                    try:
                        cursor.execute("CREATE INDEX IF NOT EXISTS idx_etf_matrix_aum ON etf_matrix (aum_crores DESC);")
                    except Exception as e:
                        logger.debug("Migration v028 aum index notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v028_etf_matrix_expansion\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v029: Service Inbox & Support Ticket Responses
            if "v029_ticket_responses_and_service_inbox" not in applied:
                logger.info("Applying schema migration: v029_ticket_responses_and_service_inbox...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS ticket_responses (
                            id SERIAL PRIMARY KEY,
                            ticket_id VARCHAR(64) NOT NULL,
                            sender_type VARCHAR(32) NOT NULL DEFAULT 'admin',
                            sender_email VARCHAR(255),
                            sender_name VARCHAR(255),
                            message TEXT NOT NULL,
                            email_dispatched BOOLEAN DEFAULT FALSE,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                        CREATE INDEX IF NOT EXISTS idx_ticket_responses_tid ON ticket_responses (ticket_id, created_at ASC);
                        INSERT INTO schema_migrations (version) VALUES ('v029_ticket_responses_and_service_inbox') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS ticket_responses (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            ticket_id TEXT NOT NULL,
                            sender_type TEXT NOT NULL DEFAULT 'admin',
                            sender_email TEXT,
                            sender_name TEXT,
                            message TEXT NOT NULL,
                            email_dispatched INTEGER DEFAULT 0,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_ticket_responses_tid ON ticket_responses (ticket_id, created_at ASC);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v029_ticket_responses_and_service_inbox\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v030: Research Bouquet & Digest Subscriptions
            if "v030_research_bouquet_and_digest_subscriptions" not in applied:
                logger.info("Applying schema migration: v030_research_bouquet_and_digest_subscriptions...")
                if supabase_url:
                    cursor.execute("""
                        ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS is_subscriber BOOLEAN DEFAULT FALSE;
                        ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS is_digest_subscribed BOOLEAN DEFAULT TRUE;
                        ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS digest_unsubscribe_token VARCHAR(128);

                        CREATE TABLE IF NOT EXISTS digest_dispatches (
                            id VARCHAR(64) PRIMARY KEY,
                            edition_date VARCHAR(32) NOT NULL,
                            subject VARCHAR(255) NOT NULL,
                            recipients_count INTEGER DEFAULT 0,
                            delivered_count INTEGER DEFAULT 0,
                            failed_count INTEGER DEFAULT 0,
                            status VARCHAR(32) DEFAULT 'PENDING',
                            html_content TEXT,
                            plain_text_content TEXT,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                        CREATE INDEX IF NOT EXISTS idx_user_accounts_digest_sub ON user_accounts (is_digest_subscribed, is_subscriber);
                        CREATE INDEX IF NOT EXISTS idx_user_accounts_unsub_token ON user_accounts (digest_unsubscribe_token);
                        CREATE INDEX IF NOT EXISTS idx_digest_dispatches_date ON digest_dispatches (edition_date, created_at DESC);
                        INSERT INTO schema_migrations (version) VALUES ('v030_research_bouquet_and_digest_subscriptions') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("ALTER TABLE user_accounts ADD COLUMN is_subscriber INTEGER DEFAULT 0;")
                    except Exception as e:
                        logger.debug("Migration v030 is_subscriber column notice: %s", e)
                    try:
                        cursor.execute("ALTER TABLE user_accounts ADD COLUMN is_digest_subscribed INTEGER DEFAULT 1;")
                    except Exception as e:
                        logger.debug("Migration v030 is_digest_subscribed column notice: %s", e)
                    try:
                        cursor.execute("ALTER TABLE user_accounts ADD COLUMN digest_unsubscribe_token TEXT;")
                    except Exception as e:
                        logger.debug("Migration v030 digest_unsubscribe_token column notice: %s", e)

                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS digest_dispatches (
                            id TEXT PRIMARY KEY,
                            edition_date TEXT NOT NULL,
                            subject TEXT NOT NULL,
                            recipients_count INTEGER DEFAULT 0,
                            delivered_count INTEGER DEFAULT 0,
                            failed_count INTEGER DEFAULT 0,
                            status TEXT DEFAULT 'PENDING',
                            html_content TEXT,
                            plain_text_content TEXT,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_accounts_digest_sub ON user_accounts (is_digest_subscribed, is_subscriber);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_accounts_unsub_token ON user_accounts (digest_unsubscribe_token);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_digest_dispatches_date ON digest_dispatches (edition_date, created_at DESC);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v030_research_bouquet_and_digest_subscriptions\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v031: Multi-Worker Distributed Job Lease Lock
            if "v031_distributed_job_locks" not in applied:
                logger.info("Applying schema migration: v031_distributed_job_locks...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS distributed_job_locks (
                            job_name VARCHAR(128) PRIMARY KEY,
                            locked_by VARCHAR(255) NOT NULL,
                            locked_at TIMESTAMP WITH TIME ZONE NOT NULL,
                            expires_at TIMESTAMP WITH TIME ZONE NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS idx_distributed_job_locks_exp ON distributed_job_locks (expires_at);
                        INSERT INTO schema_migrations (version) VALUES ('v031_distributed_job_locks') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS distributed_job_locks (
                            job_name TEXT PRIMARY KEY,
                            locked_by TEXT NOT NULL,
                            locked_at TIMESTAMP NOT NULL,
                            expires_at TIMESTAMP NOT NULL
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_distributed_job_locks_exp ON distributed_job_locks (expires_at);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v031_distributed_job_locks\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v032: User Accounts updated_at Column
            if "v032_user_accounts_updated_at" not in applied:
                logger.info("Applying schema migration: v032_user_accounts_updated_at...")
                if supabase_url:
                    cursor.execute("""
                        ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP;
                        INSERT INTO schema_migrations (version) VALUES ('v032_user_accounts_updated_at') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("ALTER TABLE user_accounts ADD COLUMN updated_at DATETIME;")
                        cursor.execute("UPDATE user_accounts SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL;")
                    except Exception as e:
                        logger.debug("Migration v032 updated_at column notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v032_user_accounts_updated_at\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v033: Credit Transactions Unique Payment ID Idempotency Index
            if "v033_credit_transactions_unique_payment_id" not in applied:
                logger.info("Applying schema migration: v033_credit_transactions_unique_payment_id...")
                if supabase_url:
                    cursor.execute("""
                        UPDATE credit_transactions
                        SET gateway_payment_id = NULL
                        WHERE payment_gateway = 'admin_grant' OR gateway_payment_id LIKE 'grant_by_%';

                        CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                        ON credit_transactions(gateway_payment_id)
                        WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';

                        INSERT INTO schema_migrations (version) VALUES ('v033_credit_transactions_unique_payment_id') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("""
                            UPDATE credit_transactions
                            SET gateway_payment_id = NULL
                            WHERE payment_gateway = 'admin_grant' OR gateway_payment_id LIKE 'grant_by_%';
                        """)
                        cursor.execute("""
                            CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                            ON credit_transactions(gateway_payment_id)
                            WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';
                        """)
                    except Exception as e:
                        logger.warning("Migration v033 unique index notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v033_credit_transactions_unique_payment_id\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v034: Confidential User Thesis & Countercase Ledger
            if "v034_user_thesis_ledger" not in applied:
                logger.info("Applying schema migration: v034_user_thesis_ledger...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS user_thesis_ledger (
                            id SERIAL PRIMARY KEY,
                            user_id VARCHAR(128) NOT NULL,
                            ticker VARCHAR(64) NOT NULL,
                            entry_type VARCHAR(32) NOT NULL,
                            failure_vector TEXT DEFAULT '',
                            decision VARCHAR(64) DEFAULT '',
                            rationale TEXT NOT NULL DEFAULT '',
                            current_price NUMERIC DEFAULT 0.0,
                            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE(user_id, ticker, entry_type)
                        );
                        CREATE INDEX IF NOT EXISTS idx_user_thesis_ledger_lookup ON user_thesis_ledger (user_id, ticker);
                        INSERT INTO schema_migrations (version) VALUES ('v034_user_thesis_ledger') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS user_thesis_ledger (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            entry_type TEXT NOT NULL,
                            failure_vector TEXT DEFAULT '',
                            decision TEXT DEFAULT '',
                            rationale TEXT NOT NULL DEFAULT '',
                            current_price REAL DEFAULT 0.0,
                            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE(user_id, ticker, entry_type)
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_thesis_ledger_lookup ON user_thesis_ledger (user_id, ticker);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (\'v034_user_thesis_ledger\') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v035: Strict Database-Level Payment Idempotency Constraint
            if "v035_credit_transactions_unique_payment_id_constraint" not in applied:
                logger.info("Applying schema migration: v035_credit_transactions_unique_payment_id_constraint...")
                if supabase_url:
                    cursor.execute("""
                        UPDATE credit_transactions
                        SET gateway_payment_id = NULL
                        WHERE gateway_payment_id = '' OR payment_gateway = 'admin_grant' OR gateway_payment_id LIKE 'grant_by_%';

                        CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                        ON credit_transactions(gateway_payment_id)
                        WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';

                        INSERT INTO schema_migrations (version) VALUES ('v035_credit_transactions_unique_payment_id_constraint') ON CONFLICT DO NOTHING;
                    """)
                else:
                    try:
                        cursor.execute("""
                            UPDATE credit_transactions
                            SET gateway_payment_id = NULL
                            WHERE gateway_payment_id = '' OR payment_gateway = 'admin_grant' OR gateway_payment_id LIKE 'grant_by_%';
                        """)
                        cursor.execute("""
                            CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_unique_payment_id
                            ON credit_transactions(gateway_payment_id)
                            WHERE gateway_payment_id IS NOT NULL AND gateway_payment_id != '';
                        """)
                    except Exception as e:
                        logger.warning("Migration v035 unique index notice: %s", e)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v035_credit_transactions_unique_payment_id_constraint') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v031_widen_sovereign_macro_columns: Widen Sovereign Macro Columns (period_label and indicator/metric names)
            if "v031_widen_sovereign_macro_columns" not in applied:
                logger.info("Applying schema migration: v031_widen_sovereign_macro_columns...")
                if supabase_url:
                    cursor.execute("""
                        DO $$
                        BEGIN
                            IF EXISTS (
                                SELECT 1 FROM information_schema.columns
                                WHERE table_name='sovereign_macro_rates' AND column_name='period_label'
                            ) THEN
                                ALTER TABLE sovereign_macro_rates ALTER COLUMN period_label TYPE VARCHAR(120);
                            END IF;
                            IF EXISTS (
                                SELECT 1 FROM information_schema.columns
                                WHERE table_name='sovereign_macro_rates' AND column_name='metric_name'
                            ) THEN
                                ALTER TABLE sovereign_macro_rates ALTER COLUMN metric_name TYPE VARCHAR(120);
                            END IF;
                            IF EXISTS (
                                SELECT 1 FROM information_schema.columns
                                WHERE table_name='sovereign_macro_rates' AND column_name='indicator_name'
                            ) THEN
                                ALTER TABLE sovereign_macro_rates ALTER COLUMN indicator_name TYPE VARCHAR(120);
                            END IF;
                        END $$;
                        INSERT INTO schema_migrations (version) VALUES ('v031_widen_sovereign_macro_columns') ON CONFLICT DO NOTHING;
                        INSERT INTO schema_migrations (version) VALUES ('v036_widen_sovereign_macro_columns') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v031_widen_sovereign_macro_columns') ON CONFLICT DO NOTHING;")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v036_widen_sovereign_macro_columns') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v037: Stateful Audit Remediation Ledger
            if "v037_audit_remediation_ledger" not in applied:
                logger.info("Applying schema migration: v037_audit_remediation_ledger...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS audit_remediation_ledger (
                            id SERIAL PRIMARY KEY,
                            finding_hash VARCHAR(64) UNIQUE NOT NULL,
                            category VARCHAR(64) NOT NULL,
                            invariant_name VARCHAR(128) NOT NULL,
                            title VARCHAR(255) NOT NULL,
                            description TEXT NOT NULL,
                            target_file_or_route VARCHAR(255) NOT NULL,
                            severity VARCHAR(16) NOT NULL,
                            status VARCHAR(32) NOT NULL DEFAULT 'OPEN',
                            verification_attempts INTEGER NOT NULL DEFAULT 1,
                            consecutive_failures INTEGER NOT NULL DEFAULT 1,
                            first_detected_at TIMESTAMPTZ DEFAULT now(),
                            last_verified_at TIMESTAMPTZ DEFAULT now(),
                            resolved_at TIMESTAMPTZ NULL,
                            remediation_notes TEXT,
                            finding_metadata_json TEXT
                        );
                        CREATE INDEX IF NOT EXISTS idx_remediation_status ON audit_remediation_ledger(status);
                        CREATE INDEX IF NOT EXISTS idx_remediation_hash ON audit_remediation_ledger(finding_hash);
                        INSERT INTO schema_migrations (version) VALUES ('v037_audit_remediation_ledger') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS audit_remediation_ledger (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            finding_hash TEXT UNIQUE NOT NULL,
                            category TEXT NOT NULL,
                            invariant_name TEXT NOT NULL,
                            title TEXT NOT NULL,
                            description TEXT NOT NULL,
                            target_file_or_route TEXT NOT NULL,
                            severity TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'OPEN',
                            verification_attempts INTEGER NOT NULL DEFAULT 1,
                            consecutive_failures INTEGER NOT NULL DEFAULT 1,
                            first_detected_at TEXT DEFAULT (datetime('now')),
                            last_verified_at TEXT DEFAULT (datetime('now')),
                            resolved_at TEXT NULL,
                            remediation_notes TEXT,
                            finding_metadata_json TEXT
                        );
                    """)
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_remediation_status ON audit_remediation_ledger(status);")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_remediation_hash ON audit_remediation_ledger(finding_hash);")
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v037_audit_remediation_ledger') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v038: Mutual Fund Holdings Deduplication & Unique Constituent Constraint
            if "v038_mf_holdings_unique_index" not in applied:
                logger.info("Applying schema migration: v038_mf_holdings_unique_index...")
                if supabase_url:
                    cursor.execute("""
                        DELETE FROM mutual_fund_holdings h
                        WHERE h.portfolio_date < (
                            SELECT MAX(h2.portfolio_date)
                            FROM mutual_fund_holdings h2
                            WHERE h2.scheme_code = h.scheme_code
                        );
                        DELETE FROM mutual_fund_holdings
                        WHERE id NOT IN (
                            SELECT MAX(id)
                            FROM mutual_fund_holdings
                            GROUP BY scheme_code, holding_type, identifier
                        );
                        CREATE UNIQUE INDEX IF NOT EXISTS uq_mf_holdings_scheme_type_ident
                            ON mutual_fund_holdings(scheme_code, holding_type, identifier);
                        INSERT INTO schema_migrations (version) VALUES ('v038_mf_holdings_unique_index') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        DELETE FROM mutual_fund_holdings
                        WHERE portfolio_date < (
                            SELECT MAX(h2.portfolio_date)
                            FROM mutual_fund_holdings h2
                            WHERE h2.scheme_code = mutual_fund_holdings.scheme_code
                        );
                    """)
                    cursor.execute("""
                        DELETE FROM mutual_fund_holdings
                        WHERE id NOT IN (
                            SELECT MAX(id)
                            FROM mutual_fund_holdings
                            GROUP BY scheme_code, holding_type, identifier
                        );
                    """)
                    cursor.execute("""
                        CREATE UNIQUE INDEX IF NOT EXISTS uq_mf_holdings_scheme_type_ident
                            ON mutual_fund_holdings(scheme_code, holding_type, identifier);
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v038_mf_holdings_unique_index') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v039: Persistent Equity Historical Price & 50-DMA Cache
            if "v039_equity_price_history_cache" not in applied:
                logger.info("Applying schema migration: v039_equity_price_history_cache...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS equity_price_history_cache (
                            ticker TEXT NOT NULL,
                            period TEXT NOT NULL,
                            candles_json TEXT NOT NULL,
                            source TEXT DEFAULT 'EXCHANGE_EOD',
                            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (ticker, period)
                        );
                        CREATE INDEX IF NOT EXISTS idx_eq_price_hist_updated
                            ON equity_price_history_cache(updated_at);
                        INSERT INTO schema_migrations (version) VALUES ('v039_equity_price_history_cache') ON CONFLICT DO NOTHING;
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS equity_price_history_cache (
                            ticker TEXT NOT NULL,
                            period TEXT NOT NULL,
                            candles_json TEXT NOT NULL,
                            source TEXT DEFAULT 'EXCHANGE_EOD',
                            updated_at TEXT DEFAULT (datetime('now')),
                            PRIMARY KEY (ticker, period)
                        );
                    """)
                    cursor.execute("""
                        CREATE INDEX IF NOT EXISTS idx_eq_price_hist_updated
                            ON equity_price_history_cache(updated_at);
                    """)
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES ('v039_equity_price_history_cache') ON CONFLICT DO NOTHING;")
                conn.commit()

            # Migration v043: P0 Durable Billing Order Intents & Admin Copilot Action Proposals
            if "v043_p0_billing_intents_and_admin_proposals" not in applied:
                logger.info("Applying schema migration: v043_p0_billing_intents_and_admin_proposals...")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS billing_order_intents (
                        order_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        user_email TEXT NOT NULL,
                        plan_id TEXT NOT NULL,
                        amount_paise INTEGER NOT NULL CHECK (amount_paise >= 100),
                        currency TEXT NOT NULL,
                        credits REAL NOT NULL CHECK (credits > 0),
                        is_simulated INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL CHECK (status IN ('CREATED', 'FULFILLED')),
                        gateway_payment_id TEXT UNIQUE,
                        invoice_number TEXT,
                        created_at_epoch BIGINT NOT NULL,
                        fulfilled_at_epoch BIGINT
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS admin_action_proposals (
                        proposal_id TEXT PRIMARY KEY,
                        actor_email TEXT NOT NULL,
                        action_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('PENDING', 'EXECUTED', 'EXPIRED')),
                        created_at_epoch BIGINT NOT NULL,
                        expires_at_epoch BIGINT NOT NULL,
                        consumed_at_epoch BIGINT
                    );
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_admin_proposals_actor ON admin_action_proposals(actor_email, status);"
                )
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v043_p0_billing_intents_and_admin_proposals') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v044: Immutable MF Disclosure Snapshots, Current Disclosure Pointer & Dossier Evidence Receipt
            if "v044_mf_disclosure_snapshots_and_evidence" not in applied:
                logger.info("Applying schema migration: v044_mf_disclosure_snapshots_and_evidence...")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS mf_disclosure_snapshots (
                        snapshot_id TEXT PRIMARY KEY,
                        scheme_code TEXT NOT NULL,
                        as_on_date TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_mf_snapshots_scheme_date
                        ON mf_disclosure_snapshots (scheme_code, as_on_date DESC);
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS mf_current_disclosures (
                        scheme_code TEXT PRIMARY KEY,
                        snapshot_id TEXT NOT NULL REFERENCES mf_disclosure_snapshots(snapshot_id),
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                if supabase_url:
                    cursor.execute(
                        "ALTER TABLE fund_forensic_dossiers ADD COLUMN IF NOT EXISTS evidence_receipt_json TEXT;"
                    )
                else:
                    cursor.execute("PRAGMA table_info(fund_forensic_dossiers);")
                    existing_ffd_cols = {c[1] for c in cursor.fetchall()}
                    if "evidence_receipt_json" not in existing_ffd_cols:
                        cursor.execute("ALTER TABLE fund_forensic_dossiers ADD COLUMN evidence_receipt_json TEXT;")
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v044_mf_disclosure_snapshots_and_evidence') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v045: Durable Paid Fund Audit Queue v2 (Split Lease vs SLA & Per-Instance Worker Capacity)
            if "v045_durable_fund_audit_queue_v2" not in applied:
                logger.info("Applying schema migration: v045_durable_fund_audit_queue_v2...")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS fund_audit_jobs (
                        job_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL REFERENCES user_accounts(id),
                        request_id TEXT NOT NULL,
                        quote_revision TEXT NOT NULL,
                        scheme_code TEXT NOT NULL,
                        snapshot_id TEXT NOT NULL,
                        scheme_json TEXT NOT NULL,
                        deep_dive INTEGER NOT NULL CHECK (deep_dive IN (0, 1)),
                        credits_charged INTEGER NOT NULL CHECK (credits_charged >= 0),
                        status TEXT NOT NULL CHECK (status IN ('QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')),
                        deadline BIGINT NOT NULL,
                        queue_expires_at BIGINT NOT NULL,
                        claim_lease_expires_at BIGINT,
                        job_deadline_at BIGINT NOT NULL,
                        settled_at BIGINT,
                        delivery_policy_version TEXT NOT NULL DEFAULT 'fund-audit-sla-v2',
                        created_at BIGINT NOT NULL,
                        worker_token TEXT,
                        error_message TEXT,
                        dossier_json TEXT,
                        UNIQUE (user_id, request_id)
                    );
                """)
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_fund_audit_active_owner_scheme
                        ON fund_audit_jobs (user_id, scheme_code)
                        WHERE status IN ('QUEUED', 'PROCESSING');
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fund_audit_queue ON fund_audit_jobs (status, deadline, created_at);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fund_audit_jobs_owner ON fund_audit_jobs (user_id, created_at DESC);"
                )
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS fund_audit_items (
                        job_id TEXT NOT NULL REFERENCES fund_audit_jobs(job_id) ON DELETE CASCADE,
                        ticker TEXT NOT NULL,
                        layer INTEGER NOT NULL CHECK (layer IN (1, 2)),
                        status TEXT NOT NULL CHECK (status IN ('PENDING', 'DELIVERED', 'REFUNDED')),
                        report_revision TEXT,
                        settled_at BIGINT,
                        PRIMARY KEY (job_id, layer, ticker)
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS fund_audit_worker_health (
                        worker_type TEXT PRIMARY KEY,
                        touched_at BIGINT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS fund_audit_worker_instances (
                        worker_id TEXT PRIMARY KEY,
                        worker_type TEXT NOT NULL DEFAULT 'paid',
                        touched_at BIGINT NOT NULL,
                        active_claims INTEGER NOT NULL DEFAULT 0 CHECK (active_claims >= 0),
                        max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK (max_concurrency >= 1),
                        max_queue_depth INTEGER NOT NULL DEFAULT 8 CHECK (max_queue_depth >= 1)
                    );
                """)
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v045_durable_fund_audit_queue_v2') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v046: Payment Event Receipts & Credit Settlement Operations Ledger
            if "v046_payment_receipts_and_settlement_ledger" not in applied:
                logger.info("Applying schema migration: v046_payment_receipts_and_settlement_ledger...")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS payment_event_receipts (
                        provider TEXT NOT NULL,
                        event_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        payment_id TEXT,
                        order_id TEXT,
                        signature_verified INTEGER NOT NULL CHECK (signature_verified = 1),
                        payload_sha256 TEXT NOT NULL,
                        received_at BIGINT NOT NULL,
                        processed_status TEXT NOT NULL,
                        PRIMARY KEY (provider, event_id)
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS credit_settlement_operations (
                        operation_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        operation_type TEXT NOT NULL CHECK (
                            operation_type IN (
                                'PAYMENT_CAPTURE_CREDIT',
                                'AUDIT_RESERVE',
                                'AUDIT_REFUND',
                                'ADMIN_GRANT',
                                'DIRECT_UNLOCK'
                            )
                        ),
                        credits_delta REAL NOT NULL,
                        balance_after REAL NOT NULL,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        payment_id TEXT,
                        order_id TEXT,
                        job_id TEXT,
                        line_key TEXT,
                        actor_id TEXT,
                        reason_code TEXT,
                        metadata_json TEXT,
                        created_at BIGINT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_op_payment_capture
                        ON credit_settlement_operations (payment_id)
                        WHERE operation_type = 'PAYMENT_CAPTURE_CREDIT' AND payment_id IS NOT NULL;
                """)
                cursor.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_op_job_item_refund
                        ON credit_settlement_operations (job_id, line_key)
                        WHERE operation_type = 'AUDIT_REFUND' AND job_id IS NOT NULL AND line_key IS NOT NULL;
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_credit_op_admin_target_24h
                        ON credit_settlement_operations (user_id, created_at DESC)
                        WHERE operation_type = 'ADMIN_GRANT';
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_credit_op_admin_actor_24h
                        ON credit_settlement_operations (actor_id, created_at DESC)
                        WHERE operation_type = 'ADMIN_GRANT';
                """)
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v046_payment_receipts_and_settlement_ledger') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v047: Dedicated Terminal Market Observation Tables (Surviving Catalogue Refreshes)
            if "v047_terminal_market_observations" not in applied:
                logger.info("Applying schema migration: v047_terminal_market_observations...")
                if supabase_url:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS debt_quote_observations (
                            id SERIAL PRIMARY KEY,
                            isin TEXT NOT NULL REFERENCES corporate_debt_securities(isin) ON DELETE CASCADE,
                            ytm_pct REAL NOT NULL,
                            as_of TEXT NOT NULL,
                            source_url TEXT NOT NULL,
                            years_to_maturity REAL,
                            clean_price REAL,
                            accrued_interest REAL,
                            settlement_date TEXT,
                            recorded_at TEXT NOT NULL,
                            UNIQUE (isin, as_of, source_url)
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS instrument_metric_observations (
                            id SERIAL PRIMARY KEY,
                            instrument_id TEXT NOT NULL,
                            asset_class TEXT NOT NULL,
                            measure_type TEXT NOT NULL,
                            value_pct REAL NOT NULL,
                            unit TEXT NOT NULL DEFAULT '%',
                            as_of TEXT NOT NULL,
                            source_name TEXT NOT NULL,
                            source_url TEXT,
                            methodology_version TEXT NOT NULL DEFAULT 'terminal-v2',
                            recorded_at TEXT NOT NULL,
                            UNIQUE (instrument_id, asset_class, measure_type, as_of, source_name)
                        );
                    """)
                else:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS debt_quote_observations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            isin TEXT NOT NULL REFERENCES corporate_debt_securities(isin) ON DELETE CASCADE,
                            ytm_pct REAL NOT NULL,
                            as_of TEXT NOT NULL,
                            source_url TEXT NOT NULL,
                            years_to_maturity REAL,
                            clean_price REAL,
                            accrued_interest REAL,
                            settlement_date TEXT,
                            recorded_at TEXT NOT NULL,
                            UNIQUE (isin, as_of, source_url)
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS instrument_metric_observations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            instrument_id TEXT NOT NULL,
                            asset_class TEXT NOT NULL,
                            measure_type TEXT NOT NULL,
                            value_pct REAL NOT NULL,
                            unit TEXT NOT NULL DEFAULT '%',
                            as_of TEXT NOT NULL,
                            source_name TEXT NOT NULL,
                            source_url TEXT,
                            methodology_version TEXT NOT NULL DEFAULT 'terminal-v2',
                            recorded_at TEXT NOT NULL,
                            UNIQUE (instrument_id, asset_class, measure_type, as_of, source_name)
                        );
                    """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_debt_quote_obs_latest
                        ON debt_quote_observations (isin, as_of DESC);
                """)
                cursor.execute("""
                    CREATE INDEX IF NOT EXISTS idx_inst_metric_obs_latest
                        ON instrument_metric_observations (instrument_id, asset_class, measure_type, as_of DESC);
                """)
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v047_terminal_market_observations') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v048: Additive Column Contract Reconciliation for Pre-Existing Draft v1 Tables on PostgreSQL
            if "v048_reconcile_v2_column_contracts" not in applied:
                logger.info("Applying schema migration: v048_reconcile_v2_column_contracts...")
                if supabase_url:
                    def _pg_table_cols(table_name: str) -> set[str]:
                        cursor.execute(
                            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s;",
                            (table_name,),
                        )
                        return {r[0] for r in cursor.fetchall()}

                    wh_cols = _pg_table_cols("fund_audit_worker_health")
                    if "worker_name" in wh_cols and "worker_type" not in wh_cols:
                        cursor.execute(
                            "ALTER TABLE fund_audit_worker_health RENAME COLUMN worker_name TO worker_type;"
                        )

                    faj_cols = _pg_table_cols("fund_audit_jobs")
                    if "allow_deep_dive" in faj_cols and "deep_dive" not in faj_cols:
                        cursor.execute(
                            "ALTER TABLE fund_audit_jobs RENAME COLUMN allow_deep_dive TO deep_dive;"
                        )
                    if "credits_reserved" in faj_cols and "credits_charged" not in faj_cols:
                        cursor.execute(
                            "ALTER TABLE fund_audit_jobs RENAME COLUMN credits_reserved TO credits_charged;"
                        )
                    cursor.execute(
                        "ALTER TABLE fund_audit_jobs ADD COLUMN IF NOT EXISTS scheme_json TEXT NOT NULL DEFAULT '{}';"
                    )
                    if "portfolio_date" in faj_cols:
                        cursor.execute("ALTER TABLE fund_audit_jobs ALTER COLUMN portfolio_date DROP NOT NULL;")
                    if "updated_at" in faj_cols:
                        cursor.execute("ALTER TABLE fund_audit_jobs ALTER COLUMN updated_at DROP NOT NULL;")
                    cursor.execute("ALTER TABLE fund_audit_jobs DROP CONSTRAINT IF EXISTS fund_audit_jobs_status_check;")
                    cursor.execute(
                        "ALTER TABLE fund_audit_jobs ADD CONSTRAINT fund_audit_jobs_status_check CHECK (status IN ('QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED'));"
                    )
                    cursor.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_fund_audit_active_owner_scheme ON fund_audit_jobs (user_id, scheme_code) WHERE status IN ('QUEUED', 'PROCESSING');"
                    )
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS idx_fund_audit_queue ON fund_audit_jobs (status, deadline, created_at);"
                    )
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS idx_fund_audit_jobs_owner ON fund_audit_jobs (user_id, created_at DESC);"
                    )

                    fai_cols = _pg_table_cols("fund_audit_items")
                    if "target_id" in fai_cols and "ticker" not in fai_cols:
                        cursor.execute("ALTER TABLE fund_audit_items RENAME COLUMN target_id TO ticker;")
                    cursor.execute(
                        "ALTER TABLE fund_audit_items ADD COLUMN IF NOT EXISTS layer INTEGER NOT NULL DEFAULT 1;"
                    )
                    if "line_key" in fai_cols:
                        cursor.execute("ALTER TABLE fund_audit_items DROP CONSTRAINT IF EXISTS fund_audit_items_pkey;")
                        cursor.execute("ALTER TABLE fund_audit_items ALTER COLUMN line_key DROP NOT NULL;")
                    if "item_type" in fai_cols:
                        cursor.execute("ALTER TABLE fund_audit_items DROP CONSTRAINT IF EXISTS fund_audit_items_item_type_check;")
                        cursor.execute("ALTER TABLE fund_audit_items ALTER COLUMN item_type DROP NOT NULL;")
                    if "credits" in fai_cols:
                        cursor.execute("ALTER TABLE fund_audit_items ALTER COLUMN credits DROP NOT NULL;")
                    cursor.execute("ALTER TABLE fund_audit_items DROP CONSTRAINT IF EXISTS fund_audit_items_status_check;")
                    cursor.execute(
                        "ALTER TABLE fund_audit_items ADD CONSTRAINT fund_audit_items_status_check CHECK (status IN ('PENDING', 'DELIVERED', 'REFUNDED'));"
                    )
                    cursor.execute(
                        "SELECT 1 FROM pg_constraint WHERE conrelid = 'fund_audit_items'::regclass AND conname = 'fund_audit_items_pkey';"
                    )
                    if not cursor.fetchone():
                        cursor.execute(
                            "ALTER TABLE fund_audit_items ADD CONSTRAINT fund_audit_items_pkey PRIMARY KEY (job_id, layer, ticker);"
                        )

                    dqo_cols = _pg_table_cols("debt_quote_observations")
                    cursor.execute("ALTER TABLE debt_quote_observations ADD COLUMN IF NOT EXISTS id SERIAL;")
                    for old_c, new_c in (
                        ("quoted_ytm_pct", "ytm_pct"),
                        ("quoted_ytm_as_of", "as_of"),
                        ("quoted_ytm_source", "source_url"),
                        ("quoted_years_to_maturity", "years_to_maturity"),
                        ("imported_at", "recorded_at"),
                    ):
                        if old_c in dqo_cols and new_c not in dqo_cols:
                            cursor.execute(f"ALTER TABLE debt_quote_observations RENAME COLUMN {old_c} TO {new_c};")
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS idx_debt_quote_obs_latest ON debt_quote_observations (isin, as_of DESC);"
                    )

                    imo_cols = _pg_table_cols("instrument_metric_observations")
                    cursor.execute("ALTER TABLE instrument_metric_observations ADD COLUMN IF NOT EXISTS id SERIAL;")
                    for old_c, new_c in (
                        ("value_num", "value_pct"),
                        ("observation_date", "as_of"),
                        ("source_ref", "source_name"),
                    ):
                        if old_c in imo_cols and new_c not in imo_cols:
                            cursor.execute(
                                f"ALTER TABLE instrument_metric_observations RENAME COLUMN {old_c} TO {new_c};"
                            )
                    cursor.execute("ALTER TABLE instrument_metric_observations ADD COLUMN IF NOT EXISTS source_url TEXT;")
                    if "value_num" in imo_cols:
                        cursor.execute(
                            "ALTER TABLE instrument_metric_observations DROP CONSTRAINT IF EXISTS instrument_metric_observations_pkey;"
                        )
                        cursor.execute(
                            "ALTER TABLE instrument_metric_observations ADD CONSTRAINT instrument_metric_observations_pkey PRIMARY KEY (id);"
                        )
                    cursor.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_inst_metric_obs_key ON instrument_metric_observations (instrument_id, asset_class, measure_type, as_of, source_name);"
                    )
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS idx_inst_metric_obs_latest ON instrument_metric_observations (instrument_id, asset_class, measure_type, as_of DESC);"
                    )

                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v048_reconcile_v2_column_contracts') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v049: Fixed Savings, Term Deposits, Statutory Small Savings & Retirement Universe
            if "v049_fixed_savings_and_deposit_universe" not in applied:
                logger.info("Applying schema migration: v049_fixed_savings_and_deposit_universe...")
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS savings_instruments (
                        instrument_id TEXT PRIMARY KEY,
                        scheme_name TEXT NOT NULL,
                        category TEXT NOT NULL,
                        issuer_name TEXT NOT NULL,
                        issuer_ticker TEXT,
                        issuer_type TEXT NOT NULL,
                        sovereign_backed INTEGER NOT NULL DEFAULT 0,
                        dicgc_insured INTEGER NOT NULL DEFAULT 0,
                        dicgc_limit_inr REAL NOT NULL DEFAULT 0.0,
                        credit_rating TEXT NOT NULL DEFAULT 'UNRATED',
                        base_rate_pct REAL NOT NULL,
                        senior_citizen_bonus_bps REAL NOT NULL DEFAULT 0.0,
                        rate_type TEXT NOT NULL DEFAULT 'FIXED',
                        floating_benchmark TEXT,
                        floating_spread_bps REAL NOT NULL DEFAULT 0.0,
                        compounding_freq TEXT NOT NULL DEFAULT 'QUARTERLY',
                        payout_options_json TEXT NOT NULL DEFAULT '["CUMULATIVE"]',
                        tenure_min_months INTEGER NOT NULL DEFAULT 0,
                        tenure_max_months INTEGER NOT NULL DEFAULT 0,
                        lock_in_months INTEGER NOT NULL DEFAULT 0,
                        premature_exit_rule TEXT,
                        min_investment_inr REAL NOT NULL DEFAULT 500.0,
                        max_investment_inr REAL,
                        tax_section_80c_eligible INTEGER NOT NULL DEFAULT 0,
                        interest_taxability TEXT NOT NULL DEFAULT 'SLAB_TAXABLE',
                        maturity_taxability TEXT NOT NULL DEFAULT 'EXEMPT',
                        tds_applicable INTEGER NOT NULL DEFAULT 0,
                        tds_threshold_regular_inr REAL NOT NULL DEFAULT 0.0,
                        tds_threshold_senior_inr REAL NOT NULL DEFAULT 0.0,
                        effective_from TEXT NOT NULL,
                        next_review_date TEXT,
                        source_authority TEXT NOT NULL,
                        source_url TEXT NOT NULL,
                        notes_json TEXT NOT NULL DEFAULT '{}',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL,
                        override_epoch INTEGER NOT NULL DEFAULT 0,
                        active_observation_id TEXT
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS savings_rate_observations (
                        observation_id TEXT PRIMARY KEY,
                        instrument_id TEXT NOT NULL,
                        base_rate_pct REAL NOT NULL,
                        senior_citizen_bonus_bps REAL NOT NULL DEFAULT 0.0,
                        effective_from TEXT NOT NULL,
                        effective_to TEXT,
                        revision_seq INTEGER NOT NULL DEFAULT 1,
                        rate_circular_ref TEXT NOT NULL DEFAULT '',
                        source_authority TEXT NOT NULL,
                        source_url TEXT NOT NULL,
                        material_terms_hash TEXT NOT NULL DEFAULT '',
                        terms_snapshot_json TEXT NOT NULL DEFAULT '{}',
                        change_reason TEXT NOT NULL DEFAULT 'INITIAL_SEED',
                        observation_status TEXT NOT NULL DEFAULT 'ACTIVE',
                        origin_db TEXT NOT NULL DEFAULT 'local',
                        observed_at TEXT NOT NULL,
                        superseded_at TEXT,
                        superseded_by_observation_id TEXT,
                        evidence_sha256 TEXT
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS tax_rule_registry (
                        rule_version TEXT PRIMARY KEY,
                        finance_act_label TEXT NOT NULL,
                        effective_from TEXT NOT NULL,
                        effective_to TEXT,
                        rules_json TEXT NOT NULL,
                        source_authority TEXT NOT NULL,
                        source_url TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS savings_override_audit_log (
                        override_id TEXT PRIMARY KEY,
                        instrument_id TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        override_reason TEXT NOT NULL,
                        override_epoch INTEGER NOT NULL,
                        prior_observation_id TEXT,
                        prior_effective_from TEXT,
                        prior_rate_pct REAL,
                        replacement_observation_id TEXT NOT NULL,
                        replacement_effective_from TEXT NOT NULL,
                        replacement_rate_pct REAL NOT NULL,
                        dependent_updates_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL
                    );
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_savings_instruments_cat ON savings_instruments(category, is_active);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_savings_instruments_ticker ON savings_instruments(issuer_ticker);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_savings_rate_obs_inst ON savings_rate_observations(instrument_id, effective_from DESC, revision_seq DESC);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_savings_rate_obs_sched ON savings_rate_observations(observation_status, effective_from);"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_savings_override_audit_inst ON savings_override_audit_log(instrument_id, override_epoch DESC);"
                )
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v049_fixed_savings_and_deposit_universe') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v050: Non-destructive reconciliation of legacy v049 draft tables (retains legacy tables for rollback)
            if "v050_reconcile_savings_observations_and_table_names" not in applied:
                logger.info("Applying schema migration: v050_reconcile_savings_observations_and_table_names...")
                from core.db.savings import reconcile_savings_schema_and_legacy_tables

                reconcile_savings_schema_and_legacy_tables(cursor, is_pg=bool(supabase_url))
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v050_reconcile_savings_observations_and_table_names') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v051: Globally unique observation_id PK, future-rate status, material terms hash & override audit log
            if "v051_savings_global_observation_ids_and_override_audit" not in applied:
                logger.info("Applying schema migration: v051_savings_global_observation_ids_and_override_audit...")
                from core.db.savings import reconcile_savings_schema_and_legacy_tables

                reconcile_savings_schema_and_legacy_tables(cursor, is_pg=bool(supabase_url))
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v051_savings_global_observation_ids_and_override_audit') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v052: Learned BSE scrip aliases move from git-tracked dynamic_aliases.json into the database
            if "v052_learned_scrip_aliases" not in applied:
                logger.info("Applying schema migration: v052_learned_scrip_aliases...")
                from core.db.scrip_aliases import create_learned_aliases_table, import_legacy_aliases

                create_learned_aliases_table(cursor, is_pg=bool(supabase_url))
                imported = import_legacy_aliases(cursor, is_pg=bool(supabase_url))
                logger.info("v052: imported %d legacy scrip aliases", imported)
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v052_learned_scrip_aliases') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v053: digest_dispatches.edition_kind (MARKET_CLOSE 19:30 IST / FUND_NAV 07:30 IST emails)
            if "v053_digest_dispatch_edition_kind" not in applied:
                logger.info("Applying schema migration: v053_digest_dispatch_edition_kind...")
                from core.db.digest import ensure_digest_edition_kind_column

                ensure_digest_edition_kind_column(cursor, is_pg=bool(supabase_url))
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v053_digest_dispatch_edition_kind') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v054: per-recipient mailer events (delivery/bounce/complaint/open), 90-day retention totals, pause fields
            if "v054_digest_recipient_events" not in applied:
                logger.info("Applying schema migration: v054_digest_recipient_events...")
                from core.db.digest import ensure_digest_tracking_tables

                ensure_digest_tracking_tables(cursor, is_pg=bool(supabase_url))
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v054_digest_recipient_events') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            # Migration v055: sovereign provenance columns (security_name/source_ref/source/observed_date) + RBI ingest log
            if "v055_sovereign_provenance" not in applied:
                logger.info("Applying schema migration: v055_sovereign_provenance...")
                from core.db.sovereign import ensure_sovereign_provenance_columns

                ensure_sovereign_provenance_columns(cursor, is_pg=bool(supabase_url))
                cursor.execute(
                    "INSERT INTO schema_migrations (version) VALUES ('v055_sovereign_provenance') ON CONFLICT DO NOTHING;"
                )
                conn.commit()

            _DB_INITIALIZED = True
            _INITIALIZED_DBS.add(target_key)
        except Exception as e:
            logger.error(f"Error during init_db migrations: {e}")
            raise
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception as cur_err:
                    logger.debug("Failed closing cursor in init_db: %s", cur_err)
            try:
                conn.close()
            except Exception as close_err:
                logger.debug("Failed closing connection in init_db: %s", close_err)
