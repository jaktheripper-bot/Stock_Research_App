"""
User Accounts, Credit Ledgers, and Monetization Persistence Module.

Provides dual-bound (PostgreSQL/SQLite) atomic transactions for:
- User profile retrieval and creation (linked to Supabase Auth UUIDs or emails)
- Credit balance queries and atomic usage deduction
- Top-up transaction records and subscription status tracking
- Audit ledger of credit consumption per ticker and action
"""

import time
import uuid
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple

from core.db.connection import (
    get_db_connection,
    get_placeholder,
    init_db,
    IST,
    now_ist_iso,
    is_postgres_connection,
)
from core.db.reports import _format_timestamp
from core.presentation.formatters import _coerce_datetime

logger = logging.getLogger("equity_research.core.db.users")


def get_or_create_user(
    user_id: str,
    email: str,
    full_name: str = "",
    avatar_url: str = ""
) -> Dict[str, Any]:
    """
    Retrieves or creates a user account.
    Upon new account creation, grants 2.0 welcome research credits and logs an initial ledger event.
    """
    if not user_id or not email:
        return {}

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    clean_email = email.strip().lower()
    clean_id = str(user_id).strip()

    try:
        # Check if user exists by ID or email
        cursor.execute(f"SELECT id, email, full_name, avatar_url, credits_balance, subscription_tier, subscription_expires_at, created_at, last_login_at FROM user_accounts WHERE id = {p} OR email = {p} LIMIT 1;", (clean_id, clean_email))
        row = cursor.fetchone()
        if row:
            db_id = row[0]
            # Check if this user ever received welcome credits
            cursor.execute(f"SELECT COUNT(*) FROM credit_transactions WHERE user_id = {p} AND pack_type = 'WELCOME_GRANT';", (db_id,))
            grant_row = cursor.fetchone()
            grant_count = grant_row[0] if grant_row else 0
            current_bal = float(row[4] or 0.0)

            if grant_count == 0 and current_bal < 2.0:
                # First-time welcome grant
                initial_credits = 2.0
                cursor.execute(f"UPDATE user_accounts SET credits_balance = credits_balance + {p} WHERE id = {p};", (initial_credits, db_id))
                tx_id = f"tx_welcome_{db_id[:12]}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
                cursor.execute(
                    f"""
                    INSERT INTO credit_transactions (id, user_id, customer_email, amount_inr, credits_added, payment_gateway, status, pack_type, invoice_number)
                    VALUES ({p}, {p}, {p}, 0.0, {p}, 'system_grant', 'success', 'WELCOME_GRANT', {p});
                    """,
                    (tx_id, db_id, clean_email, initial_credits, f"INV-WELCOME-{int(time.time())}-{uuid.uuid4().hex[:4].upper()}")
                )
                cursor.execute(
                    f"""
                    INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
                    VALUES ({p}, 'PLATFORM', 'WELCOME_GRANT', 0.0, {p});
                    """,
                    (db_id, current_bal + initial_credits)
                )
                conn.commit()

            # Refresh updated row
            cursor.execute(f"SELECT id, email, full_name, avatar_url, credits_balance, subscription_tier, subscription_expires_at, created_at, last_login_at FROM user_accounts WHERE id = {p};", (db_id,))
            updated_row = cursor.fetchone() or row
            return _format_user_record(updated_row)

        # Create new user with 2 Welcome Credits
        initial_credits = 2.0
        cursor.execute(
            f"""
            INSERT INTO user_accounts (id, email, full_name, avatar_url, credits_balance, subscription_tier, created_at, last_login_at)
            VALUES ({p}, {p}, {p}, {p}, {p}, 'free', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
            """,
            (clean_id, clean_email, full_name, avatar_url, initial_credits)
        )

        # Log welcome grant transaction
        tx_id = f"tx_welcome_{clean_id[:12]}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        cursor.execute(
            f"""
            INSERT INTO credit_transactions (id, user_id, customer_email, amount_inr, credits_added, payment_gateway, status, pack_type, invoice_number)
            VALUES ({p}, {p}, {p}, 0.0, {p}, 'system_grant', 'success', 'WELCOME_GRANT', {p});
            """,
            (tx_id, clean_id, clean_email, initial_credits, f"INV-WELCOME-{int(time.time())}-{uuid.uuid4().hex[:4].upper()}")
        )

        # Log initial ledger entry
        cursor.execute(
            f"""
            INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
            VALUES ({p}, 'PLATFORM', 'WELCOME_GRANT', 0.0, {p});
            """,
            (clean_id, initial_credits)
        )
        conn.commit()

        logger.info(f"Created new user account: {clean_email} ({clean_id}) with {initial_credits} welcome credits.")
        return {
            "id": clean_id,
            "email": clean_email,
            "full_name": full_name or clean_email.split("@")[0],
            "avatar_url": avatar_url,
            "credits_balance": initial_credits,
            "subscription_tier": "free",
            "subscription_expires_at": None,
            "is_pro": False,
            "created_at": datetime.now(IST).strftime("%d-%b-%Y %H:%M IST"),
            "last_login_at": datetime.now(IST).strftime("%d-%b-%Y %H:%M IST")
        }
    except Exception as e:
        logger.error(f"Error in get_or_create_user for {email}: {e}")
        try:
            conn.rollback()
        except Exception as rb_err:
            logger.debug(f"Rollback failed: {rb_err}")
        return {}
    finally:
        cursor.close()
        conn.close()


def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves user profile and credit balance by user ID."""
    if not user_id:
        return None
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        cursor.execute(
            f"SELECT id, email, full_name, avatar_url, credits_balance, subscription_tier, subscription_expires_at, created_at, last_login_at FROM user_accounts WHERE id = {p};",
            (str(user_id).strip(),)
        )
        row = cursor.fetchone()
        return _format_user_record(row) if row else None
    except Exception as e:
        logger.error(f"Error fetching user by ID {user_id}: {e}")
        return None
    finally:
        cursor.close()
        conn.close()


def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """Retrieves user profile and credit balance by email address."""
    if not email:
        return None
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        cursor.execute(
            f"SELECT id, email, full_name, avatar_url, credits_balance, subscription_tier, subscription_expires_at, created_at, last_login_at FROM user_accounts WHERE email = {p};",
            (email.strip().lower(),)
        )
        row = cursor.fetchone()
        return _format_user_record(row) if row else None
    except Exception as e:
        logger.error(f"Error fetching user by email {email}: {e}")
        return None
    finally:
        cursor.close()
        conn.close()


def get_user_credits_balance(user_id: str) -> float:
    """Returns the current credit balance of the user (or 0.0 if not found)."""
    user = get_user_by_id(user_id)
    return float(user.get("credits_balance", 0.0)) if user else 0.0


# Backward-compatible and shorthand alias
get_user_credits = get_user_credits_balance


class CreditDeductionResult(tuple):
    """
    Dual tuple/dict result for atomic credit deduction.
    - Unpacks as 3-tuple: (success: bool, new_balance: float, message: str)
    - Supports dictionary key access: res["success"], res["error"], res["credits_balance"], res["message"]
    - Supports dictionary methods: res.get(...), res.keys(), res.values(), res.items()
    - Evaluates boolean truthiness directly: bool(res) == res["success"]
    - Exports cleanly to dictionary: res.to_dict()
    """
    def __new__(cls, success: bool, credits_balance: float, message: str, error: Optional[str] = None, **kwargs):
        return super().__new__(cls, (bool(success), float(credits_balance), str(message)))

    def __init__(self, success: bool, credits_balance: float, message: str, error: Optional[str] = None, **kwargs):
        self._dict = {
            "success": bool(success),
            "credits_balance": float(credits_balance),
            "message": str(message),
            "error": error if error is not None else (None if success else str(message)),
            **kwargs,
        }

    def __getitem__(self, item):
        if isinstance(item, str):
            return self._dict[item]
        return super().__getitem__(item)

    @property
    def success(self) -> bool:
        return bool(self._dict["success"])

    @property
    def credits_balance(self) -> float:
        return float(self._dict["credits_balance"])

    @property
    def message(self) -> str:
        return str(self._dict["message"])

    @property
    def error(self) -> Optional[str]:
        return self._dict["error"]

    def get(self, key, default=None):
        return self._dict.get(key, default)

    def __contains__(self, key):
        return key in self._dict

    def __bool__(self):
        return bool(self._dict["success"])

    def keys(self):
        return self._dict.keys()

    def values(self):
        return self._dict.values()

    def items(self):
        return self._dict.items()

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._dict)


def deduct_user_credits(
    user_id: str,
    ticker: Any = "GENERAL",
    action_type: str = "DEEP_DIVE_UNLOCK",
    amount: float = 1.0,
    **kwargs
) -> CreditDeductionResult:
    """
    Atomically checks balance and deducts credits for an action.
    Guards against race conditions and double-spending across PostgreSQL and SQLite.
    Handles Pro subscription entitlements (e.g. unlimited price & filing refreshes and PDF exports).
    Returns CreditDeductionResult, unpacking as (success: bool, new_balance: float, message: str)
    and allowing dict access (res["success"], res["error"], res["credits_balance"]).
    """
    if not user_id:
        return CreditDeductionResult(False, 0.0, "Authentication required to perform this action.", error="AUTH_REQUIRED")

    # Shorthand parameter handling: deduct_user_credits(user_id, amount, action_type)
    if isinstance(ticker, (int, float)):
        amount = float(ticker)
        action_type = str(action_type or "CREDIT_DEDUCTION")
        ticker = kwargs.get("ticker_symbol", "GENERAL")

    clean_ticker = str(ticker or "GENERAL").strip().upper()

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    clean_id = str(user_id).strip()

    try:
        cursor.execute(
            f"SELECT id, credits_balance, subscription_tier, subscription_expires_at FROM user_accounts WHERE id = {p};",
            (clean_id,)
        )
        row = cursor.fetchone()
        if not row:
            return CreditDeductionResult(False, 0.0, "User account not found.", error="USER_NOT_FOUND")

        current_balance = float(row[1] or 0.0)
        sub_tier = (row[2] or "free").lower()
        sub_expires = row[3]

        is_pro_active = False
        if sub_tier in ("pro_monthly", "pro_annual"):
            if sub_expires is None:
                is_pro_active = True
            else:
                now = datetime.now(IST)
                exp_dt = _coerce_datetime(sub_expires)
                is_pro_active = exp_dt > now if exp_dt is not None else True

        # Pro Tier Entitlements: Price & Filing updates & PDF exports are uncapped / free
        if is_pro_active and action_type in ("SURGICAL_REFRESH", "PDF_EXPORT"):
            cursor.execute(
                f"""
                INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
                VALUES ({p}, {p}, {p}, 0.0, {p});
                """,
                (clean_id, clean_ticker, action_type, current_balance)
            )
            conn.commit()
            return CreditDeductionResult(True, current_balance, "Action covered under active Pro subscription (0 credits consumed).")

        # Atomic Credit Deduction: Single atomic SQL update directly gates deduction.
        # Eradicates Python-level check-then-act race conditions (natively prevents negative balances).
        cost = float(amount)
        now_iso = now_ist_iso()
        use_pg = is_postgres_connection(conn)

        if use_pg:
            cursor.execute(
                """
                UPDATE user_accounts
                SET credits_balance = ROUND((credits_balance - %s)::numeric, 2),
                    updated_at = %s
                WHERE id = %s AND credits_balance >= %s
                RETURNING credits_balance;
                """,
                (cost, now_iso, clean_id, cost),
            )
        else:
            cursor.execute(
                """
                UPDATE user_accounts
                SET credits_balance = ROUND(credits_balance - ?, 2),
                    updated_at = ?
                WHERE id = ? AND credits_balance >= ?
                RETURNING credits_balance;
                """,
                (cost, now_iso, clean_id, cost),
            )

        updated_row = cursor.fetchone()
        if not updated_row:
            # Atomic update returned 0 rows (credits_balance < cost or user_id not found).
            # Abort transaction immediately with rollback.
            conn.rollback()
            cursor.execute(f"SELECT credits_balance FROM user_accounts WHERE id = {p};", (clean_id,))
            latest_row = cursor.fetchone()
            latest_balance = float(latest_row[0] or 0.0) if latest_row else 0.0
            from core.billing.switch import purchases_enabled  # local: core.billing imports core.db
            return CreditDeductionResult(
                False,
                latest_balance,
                f"Insufficient research credits ({latest_balance:.1f} available, {cost:.2f} required). "
                + ("Please top up via UPI/Card." if purchases_enabled() else "Ask for more credits from the contact page."),
                error="INSUFFICIENT_CREDITS"
            )

        new_balance = float(updated_row[0])

        cursor.execute(
            f"""
            INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
            VALUES ({p}, {p}, {p}, {p}, {p});
            """,
            (clean_id, clean_ticker, action_type, cost, new_balance)
        )
        conn.commit()
        logger.info(f"Deducted {cost} credits from {clean_id} for {action_type} on {clean_ticker}. New balance: {new_balance}")
        return CreditDeductionResult(True, new_balance, f"Success: {cost:.2f} credit(s) consumed. Remaining balance: {new_balance:.1f}.")
    except Exception as e:
        logger.error(f"Error deducting credits for user {user_id}: {e}")
        try:
            conn.rollback()
        except Exception as rb_err:
            logger.debug(f"Rollback failed: {rb_err}")
        return CreditDeductionResult(False, 0.0, f"Database transaction error: {e}", error="DATABASE_ERROR")
    finally:
        cursor.close()
        conn.close()


def get_credit_transaction_by_gateway_id(payment_id: Optional[str] = None, order_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Returns an existing credit transaction record by gateway_payment_id or gateway_order_id."""
    if not payment_id and not order_id:
        return None
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        clauses = []
        params = []
        if payment_id:
            clauses.append(f"gateway_payment_id = {p}")
            params.append(str(payment_id).strip())
        if order_id:
            clauses.append(f"gateway_order_id = {p}")
            params.append(str(order_id).strip())
        cursor.execute(
            f"SELECT id, user_id, amount_inr, credits_added, status, invoice_number, gateway_order_id, gateway_payment_id "
            f"FROM credit_transactions WHERE ({' OR '.join(clauses)}) AND status = 'success' LIMIT 1;",
            tuple(params)
        )
        row = cursor.fetchone()
        if row:
            return {
                "id": row[0],
                "user_id": row[1],
                "amount_inr": row[2],
                "credits_added": row[3],
                "status": row[4],
                "invoice_number": row[5],
                "gateway_order_id": row[6],
                "gateway_payment_id": row[7]
            }
        return None
    except Exception as e:
        logger.error(f"Error fetching transaction by gateway id: {e}")
        return None
    finally:
        cursor.close()
        conn.close()


def add_user_credits(
    user_id: str,
    amount_inr: float,
    credits_added: Any = None,
    pack_type: str = "DEFAULT",
    gateway_order_id: Optional[str] = None,
    gateway_payment_id: Optional[str] = None,
    status: str = "success",
    invoice_number: Optional[str] = None,
    email: Optional[str] = None,
    **kwargs
) -> Tuple[bool, float]:
    """
    Records a payment transaction and credits research units or upgrades the subscription tier.
    Enforces atomic idempotency so duplicate gateway_payment_id or gateway_order_id cannot double-credit.
    Returns (success: bool, new_balance: float).
    """
    if not user_id:
        return False, 0.0

    # Flexible shorthand parameter handling:
    # If caller passes add_user_credits(uid, credits, "pack_name", email=...)
    if isinstance(credits_added, str):
        pack_type = credits_added
        credits_added = float(amount_inr)
        amount_inr = 0.0
    elif credits_added is None:
        credits_added = float(amount_inr)
        amount_inr = 0.0
    else:
        credits_added = float(credits_added)

    init_db()
    clean_id = str(user_id).strip()
    if not get_user_by_id(clean_id):
        user_email = (email or f"{clean_id}@stockresearch.ai").strip().lower()
        get_or_create_user(clean_id, user_email, "Guest Investor")

    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        cursor.execute(f"SELECT credits_balance, subscription_tier FROM user_accounts WHERE id = {p};", (clean_id,))
        row = cursor.fetchone()
        if not row:
            return False, 0.0

        current_balance = float(row[0] or 0.0)

        # Normalize gateway identifiers (empty strings converted to NULL/None)
        clean_payment_id = str(gateway_payment_id).strip() if gateway_payment_id else None
        if clean_payment_id == "":
            clean_payment_id = None
        clean_order_id = str(gateway_order_id).strip() if gateway_order_id else None
        if clean_order_id == "":
            clean_order_id = None

        # Atomic Idempotency Check: Reject replay of existing successful payment or order
        if (clean_payment_id or clean_order_id) and status == "success":
            conditions = []
            params = []
            if clean_payment_id:
                conditions.append(f"gateway_payment_id = {p}")
                params.append(clean_payment_id)
            if clean_order_id:
                conditions.append(f"gateway_order_id = {p}")
                params.append(clean_order_id)
            cursor.execute(
                f"SELECT id, status, credits_added, invoice_number FROM credit_transactions WHERE ({' OR '.join(conditions)}) AND status = 'success';",
                tuple(params)
            )
            existing_tx = cursor.fetchone()
            if existing_tx:
                logger.warning(
                    f"Idempotent payment replay detected for user {clean_id}: "
                    f"gateway_payment_id={clean_payment_id}, gateway_order_id={clean_order_id}. "
                    f"Existing tx_id={existing_tx[0]}. Preserving current balance {current_balance}."
                )
                return True, current_balance

        credits_to_add = float(credits_added)
        new_balance = round(current_balance + credits_to_add, 2)
        tx_id = f"tx_{int(time.time())}_{clean_id[:8]}_{uuid.uuid4().hex[:6]}"
        inv_num = invoice_number or f"INV-{int(time.time())}-{uuid.uuid4().hex[:4].upper()}"

        # Fetch user profile to enrich invoice
        cursor.execute(f"SELECT email, full_name FROM user_accounts WHERE id = {p};", (clean_id,))
        acc_info = cursor.fetchone()
        cust_email = acc_info[0] if acc_info else f"{clean_id}@stockresearch.ai"
        cust_name = acc_info[1] if acc_info else "Investor"

        # Unregistered independent software tool: zero GST tax breakdown
        amt = float(amount_inr)
        if amt > 0:
            base_amt = round(amt, 2)
            gst_amt = 0.0
        else:
            base_amt = 0.0
            gst_amt = 0.0

        # Determine gateway and simulation flag
        is_simulation_order = bool(
            (clean_order_id and clean_order_id.startswith(("order_sim_", "order_test_"))) or
            (clean_payment_id and clean_payment_id.startswith(("pay_sim_", "pay_test_")))
        )
        effective_gateway = "simulation" if is_simulation_order else "razorpay"

        # Insert Transaction with complete tax & customer audit trail.
        # Strict database-level uniqueness constraint natively blocks duplicate payment replays.
        try:
            cursor.execute(
                f"""
                INSERT INTO credit_transactions (
                    id, user_id, amount_inr, credits_added, payment_gateway,
                    gateway_order_id, gateway_payment_id, status, pack_type, invoice_number,
                    customer_email, customer_name, base_amount_inr, tax_gst_inr, sac_code
                )
                VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, '');
                """,
                (tx_id, clean_id, amt, credits_to_add, effective_gateway, clean_order_id, clean_payment_id, status, pack_type, inv_num, cust_email, cust_name, base_amt, gst_amt)
            )
        except Exception as e:
            err_str = str(e).lower()
            if any(token in err_str for token in ("unique", "duplicate", "idx_credit_tx_unique_payment_id", "integrity")):
                conn.rollback()
                logger.warning(
                    f"Payment replay blocked at disk level via UNIQUE constraint: "
                    f"gateway_payment_id={clean_payment_id}, user={clean_id}. Preserving balance {current_balance}."
                )
                return True, current_balance

            logger.debug("Fallback inserting credit transaction without detailed invoice columns: %s", e)
            # Fallback for earlier schema if columns not yet committed
            try:
                cursor.execute(
                    f"""
                    INSERT INTO credit_transactions (id, user_id, amount_inr, credits_added, payment_gateway, gateway_order_id, gateway_payment_id, status, pack_type, invoice_number)
                    VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p});
                    """,
                    (tx_id, clean_id, amt, credits_to_add, effective_gateway, clean_order_id, clean_payment_id, status, pack_type, inv_num)
                )
            except Exception as fb_err:
                fb_str = str(fb_err).lower()
                if any(token in fb_str for token in ("unique", "duplicate", "idx_credit_tx_unique_payment_id", "integrity")):
                    conn.rollback()
                    logger.warning(
                        f"Payment replay blocked at disk level in fallback via UNIQUE constraint: "
                        f"gateway_payment_id={clean_payment_id}, user={clean_id}. Preserving balance {current_balance}."
                    )
                    return True, current_balance
                raise fb_err

        # Handle Subscriptions (Pro Monthly / Annual) — stack onto remaining active window if renewing early
        normalized_pack = pack_type.upper()
        now_dt = datetime.now(IST)
        base_exp_dt = now_dt
        if "PRO_MONTHLY" in normalized_pack or "PRO_ANNUAL" in normalized_pack:
            try:
                cursor.execute(f"SELECT subscription_expires_at FROM user_accounts WHERE id = {p};", (clean_id,))
                exp_row = cursor.fetchone()
                raw_exp = exp_row[0] if exp_row and len(exp_row) > 0 else None
                if raw_exp:
                    parsed_exp = raw_exp if isinstance(raw_exp, datetime) else datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
                    if parsed_exp.tzinfo is None:
                        parsed_exp = parsed_exp.replace(tzinfo=IST)
                    if parsed_exp > now_dt:
                        base_exp_dt = parsed_exp
            except Exception as exp_parse_err:
                logger.debug("Subscription expiry stack lookup notice for %s: %s", clean_id, exp_parse_err)

        if "PRO_MONTHLY" in normalized_pack:
            exp_date = base_exp_dt + timedelta(days=30)
            cursor.execute(
                f"UPDATE user_accounts SET credits_balance = {p}, subscription_tier = 'pro_monthly', subscription_expires_at = {p} WHERE id = {p};",
                (new_balance, exp_date.isoformat(), clean_id)
            )
        elif "PRO_ANNUAL" in normalized_pack:
            exp_date = base_exp_dt + timedelta(days=365)
            cursor.execute(
                f"UPDATE user_accounts SET credits_balance = {p}, subscription_tier = 'pro_annual', subscription_expires_at = {p} WHERE id = {p};",
                (new_balance, exp_date.isoformat(), clean_id)
            )
        else:
            cursor.execute(
                f"UPDATE user_accounts SET credits_balance = {p} WHERE id = {p};",
                (new_balance, clean_id)
            )

        # Record Ledger Event
        cursor.execute(
            f"""
            INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
            VALUES ({p}, 'BILLING', {p}, {p}, {p});
            """,
            (clean_id, f"TOPUP_{pack_type}", -credits_to_add, new_balance)
        )

        conn.commit()
        logger.info(f"Added {credits_to_add} credits to user {clean_id} (Pack: {pack_type}, INR: ₹{amt}). New balance: {new_balance}")
        return True, new_balance
    except Exception as e:
        logger.error(f"Error adding credits to user {user_id}: {e}")
        try:
            conn.rollback()
        except Exception as rb_err:
            logger.debug(f"Rollback failed: {rb_err}")
        return False, 0.0
    finally:
        cursor.close()
        conn.close()


def get_all_billables(
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    exclude_tests: bool = True,
    days: Optional[int] = None,
    start_date: Any = None,
    end_date: Any = None,
) -> List[Dict[str, Any]]:
    """
    Retrieves all purchases, invoices, and returns for administrative billing audit.
    Includes tax breakdown (Base + GST 18%), SAC code, and gateway IDs.
    Filters out synthetic test orders by default and respects optional date-window filters.
    """
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        where_conditions = []
        params = []
        if status and str(status).strip().lower() != "all":
            where_conditions.append(f"t.status = {p}")
            params.append(str(status).strip().lower())
        if days is not None or (start_date and end_date):
            from core.db.telemetry import _build_telemetry_time_filter, get_supabase_url
            supabase_url = get_supabase_url()
            time_filter = _build_telemetry_time_filter(
                supabase_url,
                days=days,
                start_date=start_date,
                end_date=end_date,
                exclude_tests=False,
            )
            where_conditions.append(f"({time_filter.replace('timestamp', 't.created_at')})")
        if exclude_tests:
            from core.db.telemetry import get_admin_emails
            admin_emails = get_admin_emails()
            admin_emails_sql = ", ".join(f"'{e}'" for e in sorted(admin_emails)) if admin_emails else "'admin@moatnomics.com'"
            where_conditions.append(
                f"(t.customer_email IS NULL OR ("
                f"t.customer_email NOT LIKE '%@example.com' "
                f"AND t.customer_email NOT LIKE '%@test.com' "
                f"AND t.customer_email NOT LIKE '%@pytest.com' "
                f"AND t.customer_email NOT LIKE 'test_%' "
                f"AND LOWER(t.customer_email) NOT IN ({admin_emails_sql})"
                f"))"
            )
            where_conditions.append(
                "(t.user_id IS NULL OR ("
                "t.user_id NOT LIKE 'test_%' "
                "AND t.user_id NOT LIKE 'usr_test_%' "
                "AND t.user_id NOT IN ('guest_web_user', 'testclient', 'test_admin', 'test_user', 'admin', 'adm_owner_primary', 'adm_owner_lyndon')"
                "))"
            )
            where_conditions.append("(t.gateway_order_id IS NULL OR (t.gateway_order_id NOT LIKE 'order_test_%' AND t.gateway_order_id NOT LIKE 'order_sim_%' AND t.gateway_order_id NOT LIKE 'test_%'))")
            where_conditions.append("(t.gateway_payment_id IS NULL OR (t.gateway_payment_id NOT LIKE 'pay_test_%' AND t.gateway_payment_id NOT LIKE 'pay_sim_%'))")
            where_conditions.append("t.payment_gateway != 'simulation'")

        where_clause = f"WHERE {' AND '.join(where_conditions)}" if where_conditions else ""

        safe_limit = max(1, min(int(limit or 100), 1000))
        safe_offset = max(0, int(offset or 0))
        query = f"""
            SELECT 
                t.id, t.user_id, t.amount_inr, t.credits_added, t.payment_gateway,
                t.gateway_order_id, t.gateway_payment_id, t.status, t.pack_type, t.invoice_number,
                t.created_at,
                COALESCE(t.customer_email, u.email, t.user_id) as email,
                COALESCE(t.customer_name, u.full_name, 'Investor') as name,
                COALESCE(t.base_amount_inr, 0.0),
                COALESCE(t.tax_gst_inr, 0.0),
                COALESCE(t.sac_code, ''),
                COALESCE(t.refund_amount_inr, 0.0),
                t.refund_reason,
                t.gateway_refund_id,
                t.refunded_at
            FROM credit_transactions t
            LEFT JOIN user_accounts u ON t.user_id = u.id
            {where_clause}
            ORDER BY t.created_at DESC
            LIMIT {safe_limit} OFFSET {safe_offset};
        """
        if params:
            cursor.execute(query, tuple(params))
        else:
            cursor.execute(query)
        rows = cursor.fetchall()
        billables = []
        for r in rows:
            amt = float(r[2] or 0.0)
            base = float(r[13] or 0.0)
            gst = float(r[14] or 0.0)
            if amt > 0 and base == 0.0 and gst == 0.0:
                base = round(amt, 2)
                gst = 0.0

            # Classify transaction nature (Verified Cash vs Free Token Grant vs Simulation)
            g_ord = (r[5] or "").lower()
            g_pay = (r[6] or "").lower()
            gw = (r[4] or "").lower()
            pack = (r[8] or "").upper()
            st = (r[7] or "success").lower()

            if "sim" in g_ord or "sim" in g_pay or gw == "simulation" or "order_test" in g_ord:
                nature = "SIMULATION"
                nature_label = "🧪 Sandbox Test"
            elif pack == "WELCOME_GRANT" or (amt == 0.0 and (gw in ("system_grant", "admin_grant") or "grant" in pack or "free" in pack)):
                nature = "FREE_GRANT"
                nature_label = "🎁 Free Grant (₹0)"
            elif amt > 0 and st in ("success", "paid"):
                nature = "VERIFIED_PAID"
                nature_label = "💳 Paid Order"
            else:
                nature = "PROMO"
                nature_label = "🎟️ Free Token"

            billables.append({
                "id": r[0],
                "user_id": r[1],
                "amount_inr": amt,
                "credits_added": float(r[3] or 0.0),
                "gateway": r[4] or "razorpay",
                "gateway_order_id": r[5] or "",
                "gateway_payment_id": r[6] or "",
                "status": st,
                "pack_type": r[8],
                "invoice_number": r[9] or f"INV-{r[0]}",
                "date": _format_timestamp(r[10]),
                "customer_email": r[11],
                "customer_name": r[12],
                "base_amount_inr": base,
                "tax_gst_inr": gst,
                "sac_code": r[15] or "",
                "refund_amount_inr": float(r[16] or 0.0),
                "refund_reason": r[17] or "",
                "gateway_refund_id": r[18] or "",
                "refunded_at": _format_timestamp(r[19]) if r[19] else None,
                "nature": nature,
                "nature_label": nature_label,
            })
        return billables
    except Exception as e:
        logger.error(f"Error fetching all billables: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


def get_revenue_analytics_summary(days: int = None, start_date = None, end_date = None, exclude_tests: bool = True) -> Dict[str, Any]:
    """
    Computes revenue summary, GST collected, returns/refunds,
    and circulating credit liabilities across a selectable time window.
    Strictly distinguishes genuine, bank-cleared revenue (Razorpay)
    from promotional welcome grants, free test tokens, and sandbox checkout simulations.
    """
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    from core.db.telemetry import _build_telemetry_time_filter, get_supabase_url
    supabase_url = get_supabase_url()

    summary = {
        "gross_revenue_inr": 0.0,
        "net_revenue_inr": 0.0,
        "tax_gst_collected_inr": 0.0,
        "refunded_amount_inr": 0.0,
        "paid_orders_count": 0,
        "paid_credits_issued": 0.0,
        "refunded_orders_count": 0,
        "welcome_grants_count": 0,
        "free_credits_issued": 0.0,
        "credits_in_circulation": 0.0,
        "active_subscribers_count": 0
    }

    try:
        time_filter = _build_telemetry_time_filter(supabase_url, days=days, start_date=start_date, end_date=end_date, exclude_tests=False)
        time_filter_tx = time_filter.replace("timestamp", "created_at")
        if exclude_tests:
            from core.db.telemetry import get_admin_emails
            admin_emails = get_admin_emails()
            admin_emails_sql = ", ".join(f"'{e}'" for e in sorted(admin_emails)) if admin_emails else "'admin@moatnomics.com'"
            time_filter_tx += (
                f" AND (customer_email IS NULL OR ("
                f"     customer_email NOT LIKE '%@example.com'"
                f" AND customer_email NOT LIKE '%@test.com'"
                f" AND customer_email NOT LIKE '%@pytest.com'"
                f" AND customer_email NOT LIKE 'test_%'"
                f" AND LOWER(customer_email) NOT IN ({admin_emails_sql})"
                f"))"
                f" AND (user_id IS NULL OR ("
                f"     user_id NOT LIKE 'test_%'"
                f" AND user_id NOT LIKE 'usr_test_%'"
                f" AND user_id NOT IN ('guest_web_user', 'testclient', 'test_admin', 'test_user', 'admin', 'adm_owner_primary', 'adm_owner_lyndon')"
                f"))"
                f" AND (gateway_order_id IS NULL OR ("
                f"     gateway_order_id NOT LIKE 'order_test_%'"
                f" AND gateway_order_id NOT LIKE 'order_sim_%'"
                f" AND gateway_order_id NOT LIKE 'test_%'"
                f"))"
                f" AND (gateway_payment_id IS NULL OR ("
                f"     gateway_payment_id NOT LIKE 'pay_test_%'"
                f" AND gateway_payment_id NOT LIKE 'pay_sim_%'"
                f"))"
                f" AND payment_gateway != 'simulation'"
            )

        # 1. Total paid revenue, GST, order count, and separate paid vs free token accounting
        cursor.execute(f"""
            SELECT 
                COUNT(CASE WHEN amount_inr > 0 AND status = 'success' 
                           AND payment_gateway != 'simulation'
                           AND (gateway_payment_id IS NULL OR (gateway_payment_id NOT LIKE 'pay_sim_%' AND gateway_payment_id NOT LIKE 'pay_test_%'))
                           AND (gateway_order_id IS NULL OR (gateway_order_id NOT LIKE 'order_sim_%' AND gateway_order_id NOT LIKE 'order_test_%'))
                           THEN 1 END) as paid_orders,
                COALESCE(SUM(CASE WHEN amount_inr > 0 AND status = 'success' 
                           AND payment_gateway != 'simulation'
                           AND (gateway_payment_id IS NULL OR (gateway_payment_id NOT LIKE 'pay_sim_%' AND gateway_payment_id NOT LIKE 'pay_test_%'))
                           AND (gateway_order_id IS NULL OR (gateway_order_id NOT LIKE 'order_sim_%' AND gateway_order_id NOT LIKE 'order_test_%'))
                           THEN amount_inr ELSE 0 END), 0.0) as gross_rev,
                COUNT(CASE WHEN status IN ('refunded', 'reversed') THEN 1 END) as refund_count,
                COALESCE(SUM(refund_amount_inr), 0.0) as refund_sum,
                COUNT(CASE WHEN pack_type = 'WELCOME_GRANT' 
                           OR (amount_inr = 0 AND (payment_gateway = 'system_grant' OR pack_type LIKE '%GRANT%' OR pack_type LIKE '%FREE%'))
                           THEN 1 END) as welcome_grants,
                COALESCE(SUM(CASE WHEN pack_type = 'WELCOME_GRANT' 
                           OR (amount_inr = 0 AND (payment_gateway = 'system_grant' OR pack_type LIKE '%GRANT%' OR pack_type LIKE '%FREE%'))
                           THEN credits_added ELSE 0 END), 0.0) as free_credits,
                COALESCE(SUM(CASE WHEN amount_inr > 0 AND status = 'success' 
                           AND payment_gateway != 'simulation'
                           AND (gateway_payment_id IS NULL OR (gateway_payment_id NOT LIKE 'pay_sim_%' AND gateway_payment_id NOT LIKE 'pay_test_%'))
                           AND (gateway_order_id IS NULL OR (gateway_order_id NOT LIKE 'order_sim_%' AND gateway_order_id NOT LIKE 'order_test_%'))
                           THEN credits_added ELSE 0 END), 0.0) as paid_credits
            FROM credit_transactions
            WHERE {time_filter_tx};
        """)
        row = cursor.fetchone()
        if row:
            gross = float(row[1] or 0.0)
            refund_sum = float(row[3] or 0.0)
            summary["paid_orders_count"] = int(row[0] or 0)
            summary["gross_revenue_inr"] = gross
            summary["refunded_orders_count"] = int(row[2] or 0)
            summary["refunded_amount_inr"] = refund_sum
            summary["welcome_grants_count"] = int(row[4] or 0)
            summary["free_credits_issued"] = float(row[5] or 0.0)
            summary["paid_credits_issued"] = float(row[6] or 0.0)

            # Honest Cash Accounting: Net collections = Gross paid orders minus refunds (Platform is independent, not GST registered)
            summary["net_revenue_inr"] = round(max(0.0, gross - refund_sum), 2)
            summary["net_inflow_inr"] = summary["net_revenue_inr"]
            summary["tax_gst_collected_inr"] = 0.0

        # 2. Credits in circulation across all users (unearned revenue liability)
        try:
            user_where = ""
            if exclude_tests:
                from core.db.telemetry import get_admin_emails
                admin_emails = get_admin_emails()
                admin_emails_sql = ", ".join(f"'{e}'" for e in sorted(admin_emails)) if admin_emails else "'admin@moatnomics.com'"
                user_where = (
                    f"WHERE email NOT LIKE '%@example.com' "
                    f"  AND email NOT LIKE '%@test.com' "
                    f"  AND email NOT LIKE '%@pytest.com' "
                    f"  AND email NOT LIKE 'test_%' "
                    f"  AND email NOT LIKE 'admin@%' "
                    f"  AND id NOT LIKE 'test_%' "
                    f"  AND id NOT LIKE 'usr_test_%' "
                    f"  AND id NOT LIKE 'adm_%' "
                    f"  AND id NOT IN ('guest_web_user', 'test_user', 'testclient', 'test_admin', 'admin', 'adm_owner_primary', 'adm_owner_lyndon') "
                    f"  AND LOWER(email) NOT IN ({admin_emails_sql})"
                )
            cursor.execute(f"SELECT SUM(credits_balance), COUNT(CASE WHEN subscription_tier IN ('pro_monthly', 'pro_annual') THEN 1 END) FROM user_accounts {user_where};")
            c_row = cursor.fetchone()
            if c_row:
                summary["credits_in_circulation"] = float(c_row[0] or 0.0)
                summary["active_subscribers_count"] = int(c_row[1] or 0)
        except Exception as circ_err:
            logger.debug(f"Credits in circulation query notice: {circ_err}")

    except Exception as e:
        logger.error(f"Error computing revenue analytics summary: {e}")
    finally:
        cursor.close()
        conn.close()

    return summary


def process_refund(
    transaction_id: Optional[str] = None,
    refund_amount: Optional[float] = None,
    reason: str = "Customer requested return within policy",
    admin_notes: str = "",
    gateway_order_id: Optional[str] = None,
    user_email: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Processes a return / refund for an existing purchase transaction.
    - Accepts `transaction_id` or `gateway_order_id` (matches `id`, `gateway_order_id`, `gateway_payment_id`, or `invoice_number`)
    - Sets transaction status to 'refunded' with immutable audit fields
    - Deducts the equivalent credits from the user's credit balance
    - Logs a reversal ledger entry for SEBI / accounting audit trail
    """
    target_ref = str(transaction_id or gateway_order_id or "").strip()
    if not target_ref:
        return False, "Transaction ID or Gateway Order ID required."

    if user_email and f"User: {user_email}" not in admin_notes:
        admin_notes = f"{admin_notes} | User: {user_email}".strip(" |")

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        # 1. Try matching by gateway_order_id, gateway_payment_id, or invoice_number first (all VARCHAR)
        cursor.execute(
            f"""
            SELECT id, user_id, amount_inr, credits_added, status, invoice_number
            FROM credit_transactions
            WHERE gateway_order_id = {p} OR gateway_payment_id = {p} OR invoice_number = {p}
            ORDER BY created_at DESC LIMIT 1;
            """,
            (target_ref, target_ref, target_ref),
        )
        tx = cursor.fetchone()

        # 2. If not found and target_ref is numeric, try matching primary key `id`
        if not tx and target_ref.isdigit():
            cursor.execute(
                f"SELECT id, user_id, amount_inr, credits_added, status, invoice_number FROM credit_transactions WHERE id = {p};",
                (int(target_ref),),
            )
            tx = cursor.fetchone()

        if not tx:
            return False, f"Transaction {target_ref} not found."

        tx_pk = tx[0]
        if tx[4] == "refunded":
            return False, f"Transaction {target_ref} is already marked as refunded."

        user_id = tx[1]
        orig_amount = float(tx[2] or 0.0)
        credits_to_reverse = float(tx[3] or 0.0)
        actual_refund_amt = float(refund_amount) if refund_amount is not None else orig_amount

        # Update credit_transactions
        cursor.execute(
            f"""
            UPDATE credit_transactions
            SET status = 'refunded',
                refund_amount_inr = {p},
                refund_reason = {p},
                refunded_at = CURRENT_TIMESTAMP
            WHERE id = {p};
            """,
            (actual_refund_amt, f"{reason} | Notes: {admin_notes}", tx_pk)
        )

        # Adjust user balance
        cursor.execute(f"SELECT credits_balance FROM user_accounts WHERE id = {p};", (user_id,))
        u_row = cursor.fetchone()
        current_bal = float(u_row[0] or 0.0) if u_row else 0.0
        new_bal = max(0.0, round(current_bal - credits_to_reverse, 2))

        cursor.execute(f"UPDATE user_accounts SET credits_balance = {p} WHERE id = {p};", (new_bal, user_id))

        # Log reversal entry in credit_usage_ledger
        cursor.execute(
            f"""
            INSERT INTO credit_usage_ledger (user_id, ticker, action_type, credits_consumed, balance_after)
            VALUES ({p}, 'BILLING', 'REFUND_REVERSAL', {p}, {p});
            """,
            (user_id, credits_to_reverse, new_bal)
        )

        conn.commit()
        logger.info(f"Processed refund for tx {target_ref} (id={tx_pk}, User: {user_id}, Amount: ₹{actual_refund_amt}). Adjusted balance: {new_bal}")
        return True, f"Successfully processed refund of ₹{actual_refund_amt:.2f} for Invoice {tx[5]}. Reversal ledger committed."
    except Exception as e:
        logger.error(f"Error processing refund for {target_ref}: {e}")
        try:
            conn.rollback()
        except Exception as rb_err:
            logger.debug(f"Rollback failed: {rb_err}")
        return False, f"Database error during refund: {e}"
    finally:
        cursor.close()
        conn.close()



def get_user_transactions(user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Retrieves recent credit purchase transactions for a user."""
    if not user_id:
        return []
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    safe_limit = max(1, min(int(limit or 20), 500))
    try:
        cursor.execute(
            f"""
            SELECT id, amount_inr, credits_added, payment_gateway, gateway_payment_id, status, pack_type, invoice_number, created_at
            FROM credit_transactions
            WHERE user_id = {p}
            ORDER BY created_at DESC
            LIMIT {p};
            """,
            (str(user_id).strip(), safe_limit)
        )
        rows = cursor.fetchall()
        return [
            {
                "id": r[0],
                "amount_inr": float(r[1]),
                "credits_added": float(r[2]),
                "gateway": r[3],
                "payment_id": r[4],
                "status": r[5],
                "pack_type": r[6],
                "invoice_number": r[7],
                "date": _format_timestamp(r[8])
            }
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error fetching user transactions for {user_id}: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


def get_user_usage_history(user_id: str, limit: int = 30) -> List[Dict[str, Any]]:
    """Retrieves credit consumption ledger history for a user."""
    if not user_id:
        return []
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    safe_limit = max(1, min(int(limit or 30), 500))
    try:
        cursor.execute(
            f"""
            SELECT ticker, action_type, credits_consumed, balance_after, created_at
            FROM credit_usage_ledger
            WHERE user_id = {p}
            ORDER BY created_at DESC
            LIMIT {p};
            """,
            (str(user_id).strip(), safe_limit)
        )
        rows = cursor.fetchall()
        return [
            {
                "ticker": r[0],
                "action": r[1],
                "credits_consumed": float(r[2]),
                "balance_after": float(r[3]),
                "date": _format_timestamp(r[4])
            }
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error fetching usage ledger for {user_id}: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


def _format_user_record(row) -> Dict[str, Any]:
    """Helper to convert a database row into a structured user profile dictionary."""
    sub_tier = (row[5] or "free").lower()
    sub_expires = row[6]
    is_pro = False
    if sub_tier in ("pro_monthly", "pro_annual"):
        if sub_expires is None:
            is_pro = True
        else:
            now = datetime.now(IST)
            exp_dt = _coerce_datetime(sub_expires)
            is_pro = exp_dt > now if exp_dt is not None else True

    return {
        "id": row[0],
        "email": row[1],
        "full_name": row[2] or row[1].split("@")[0],
        "avatar_url": row[3] or "",
        "credits_balance": float(row[4] or 0.0),
        "subscription_tier": sub_tier,
        "subscription_expires_at": _format_timestamp(sub_expires) if sub_expires else None,
        "is_pro": is_pro,
        "created_at": _format_timestamp(row[7]),
        "last_login_at": _format_timestamp(row[8])
    }


def is_ticker_unlocked_for_user(user_id: str, ticker: str) -> bool:
    """
    Checks if a user has unlocked the deep-dive intelligence tier for a specific ticker.
    Returns True if:
    1. User has an active Pro subscription (pro_monthly or pro_annual).
    2. User has an explicit entry in user_unlocked_dossiers.
    3. User has a recorded unlock or full synthesis event in credit_usage_ledger.
    """
    if not user_id or not ticker:
        return False

    clean_id = str(user_id).strip()
    clean_ticker_sym = str(ticker).strip().upper()

    user = get_user_by_id(clean_id)
    if not user:
        return False

    if user.get("is_pro"):
        return True

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        # Check explicit unlock record
        cursor.execute(
            f"SELECT id FROM user_unlocked_dossiers WHERE user_id = {p} AND ticker = {p} LIMIT 1;",
            (clean_id, clean_ticker_sym)
        )
        if cursor.fetchone():
            return True

        # Check credit usage ledger for prior deep dive unlock or synthesis
        cursor.execute(
            f"SELECT id FROM credit_usage_ledger WHERE user_id = {p} AND ticker = {p} AND action_type IN ('DEEP_DIVE_UNLOCK', 'FULL_SYNTHESIS') LIMIT 1;",
            (clean_id, clean_ticker_sym)
        )
        if cursor.fetchone():
            return True

        return False
    except Exception as e:
        logger.error(f"Error checking unlock status for user {user_id} on {ticker}: {e}")
        return False
    finally:
        cursor.close()
        conn.close()


def unlock_ticker_for_user(
    user_id: str,
    ticker: str,
    amount: float = 1.0,
    cost: Optional[float] = None,
    **kwargs
) -> CreditDeductionResult:
    """
    Atomically deducts 1 credit and unlocks the deep-dive tier for a ticker.
    Idempotent: if already unlocked, returns True immediately without deducting credits.
    Returns CreditDeductionResult, unpacking cleanly as (success, new_balance, message)
    and supporting dictionary access (e.g. r.get("success"), r.get("already_unlocked")).
    """
    if cost is not None:
        amount = float(cost)

    if not user_id:
        return CreditDeductionResult(False, 0.0, "Authentication required to unlock deep-dive.", error="AUTH_REQUIRED", already_unlocked=False)

    clean_id = str(user_id).strip()
    clean_ticker_sym = str(ticker).strip().upper()

    if is_ticker_unlocked_for_user(clean_id, clean_ticker_sym):
        current_bal = get_user_credits_balance(clean_id)
        return CreditDeductionResult(True, current_bal, f"Deep-dive for {clean_ticker_sym} is already unlocked.", already_unlocked=True)

    # Deduct 1 credit atomically
    deduction = deduct_user_credits(
        user_id=clean_id,
        ticker=clean_ticker_sym,
        action_type="DEEP_DIVE_UNLOCK",
        amount=amount
    )
    ok, new_balance, msg = deduction
    if not ok:
        return CreditDeductionResult(False, new_balance, msg, error="INSUFFICIENT_CREDITS", already_unlocked=False)

    # Record in user_unlocked_dossiers
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()

    try:
        cursor.execute(
            f"INSERT INTO user_unlocked_dossiers (user_id, ticker) VALUES ({p}, {p}) ON CONFLICT (user_id, ticker) DO NOTHING;",
            (clean_id, clean_ticker_sym)
        )
        conn.commit()
        logger.info(f"Recorded dossier unlock for user {clean_id} on {clean_ticker_sym}")
        return CreditDeductionResult(True, new_balance, f"Successfully unlocked deep-dive for {clean_ticker_sym}.", already_unlocked=False)
    except Exception as e:
        logger.error(f"Error recording user unlock dossier {clean_id}/{clean_ticker_sym}: {e}")
        return CreditDeductionResult(True, new_balance, f"Successfully unlocked deep-dive for {clean_ticker_sym}.", already_unlocked=False)
    finally:
        cursor.close()
        conn.close()


def get_user_unlocked_tickers(user_id: str) -> List[str]:
    """Returns list of tickers unlocked by this user."""
    if not user_id:
        return []
    clean_id = str(user_id).strip()
    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        cursor.execute(
            f"SELECT DISTINCT ticker FROM user_unlocked_dossiers WHERE user_id = {p};",
            (clean_id,)
        )
        return [row[0] for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error fetching unlocked tickers for {clean_id}: {e}")
        return []
    finally:
        cursor.close()
        conn.close()


def save_user_thesis_entry(
    user_id: str,
    ticker: str,
    entry_type: str,
    failure_vector: str = "",
    decision: str = "",
    rationale: str = "",
    current_price: float = 0.0
) -> bool:
    """
    Saves or updates a confidential countercase or thesis checkpoint entry scoped strictly to a user_id and ticker.
    """
    clean_uid = str(user_id or "").strip()
    clean_sym = str(ticker or "").strip().upper()
    clean_type = str(entry_type or "").strip().upper()
    if not clean_uid or clean_uid == "guest_web_user" or not clean_sym or not clean_type:
        return False

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        cursor.execute(
            f"""
            INSERT INTO user_thesis_ledger (user_id, ticker, entry_type, failure_vector, decision, rationale, current_price, updated_at)
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id, ticker, entry_type) DO UPDATE SET
                failure_vector = excluded.failure_vector,
                decision = excluded.decision,
                rationale = excluded.rationale,
                current_price = excluded.current_price,
                updated_at = CURRENT_TIMESTAMP;
            """,
            (clean_uid, clean_sym, clean_type, str(failure_vector or "").strip(), str(decision or "").strip(), str(rationale or "").strip(), float(current_price or 0.0))
        )
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error saving confidential thesis entry for {clean_uid}/{clean_sym}: {e}")
        return False
    finally:
        cursor.close()
        conn.close()


def get_user_thesis_entries(user_id: str, ticker: str) -> Dict[str, Dict[str, Any]]:
    """
    Retrieves confidential thesis entries (COUNTERCASE, THESIS_CHECKPOINT) for the authenticated user and ticker.
    Never returns entries for unauthenticated or guest users.
    """
    clean_uid = str(user_id or "").strip()
    clean_sym = str(ticker or "").strip().upper()
    if not clean_uid or clean_uid == "guest_web_user" or not clean_sym:
        return {}

    init_db()
    conn = get_db_connection()
    cursor = conn.cursor()
    p = get_placeholder()
    try:
        cursor.execute(
            f"""
            SELECT entry_type, failure_vector, decision, rationale, current_price, updated_at
            FROM user_thesis_ledger
            WHERE user_id = {p} AND ticker = {p};
            """,
            (clean_uid, clean_sym)
        )
        out: Dict[str, Dict[str, Any]] = {}
        for row in cursor.fetchall():
            etype = str(row[0] or "").strip().upper()
            out[etype] = {
                "entry_type": etype,
                "failure_vector": row[1] or "",
                "decision": row[2] or "",
                "rationale": row[3] or "",
                "current_price": float(row[4] or 0.0),
                "updated_at": str(row[5] or "")[:16],
            }
        return out
    except Exception as e:
        logger.error(f"Error fetching confidential thesis entries for {clean_uid}/{clean_sym}: {e}")
        return {}
    finally:
        cursor.close()
        conn.close()


