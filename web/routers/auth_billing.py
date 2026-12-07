"""Authentication, Session Management, Telemetry and Razorpay Billing Router.

Provides:
- Public email OTP verification and 30-day cryptographically signed user sessions
- Supabase Google OAuth PKCE and implicit token callbacks
- Client-side anonymous and user acquisition telemetry pipeline
- Razorpay order creation and HMAC-SHA256 signature verification
"""

import os
import asyncio
import json
import logging
import time
import urllib.parse
import hashlib
import requests
from typing import Optional, Dict, Any, Tuple
from pydantic import BaseModel

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse

from core.config import purchases_enabled
from core.auth.otp import create_email_otp, verify_email_otp, is_disposable_or_bot_email
from core.auth.supabase_auth import get_supabase_auth_config, verify_supabase_access_token
from core.db import get_or_create_user, get_user_by_id
from core.db.telemetry import (
    record_usage_event,
    parse_traffic_source,
    parse_user_agent,
    extract_geo,
    is_excluded_telemetry_event,
)
from core.db.connection import AuthoritativeDatabaseUnavailable, is_hosted_production_runtime
from core.billing.razorpay import captured_payment_terms
from core.billing import (
    create_razorpay_order,
    process_successful_payment,
    verify_webhook_signature,
    fulfill_razorpay_order,
    RazorpayAuthError,
    RazorpayAPIError,
    SUPPORTED_CURRENCIES,
    convert_inr_to_currency,
    resolve_currency_for_request,
)
from web.common import (
    resolve_app_base_url,
    _validate_request_origin,
    _generate_user_session_token,
    _validate_user_session_token,
    _get_current_web_user,
    _extract_jwt_claims,
    _is_admin_authenticated,
    ADMIN_COOKIE_NAME,
    USER_SESSION_COOKIE,
    json_response_with_cache,
)

logger = logging.getLogger("equity_research.web.auth_billing")

router = APIRouter(tags=["auth_billing"])


# ==============================================================================
# Pydantic Schemas
# ==============================================================================
class SendOtpRequest(BaseModel):
    email: str


class VerifyOtpRequest(BaseModel):
    email: str
    code: str
    full_name: Optional[str] = None


class SignInRequest(BaseModel):
    email: str
    full_name: Optional[str] = None
    otp_code: Optional[str] = None


class OrderRequest(BaseModel):
    plan_id: Optional[str] = None
    amount: Optional[int] = None       # amount in paise (minimum 100)
    currency: Optional[str] = "INR"
    receipt: Optional[str] = None
    user_id: Optional[str] = "guest_web_user"
    email: Optional[str] = "investor@example.com"


class VerifyPaymentRequest(BaseModel):
    order_id: Optional[str] = None
    razorpay_order_id: Optional[str] = None
    payment_id: Optional[str] = None
    razorpay_payment_id: Optional[str] = None
    signature: Optional[str] = None
    razorpay_signature: Optional[str] = None
    plan_id: Optional[str] = "single_pass"
    user_id: Optional[str] = "guest_web_user"


class TelemetryEventRequest(BaseModel):
    event_type: str = "PAGE_DWELL"
    ticker: Optional[str] = ""
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    session_id: Optional[str] = None
    visitor_id: Optional[str] = None
    visit_number: Optional[int] = None
    is_returning: Optional[bool] = None
    days_since_last_visit: Optional[float] = None
    referrer: Optional[str] = None
    landing_url: Optional[str] = None
    landing_page: Optional[str] = None
    path: Optional[str] = None
    dwell_seconds: Optional[float] = None
    max_scroll_pct: Optional[float] = None
    pillar_dwell: Optional[Dict[str, float]] = None
    utm_source: Optional[str] = None
    utm_medium: Optional[str] = None
    utm_campaign: Optional[str] = None
    utm_content: Optional[str] = None
    utm_term: Optional[str] = None
    sub_ref: Optional[str] = None
    ref: Optional[str] = None
    details: Optional[dict] = None


# ==============================================================================
# Email OTP Authentication Endpoints
# ==============================================================================
@router.post("/api/auth/send-otp")
async def api_send_otp(payload: SendOtpRequest):
    """
    Generates and dispatches a cryptographically secure 6-digit email OTP.
    Enforces a 60-second cooldown rate-limit per email.
    """
    clean_email = (payload.email or "").strip().lower()
    success, msg, code = create_email_otp(clean_email)
    if not success:
        raise HTTPException(status_code=400, detail=msg)

    response_data = {"success": True, "message": msg}
    if os.environ.get("TESTING") == "1":
        response_data["test_code"] = code
    return JSONResponse(content=response_data)


@router.post("/api/auth/verify-otp")
async def api_verify_otp(payload: VerifyOtpRequest):
    """
    Validates email OTP, registers/authenticates user, and issues a 30-day signed session cookie.
    """
    clean_email = (payload.email or "").strip().lower()
    valid, msg = verify_email_otp(clean_email, payload.code)
    if not valid:
        raise HTTPException(status_code=400, detail=msg)

    user_id = f"usr_{clean_email.replace('@', '_at_').replace('.', '_')}"
    user = get_or_create_user(
        user_id=user_id,
        email=clean_email,
        full_name=payload.full_name or clean_email.split("@")[0].capitalize()
    )
    if not user:
        raise HTTPException(status_code=500, detail="Could not initialize user profile.")

    record_usage_event(
        event_type="user_signin",
        user_id=user_id,
        user_email=clean_email,
        details={"name": user.get("full_name"), "tier": user.get("subscription_tier"), "method": "email_otp"}
    )

    token = _generate_user_session_token(user_id, clean_email)
    resp = JSONResponse(content={
        "success": True,
        "token": token,
        "message": f"Welcome {user.get('full_name')}! You have received 2 free research credits.",
        "user": user
    })
    resp.set_cookie(
        key=USER_SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=2592000
    )
    return resp


@router.post("/api/auth/signin")
async def api_signin(payload: SignInRequest):
    """
    Hardened user sign-in endpoint.
    Requires verified OTP code or testing bypass. Direct unverified email registration is blocked in production.
    """
    clean_email = (payload.email or "").strip().lower()
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please provide a valid email address.")
    if is_disposable_or_bot_email(clean_email):
        raise HTTPException(
            status_code=400,
            detail="Temporary or disposable email domains are not permitted. Please use your primary work or personal email.",
        )

    if os.environ.get("TESTING") != "1":
        if not payload.otp_code:
            raise HTTPException(
                status_code=403,
                detail="Direct unverified sign-in is disabled. Please verify your email via OTP or Google OAuth."
            )
        valid, msg = verify_email_otp(clean_email, payload.otp_code)
        if not valid:
            raise HTTPException(status_code=400, detail=msg)

    user_id = f"usr_{clean_email.replace('@', '_at_').replace('.', '_')}"
    user = get_or_create_user(
        user_id=user_id,
        email=clean_email,
        full_name=payload.full_name or clean_email.split("@")[0].capitalize()
    )
    if not user:
        raise HTTPException(status_code=500, detail="Could not initialize user profile.")

    record_usage_event(
        event_type="user_signin",
        user_id=user_id,
        user_email=clean_email,
        details={"name": user.get("full_name"), "tier": user.get("subscription_tier"), "method": "direct_verified"}
    )

    token = _generate_user_session_token(user_id, clean_email)
    resp = JSONResponse(content={
        "success": True,
        "token": token,
        "message": f"Welcome {user.get('full_name')}! You have received 2 free research credits.",
        "user": user
    })
    resp.set_cookie(
        key=USER_SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=2592000
    )
    return resp


# ==============================================================================
# Google OAuth Flow via Supabase GoTrue
# ==============================================================================
@router.get("/auth/google")
async def public_auth_google(request: Request, redirect: Optional[str] = "/"):
    """Public Google OAuth initiation via Supabase GoTrue."""
    base_url = resolve_app_base_url(request)
    redirect_target = f"{base_url}/auth/callback"
    cfg = get_supabase_auth_config()
    sb_url = cfg.get("url")

    if sb_url:
        oauth_url = f"{sb_url}/auth/v1/authorize?provider=google&redirect_to={urllib.parse.quote(redirect_target)}"
        resp = RedirectResponse(url=oauth_url, status_code=303)
        if redirect and redirect != "/":
            is_secure = base_url.startswith("https://")
            resp.set_cookie(
                key="oauth_next",
                value=redirect,
                max_age=600,
                httponly=True,
                samesite="lax",
                secure=is_secure,
                path="/"
            )
        return resp
    return RedirectResponse(
        url="/?err=Google+OAuth+not+yet+configured.+Please+use+Email+OTP+verification.",
        status_code=303
    )


def _safe_next_path(raw: Optional[str]) -> str:
    """Same-site relative path only. Rejects absolute URLs, scheme-relative `//host`, the `/\\host`
    variant browsers treat the same way, and control characters; anything else becomes "/"."""
    candidate = (raw or "").strip()
    if (
        not candidate.startswith("/")
        or candidate.startswith("//")
        or candidate.startswith("/\\")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate)
        or len(candidate) > 512
    ):
        return "/"
    return candidate


@router.get("/auth/callback")
async def public_auth_callback(
    request: Request,
    code: Optional[str] = None,
    access_token: Optional[str] = None,
    next: Optional[str] = "/"
):
    """Processes Google OAuth callback for public users, sets session cookie and localStorage."""
    admin_intent = (request.cookies.get("oauth_admin_intent") or "").strip('"')
    if admin_intent and (code or access_token):
        qs = urllib.parse.urlencode({k: v for k, v in [("code", code), ("access_token", access_token), ("next", admin_intent)] if v})
        resp = RedirectResponse(url=f"/admin/auth/callback?{qs}", status_code=303)
        resp.delete_cookie("oauth_admin_intent", path="/")
        return resp

    oauth_err = request.query_params.get("error_description") or request.query_params.get("error")
    if oauth_err:
        clean_err = oauth_err.replace("+", " ")
        logger.warning(f"Public Google OAuth redirect error received: {clean_err}")
        return RedirectResponse(url=f"/?err={urllib.parse.quote(clean_err)}", status_code=303)

    current_user = _get_current_web_user(request)
    if current_user and not code and not access_token:
        dest_url = _safe_next_path(request.query_params.get("next"))
        return RedirectResponse(url=dest_url, status_code=303)

    cfg = get_supabase_auth_config()
    sb_url = cfg.get("url")
    anon_key = cfg.get("anon_key") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    verified_email = None
    user_name = None

    if code and sb_url:
        try:
            resp = requests.post(
                f"{sb_url}/auth/v1/token?grant_type=pkce",
                json={"auth_code": code},
                headers={"apikey": anon_key, "Content-Type": "application/json"},
                timeout=8
            )
            if resp.status_code == 200:
                tok_data = resp.json()
                u_info = tok_data.get("user", {})
                verified_email = u_info.get("email")
                user_name = u_info.get("user_metadata", {}).get("full_name") or u_info.get("user_metadata", {}).get("name")
        except Exception as e:
            logger.error(f"Error exchanging public OAuth code: {e}")

    elif access_token:
        verified_email, user_name = verify_supabase_access_token(access_token)
        if not verified_email and os.environ.get("TESTING") == "1":
            claims = _extract_jwt_claims(access_token)
            user_meta = claims.get("user_metadata") or {}
            if claims.get("email") or user_meta.get("email"):
                verified_email = claims.get("email") or user_meta.get("email")
                user_name = user_meta.get("full_name") or user_meta.get("name") or claims.get("name")

    if not verified_email:
        if access_token or code:
            logger.warning("Public OAuth callback received token/code that failed verification.")
            return RedirectResponse(
                url="/?err=Authentication+verification+failed.+Please+try+signing+in+again.",
                status_code=303,
            )
        # `next` is attacker-controllable: clean it, then hand it to the script as a JSON string
        # literal with `</` escaped so it can never close the <script> element or break out of quotes.
        hash_next_js = json.dumps(_safe_next_path(next)).replace("</", "<\\/")
        return HTMLResponse(f"""
        <!DOCTYPE html>
        <html><head><meta charset="utf-8"><title>Verifying Identity...</title></head>
        <body style="background:#0f172a;color:#f8fafc;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;">
            <div style="text-align:center;">
                <h2>Authenticating with Google...</h2>
                <p style="color:#94a3b8;">Verifying your account credentials.</p>
            </div>
            <script>
            if (window.location.hash) {{
                const params = new URLSearchParams(window.location.hash.substring(1));
                const token = params.get('access_token');
                const err = params.get('error_description') || params.get('error');
                if (token) {{
                    window.location.replace('/auth/callback?access_token=' + encodeURIComponent(token) + '&next=' + encodeURIComponent({hash_next_js}));
                }} else if (err) {{
                    window.location.replace('/?err=' + encodeURIComponent(err));
                }} else {{
                    window.location.replace('/?err=Authentication+failed');
                }}
            }} else {{
                window.location.replace('/?err=Authentication+session+expired+or+cancelled');
            }}
            </script>
        </body></html>
        """)

    clean_email = verified_email.strip().lower()
    full_name = user_name or clean_email.split("@")[0].capitalize()
    user_id = f"usr_{clean_email.replace('@', '_at_').replace('.', '_')}"
    user = get_or_create_user(user_id=user_id, email=clean_email, full_name=full_name)

    token = _generate_user_session_token(user_id, clean_email)
    oauth_next_cookie = (request.cookies.get("oauth_next") or "").strip('"')
    import html as _html
    dest_url = _safe_next_path(request.query_params.get("next") or oauth_next_cookie or "/")
    safe_name = _html.escape(str(full_name or ""))
    safe_dest_html = _html.escape(dest_url, quote=True)
    safe_dest_js = json.dumps(dest_url).replace("</", "<\\/")
    safe_user_js = json.dumps(user).replace("</", "<\\/")

    html_content = f"""
    <!DOCTYPE html>
    <html><head><meta charset="utf-8"><title>Authentication Successful</title></head>
    <body style="background:#0f172a;color:#f8fafc;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;">
        <div style="text-align:center;">
            <h2>Welcome, {safe_name}!</h2>
            <p style="color:#94a3b8;">Redirecting to your research terminal...</p>
            <noscript><meta http-equiv="refresh" content="1;url={safe_dest_html}"></noscript>
        </div>
        <script>
        try {{
            const profile = {safe_user_js};
            localStorage.setItem('sr_user', JSON.stringify(profile));
        }} catch (e) {{
            console.error('Session sync error:', e);
        }}
        setTimeout(function() {{
            window.location.replace({safe_dest_js});
        }}, 300);
        </script>
    </body></html>
    """
    resp = HTMLResponse(content=html_content)
    base_url = resolve_app_base_url(request)
    is_secure = base_url.startswith("https://")
    resp.set_cookie(
        key=USER_SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_secure,
        path="/",
        max_age=2592000
    )
    if oauth_next_cookie:
        resp.delete_cookie(key="oauth_next", path="/")
    return resp


@router.get("/api/auth/me")
async def api_auth_me(request: Request):
    """Returns the currently authenticated user profile from session cookie or Authorization header."""
    from fastapi.encoders import jsonable_encoder
    from core.db.users import get_user_by_email
    user = _get_current_web_user(request)
    if not user:
        admin_sess = _is_admin_authenticated(request)
        if admin_sess and isinstance(admin_sess, dict) and admin_sess.get("email"):
            admin_email = str(admin_sess["email"]).strip().lower()
            user = get_user_by_email(admin_email)
            if not user:
                uid = f"usr_{admin_email.replace('@', '_at_').replace('.', '_')}"
                user = get_or_create_user(user_id=uid, email=admin_email, full_name="Admin Console")
    if not user:
        return JSONResponse(content={"authenticated": False, "user": None})
    return JSONResponse(content=jsonable_encoder({"authenticated": True, "user": user}))


@router.post("/api/auth/signout")
async def api_auth_signout():
    """Clears the authenticated user session cookie."""
    resp = JSONResponse(content={"success": True, "message": "Successfully signed out."})
    resp.delete_cookie(key=USER_SESSION_COOKIE)
    return resp


# ==============================================================================
# Razorpay Billing Endpoints
# ==============================================================================
def _resolve_authenticated_billing_user(
    request: Request,
    claimed_user_id: Optional[str] = None,
    claimed_email: Optional[str] = None,
    *,
    require_session: bool = True,
) -> Tuple[str, str]:
    """Resolves the authenticated billing principal, rejecting cross-user spoofing and unauthenticated order creation."""
    from core.db.users import get_user_by_email

    web_user = _get_current_web_user(request)
    if not web_user:
        admin_sess = _is_admin_authenticated(request)
        if admin_sess and isinstance(admin_sess, dict) and admin_sess.get("email"):
            admin_email = str(admin_sess["email"]).strip().lower()
            web_user = get_user_by_email(admin_email)
            if not web_user:
                uid = f"usr_{admin_email.replace('@', '_at_').replace('.', '_')}"
                web_user = get_or_create_user(user_id=uid, email=admin_email, full_name="Admin Console")

    clean_claim = str(claimed_user_id or "").strip()
    if web_user and web_user.get("id"):
        session_uid = str(web_user["id"]).strip()
        session_email = str(web_user.get("email") or "").strip()
        if clean_claim and clean_claim != "guest_web_user" and clean_claim != session_uid:
            raise HTTPException(
                status_code=403,
                detail="Billing request user_id does not match authenticated session.",
            )
        return session_uid, (session_email or str(claimed_email or "investor@example.com").strip())

    if not require_session or (os.environ.get("TESTING") == "1" and not is_hosted_production_runtime()):
        return (clean_claim or "guest_web_user"), (str(claimed_email or "").strip() or "investor@example.com")

    raise HTTPException(status_code=401, detail="Authentication required to create billing orders.")


@router.post("/api/create-order")
async def api_create_order(payload: OrderRequest, request: Request):
    """
    Creates an official Razorpay order or returns simulated checkout data.
    Validates amount >= 100 paise, handles 401 auth and 500 API errors.
    """
    if not _validate_request_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected.")

    eff_user_id, eff_email = await asyncio.to_thread(
        _resolve_authenticated_billing_user, request, payload.user_id, payload.email
    )

    if not purchases_enabled():
        # Beta pause: origin and session checks above still apply; this stops any Razorpay order (and charge).
        raise HTTPException(status_code=503, detail="Purchases are paused during the beta.")

    try:
        order = await asyncio.to_thread(
            create_razorpay_order,
            plan_id=payload.plan_id,
            amount_paise=payload.amount,
            currency=payload.currency or "INR",
            receipt=payload.receipt,
            user_id=eff_user_id,
            user_email=eff_email,
        )
        return json_response_with_cache({
            "order_id": order.get("order_id") or order.get("id"),
            "id": order.get("id") or order.get("order_id"),
            "amount": order.get("amount"),
            "currency": order.get("currency", "INR"),
            "key_id": order.get("key_id"),
            "receipt": order.get("receipt"),
            "status": order.get("status", "created"),
            "is_simulated": order.get("is_simulated", False),
            "plan": order.get("plan")
        })
    except RazorpayAuthError as e:
        logger.error(f"Razorpay auth failure: {e}")
        raise HTTPException(status_code=401, detail="Razorpay authentication failed. Verify API credentials.")
    except RazorpayAPIError as e:
        logger.error(f"Razorpay API failure: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except AuthoritativeDatabaseUnavailable:
        raise
    except ValueError as e:
        logger.error(f"Validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Unhandled error creating order: {e}")
        raise HTTPException(status_code=500, detail=f"Order creation failed: {e}")


@router.post("/api/verify-payment")
@router.post("/api/billing/verify")
async def api_verify_payment(payload: VerifyPaymentRequest, request: Request):
    """
    Cryptographically verifies the HMAC-SHA256 signature generated by Razorpay.
    Returns 400 for signature mismatch or missing fields, and credits user on match.
    """
    if not _validate_request_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected.")

    eff_order_id = payload.order_id or payload.razorpay_order_id
    eff_payment_id = payload.payment_id or payload.razorpay_payment_id
    eff_signature = payload.signature or payload.razorpay_signature

    if not eff_order_id or not eff_payment_id or not eff_signature:
        raise HTTPException(
            status_code=400,
            detail="Missing required payment verification fields (order_id, payment_id, signature)."
        )

    eff_user_id, _ = await asyncio.to_thread(
        lambda: _resolve_authenticated_billing_user(request, payload.user_id, None, require_session=False)
    )

    try:
        ok, new_bal, inv_num, msg = await asyncio.to_thread(
            process_successful_payment,
            user_id=eff_user_id,
            plan_id=payload.plan_id or "single_pass",
            order_id=eff_order_id,
            payment_id=eff_payment_id,
            signature=eff_signature,
        )
        if not ok:
            raise HTTPException(
                status_code=400,
                detail=msg or "Payment signature verification failed. Transaction was not confirmed."
            )

        record_usage_event(
            event_type="purchase_success",
            user_id=eff_user_id,
            details={"plan_id": payload.plan_id, "payment_id": eff_payment_id, "invoice": inv_num}
        )

        return json_response_with_cache({
            "success": True,
            "message": "Payment verified successfully",
            "order_id": eff_order_id,
            "payment_id": eff_payment_id,
            "new_balance": new_bal,
            "invoice_number": inv_num
        })
    except (HTTPException, AuthoritativeDatabaseUnavailable):
        raise
    except Exception as e:
        logger.error(f"Error verifying payment: {e}")
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/billing/webhook")
async def api_razorpay_webhook(request: Request):
    """
    Server-to-server Razorpay Webhook endpoint (`payment.captured` / `order.paid`).
    Verifies X-Razorpay-Signature against raw request bytes, records an immutable
    `payment_event_receipts` entry, and fulfills the order strictly from the persisted
    `billing_order_intents` record (never trusting event notes).
    """
    signature = request.headers.get("X-Razorpay-Signature", "")
    raw_body = await request.body()
    if not verify_webhook_signature(raw_body, signature):
        raise HTTPException(status_code=400, detail="Invalid Razorpay webhook signature.")

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed webhook JSON.") from exc

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()
    event_id = (
        request.headers.get("X-Razorpay-Event-Id", "").strip()
        or str(event.get("id") or "").strip()
        or f"evt_{payload_sha256[:24]}"
    )
    event_type = str(event.get("event") or "unknown")
    payment_entity = ((event.get("payload") or {}).get("payment") or {}).get("entity") or {}
    order_id = str(payment_entity.get("order_id") or "").strip()
    payment_id = str(payment_entity.get("id") or "").strip()

    def _record_receipt(processed_status: str) -> None:
        from core.db.connection import get_db_connection, init_db, is_postgres_connection
        init_db()
        conn = get_db_connection()
        cur = conn.cursor()
        p = "%s" if is_postgres_connection(conn) else "?"
        try:
            cur.execute(
                f"""
                INSERT INTO payment_event_receipts (
                    provider, event_id, event_type, payment_id, order_id,
                    signature_verified, payload_sha256, received_at, processed_status
                )
                VALUES ('razorpay', {p}, {p}, {p}, {p}, 1, {p}, {p}, {p})
                ON CONFLICT (provider, event_id) DO UPDATE
                    SET processed_status = EXCLUDED.processed_status
                """,
                (
                    event_id,
                    event_type,
                    payment_id or None,
                    order_id or None,
                    payload_sha256,
                    int(time.time()),
                    processed_status,
                ),
            )
            conn.commit()
        finally:
            cur.close()
            conn.close()

    if event_type not in ("payment.captured", "order.paid"):
        await asyncio.to_thread(_record_receipt, "IGNORED")
        return json_response_with_cache({"status": "ignored", "event": event_type})

    terms = captured_payment_terms(payment_entity, order_id=order_id, payment_id=payment_id)
    if terms is None:
        await asyncio.to_thread(_record_receipt, "REJECTED_INCOMPLETE_TERMS")
        raise HTTPException(status_code=400, detail="Incomplete or uncaptured payment entity in webhook.")
    captured_amount, captured_currency = terms

    ok, new_bal, inv_num, msg = await asyncio.to_thread(
        fulfill_razorpay_order,
        order_id=order_id,
        payment_id=payment_id,
        verified_amount_paise=captured_amount,
        verified_currency=captured_currency,
    )
    if not ok:
        await asyncio.to_thread(_record_receipt, f"REJECTED:{msg[:80]}")
        raise HTTPException(status_code=400, detail=msg)

    await asyncio.to_thread(_record_receipt, "FULFILLED")
    return json_response_with_cache({
        "status": "fulfilled",
        "order_id": order_id,
        "payment_id": payment_id,
        "invoice_number": inv_num,
        "new_balance": new_bal,
    })


# ==============================================================================
# Client Telemetry Ingestion
# ==============================================================================
@router.post("/api/telemetry/event")
@router.post("/api/telemetry/dwell")
async def api_record_telemetry_event(payload: TelemetryEventRequest, request: Request):
    """Client-side telemetry event capture for user-level journey, active reading dwell, and pillar attention tracking."""
    admin_cookie = request.cookies.get(ADMIN_COOKIE_NAME) or request.cookies.get("admin_session")
    if admin_cookie or _is_admin_authenticated(request):
        return json_response_with_cache({"status": "filtered", "reason": "admin_session"})

    user_agent = request.headers.get("user-agent", "")

    query_params = {}
    if payload.utm_source:
        query_params["utm_source"] = payload.utm_source
    if payload.utm_medium:
        query_params["utm_medium"] = payload.utm_medium
    if payload.utm_campaign:
        query_params["utm_campaign"] = payload.utm_campaign
    if payload.utm_content:
        query_params["utm_content"] = payload.utm_content
    if payload.utm_term:
        query_params["utm_term"] = payload.utm_term
    if payload.sub_ref:
        query_params["sub_ref"] = payload.sub_ref
    if payload.ref:
        query_params["ref"] = payload.ref

    effective_referrer = (payload.referrer or "").strip()
    if not effective_referrer:
        hdr_ref = request.headers.get("referer", "")
        base_host = request.base_url.netloc
        if hdr_ref and base_host not in hdr_ref:
            effective_referrer = hdr_ref

    traffic_source, clean_ref = parse_traffic_source(effective_referrer, query_params)
    client_env = parse_user_agent(user_agent)
    country = extract_geo(dict(request.headers))

    client_ip = request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")
    if client_ip and "," in client_ip:
        client_ip = client_ip.split(",")[0].strip()

    sess_id = payload.session_id or f"sess_{hashlib.md5((client_ip + user_agent).encode()).hexdigest()[:10]}"

    evt_details = dict(payload.details or {})
    if payload.utm_source and not evt_details.get("utm_source"):
        evt_details["utm_source"] = str(payload.utm_source).strip()[:120]
    if payload.utm_medium and not evt_details.get("utm_medium"):
        evt_details["utm_medium"] = str(payload.utm_medium).strip()[:120]
    if payload.utm_campaign and not evt_details.get("utm_campaign"):
        evt_details["utm_campaign"] = str(payload.utm_campaign).strip()[:160]
    if payload.utm_content and not evt_details.get("utm_content"):
        evt_details["utm_content"] = str(payload.utm_content).strip()[:120]
    if payload.utm_term and not evt_details.get("utm_term"):
        evt_details["utm_term"] = str(payload.utm_term).strip()[:120]
    if payload.sub_ref and not evt_details.get("sub_ref"):
        evt_details["sub_ref"] = str(payload.sub_ref).strip()[:64]
    if payload.ref and not evt_details.get("ref"):
        evt_details["ref"] = str(payload.ref).strip()[:120]
    if payload.dwell_seconds is not None and "dwell_seconds" not in evt_details:
        evt_details["dwell_seconds"] = min(max(float(payload.dwell_seconds), 0.0), 1800.0)
    if payload.max_scroll_pct is not None and "max_scroll_pct" not in evt_details:
        evt_details["max_scroll_pct"] = min(max(float(payload.max_scroll_pct), 0.0), 100.0)
    if payload.pillar_dwell and isinstance(payload.pillar_dwell, dict) and "pillar_dwell" not in evt_details:
        evt_details["pillar_dwell"] = payload.pillar_dwell
    if payload.visitor_id and "visitor_id" not in evt_details:
        evt_details["visitor_id"] = str(payload.visitor_id).strip()[:64]
    if payload.visit_number is not None and "visit_number" not in evt_details:
        evt_details["visit_number"] = max(1, int(payload.visit_number))
    if payload.is_returning is not None and "is_returning" not in evt_details:
        evt_details["is_returning"] = bool(payload.is_returning)
    if payload.days_since_last_visit is not None and "days_since_last_visit" not in evt_details:
        evt_details["days_since_last_visit"] = max(0.0, round(float(payload.days_since_last_visit), 1))

    # Identity comes only from the signed session cookie. Body user_id / user_email are ignored so
    # nobody can log events under another user's or an admin's name.
    web_user = _get_current_web_user(request)
    resolved_user_id = web_user.get("id") if web_user else None
    resolved_user_email = web_user.get("email") if web_user else None

    resolved_lp = payload.landing_page or payload.path or evt_details.get("landing_page") or ""
    if not resolved_lp and payload.landing_url:
        try:
            from urllib.parse import urlparse
            p = urlparse(payload.landing_url).path
            if p:
                resolved_lp = p
        except Exception as url_err:
            logger.debug("Landing URL parse notice: %s", url_err)
    if not resolved_lp:
        resolved_lp = evt_details.get("path") or evt_details.get("page") or "/"
    if not resolved_lp.startswith("/"):
        resolved_lp = "/" + resolved_lp
    if len(resolved_lp) > 1 and resolved_lp.endswith("/"):
        resolved_lp = resolved_lp.rstrip("/")

    evt_details["landing_page"] = resolved_lp
    if payload.landing_url and "landing_url" not in evt_details:
        evt_details["landing_url"] = payload.landing_url

    if is_excluded_telemetry_event(
        event_type=payload.event_type or "",
        ticker=payload.ticker or "",
        browser=client_env.get("browser", "Chrome"),
        user_id=resolved_user_id or "",
        user_email=resolved_user_email or "",
        landing_page=resolved_lp,
        session_id=sess_id,
        details=evt_details
    ):
        return json_response_with_cache({"status": "filtered", "reason": "test_or_admin"})

    record_usage_event(
        event_type=payload.event_type,
        ticker=payload.ticker or "",
        details=evt_details,
        session_id=sess_id,
        traffic_source=traffic_source,
        referrer=clean_ref,
        country=country,
        device_type=client_env.get("device", "Unknown"),
        browser=client_env.get("browser", "Unknown"),
        os=client_env.get("os", "Unknown"),
        user_id=resolved_user_id,
        user_email=resolved_user_email,
        landing_page=resolved_lp
    )
    return json_response_with_cache({"status": "ok"})


@router.get("/api/user/{user_id}")
def api_get_user(user_id: str, request: Request):
    """Fetches user profile only for the authenticated session owner or admin."""
    web_user = _get_current_web_user(request)
    if not _is_admin_authenticated(request):
        if not web_user or web_user.get("id") != user_id.strip():
            raise HTTPException(status_code=403, detail="Forbidden: cannot inspect another user's profile.")
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"status": "success", "user": user}


@router.get("/api/billing/currencies")
async def api_get_currencies(request: Request):
    """
    Returns supported display currencies, reference exchange rates, and buffer info.
    Includes detected currency based on request origin headers or cookies.
    """
    detected_currency = resolve_currency_for_request(request)
    return json_response_with_cache({
        "success": True,
        "base_currency": "INR",
        "detected_currency": detected_currency,
        "buffer_pct": 3.5,
        "currencies": SUPPORTED_CURRENCIES
    })


@router.post("/api/webhooks/resend")
async def api_resend_webhook(request: Request):
    """
    Resend delivery/open webhook for the two research mailers (Market Close Wrap, Fund NAV Update).
    Verifies the Svix signature over the raw body with RESEND_WEBHOOK_SECRET (fail closed: an unset
    secret, bad signature or stale timestamp returns 401 and writes nothing), then records the event
    per recipient and applies bounce/complaint pause rules. Idempotent on `svix-id`.
    """
    from core.config import get_secret
    from core.db.digest import apply_resend_event, verify_resend_webhook

    raw_body = await request.body()
    secret = (get_secret("RESEND_WEBHOOK_SECRET") or os.environ.get("RESEND_WEBHOOK_SECRET") or "").strip()
    if not verify_resend_webhook(raw_body, dict(request.headers), secret):
        logger.warning("Rejected Resend webhook: missing secret or invalid/stale signature.")
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Malformed webhook JSON.") from exc

    outcome = apply_resend_event(event, request.headers.get("svix-id", ""))
    if outcome == "ERROR":
        # 5xx makes Resend retry the delivery later.
        raise HTTPException(status_code=500, detail="Event could not be stored.")
    return JSONResponse(status_code=200, content={"status": outcome})


@router.post("/api/notifications/unsubscribe")
async def api_one_click_unsubscribe(token: Optional[str] = None):
    """RFC 8058 one-click unsubscribe, called by mailbox providers (Gmail, Yahoo) from the
    List-Unsubscribe-Post header. Token only: the token is resolved first, so this POST can never
    unsubscribe someone by email address. No confirmation page; returns 200 on success."""
    from core.db.digest import get_subscriber_by_token, set_user_digest_subscription

    clean = (token or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Missing unsubscribe token.")
    subscriber = get_subscriber_by_token(clean)
    if not subscriber:
        raise HTTPException(status_code=404, detail="Unknown unsubscribe token.")
    if not set_user_digest_subscription(clean, subscribe=False):
        logger.error("One-click unsubscribe could not be saved for a valid token.")
        raise HTTPException(status_code=500, detail="Unsubscribe could not be saved.")
    return JSONResponse(status_code=200, content={"success": True, "unsubscribed": True})


@router.get("/api/notifications/unsubscribe")
async def api_unsubscribe_notifications(request: Request, token: Optional[str] = None):
    """
    Statutory 1-Click Unsubscribe Endpoint (IT Rules 2021 & Anti-Spam Compliance).
    Token only: the subscriber's secret token from the email link. An email address is never
    accepted, so nobody can unsubscribe someone else by knowing their address.
    Returns clean confirmation HTML for browser navigation, or JSON for programmatic requests.
    """
    from core.db.digest import set_user_digest_subscription, get_subscriber_by_token

    param = (token or "").strip()
    if not param:
        raise HTTPException(status_code=400, detail="Missing unsubscribe token.")

    subscriber = get_subscriber_by_token(param)
    if not subscriber:
        raise HTTPException(status_code=404, detail="This unsubscribe link is not valid.")
    success = set_user_digest_subscription(param, subscribe=False)

    accept_header = request.headers.get("accept", "")
    is_html_request = "text/html" in accept_header

    if is_html_request:
        import html as _html
        from core.analysis.research_bouquet import compute_subscriber_ref
        raw_email_display = subscriber["email"] if subscriber else param
        email_display = _html.escape(str(raw_email_display))
        resubscribe_url = f"/api/notifications/resubscribe?token={urllib.parse.quote(param)}"
        sub_ref_q = f"&sub_ref={urllib.parse.quote(compute_subscriber_ref(param) or '')}" if compute_subscriber_ref(param) else ""
        return_home_url = f"/?utm_source=moatnomics_digest&utm_medium=email_digest&utm_campaign=digest_preferences&utm_content=unsubscribe_return{sub_ref_q}"
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Unsubscribed — Moatnomics Research</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0b1329; color: #f8fafc; margin: 0; padding: 40px 16px; display: flex; align-items: center; justify-content: center; min-height: 80vh; }}
    .card {{ background: #131d38; border: 1px solid rgba(255,255,255,0.1); border-radius: 12px; max-width: 520px; width: 100%; padding: 32px; box-shadow: 0 10px 25px rgba(0,0,0,0.4); text-align: center; }}
    .icon {{ font-size: 40px; margin-bottom: 16px; }}
    h1 {{ font-size: 22px; font-weight: 800; margin: 0 0 10px; color: #ffffff; }}
    p {{ font-size: 14px; color: #94a3b8; line-height: 1.6; margin: 0 0 20px; }}
    .email-badge {{ background: rgba(14,165,233,0.15); color: #38bdf8; padding: 4px 10px; border-radius: 6px; font-weight: 600; font-family: monospace; }}
    .btn {{ display: inline-block; padding: 10px 20px; border-radius: 8px; font-size: 13.5px; font-weight: 700; text-decoration: none; cursor: pointer; transition: all 0.2s; }}
    .btn-secondary {{ background: rgba(255,255,255,0.06); color: #e2e8f0; border: 1px solid rgba(255,255,255,0.15); }}
    .btn-secondary:hover {{ background: rgba(255,255,255,0.12); }}
    .btn-undo {{ background: #0ea5e9; color: #020617; border: none; margin-right: 10px; }}
    .footer-note {{ font-size: 12px; color: #64748b; margin-top: 24px; border-top: 1px solid rgba(255,255,255,0.08); padding-top: 16px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon"><svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg></div>
    <h1>You have been unsubscribed</h1>
    <p>
      We have updated your preferences. <span class="email-badge">{email_display}</span> will no longer receive the daily Moatnomics Research Bouquet and Morning Digest.
    </p>
    <div style="margin-top: 24px;">
      <a href="{resubscribe_url}" class="btn btn-undo">Undo &amp; Re-subscribe</a>
      <a href="{return_home_url}" class="btn btn-secondary">Return to Platform</a>
    </div>
    <div class="footer-note">
      Your research credits, bookmarks, and account access remain unaffected.
    </div>
  </div>
</body>
</html>"""
        return HTMLResponse(content=html, status_code=200)

    return JSONResponse(status_code=200, content={
        "success": True,
        "unsubscribed": success,
        "message": f"Successfully unsubscribed from Moatnomics Research Digest."
    })


@router.get("/api/notifications/resubscribe")
async def api_resubscribe_notifications(request: Request, token: Optional[str] = None):
    """Re-subscribes a user to the Research Digest. Token only (never an email address), so
    nobody can sign someone else up by knowing their address."""
    from core.db.digest import get_subscriber_by_token, set_user_digest_subscription

    param = (token or "").strip()
    if not param:
        raise HTTPException(status_code=400, detail="Missing token.")
    if not get_subscriber_by_token(param):
        raise HTTPException(status_code=404, detail="This link is not valid.")

    success = set_user_digest_subscription(param, subscribe=True)

    accept_header = request.headers.get("accept", "")
    is_html_request = "text/html" in accept_header

    if is_html_request:
        from core.analysis.research_bouquet import compute_subscriber_ref
        sub_ref_q = f"&sub_ref={urllib.parse.quote(compute_subscriber_ref(param) or '')}" if compute_subscriber_ref(param) else ""
        return_home_url = f"/?utm_source=moatnomics_digest&utm_medium=email_digest&utm_campaign=digest_preferences&utm_content=resubscribe_return{sub_ref_q}"
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Re-subscribed — Moatnomics Research</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0b1329; color: #f8fafc; margin: 0; padding: 40px 16px; display: flex; align-items: center; justify-content: center; min-height: 80vh; }}
    .card {{ background: #131d38; border: 1px solid rgba(255,255,255,0.1); border-radius: 12px; max-width: 520px; width: 100%; padding: 32px; box-shadow: 0 10px 25px rgba(0,0,0,0.4); text-align: center; }}
    .icon {{ font-size: 40px; margin-bottom: 16px; }}
    h1 {{ font-size: 22px; font-weight: 800; margin: 0 0 10px; color: #ffffff; }}
    p {{ font-size: 14px; color: #94a3b8; line-height: 1.6; margin: 0 0 20px; }}
    .btn {{ display: inline-block; padding: 10px 20px; border-radius: 8px; font-size: 13.5px; font-weight: 700; text-decoration: none; background: #0ea5e9; color: #020617; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon"><svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="#10b981" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><path d="m9 11 3 3L22 4"/></svg></div>
    <h1>Subscription Restored</h1>
    <p>You have successfully re-subscribed to the daily Moatnomics Research Bouquet and Morning Digest.</p>
    <a href="{return_home_url}" class="btn">Return to Platform</a>
  </div>
</body>
</html>"""
        return HTMLResponse(content=html, status_code=200)

    return JSONResponse(status_code=200, content={
        "success": True,
        "subscribed": success,
        "message": "Successfully re-subscribed to Moatnomics Research Digest."
    })

