"""The one switch that decides whether the site sells anything.

Off unless PURCHASES_ENABLED=1. While off, every price, plan, payment pop-up and "buy" or
"subscribe" prompt is archived (kept in the code, not shown), the order endpoint refuses new
orders, and users who run out of free credits ask for more through /contact. Payments started
before the switch went off are still verified and credited.

Bringing purchases back is described in docs/MASTER_ENGINEERING_MANUAL.md ("Purchases switch").
"""
import os

ENV_NAME = "PURCHASES_ENABLED"
CREDITS_REQUEST_URL = "/contact?category=credits"


def purchases_enabled() -> bool:
    return (os.environ.get(ENV_NAME) or "").strip().lower() in ("1", "true", "yes", "on")
