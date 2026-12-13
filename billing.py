"""Freemium entitlement helpers for SoulCode.

Storage-agnostic helpers; the bot persists these fields in its existing JSON user store.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any

TRIAL_DAYS = 3
FREE_FEATURES = {"daily_card", "help", "profile"}
SUBSCRIPTION_PRODUCTS = {"premium_monthly": 30, "premium_yearly": 365}

def utc_now() -> datetime:
    return datetime.now(timezone.utc)

def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def ensure_trial(user: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Start a trial once; never reset an existing or expired trial."""
    now = (now or utc_now()).astimezone(timezone.utc)
    if not user.get("trial_started_at"):
        user["trial_started_at"] = now.isoformat()
        user["trial_expires_at"] = (now + timedelta(days=TRIAL_DAYS)).isoformat()
        user["trial_status"] = "active"
    return user

def access_status(user: dict[str, Any], feature: str, now: datetime | None = None) -> dict[str, Any]:
    """Return an explicit access decision without mutating user data."""
    now = (now or utc_now()).astimezone(timezone.utc)
    if feature in FREE_FEATURES:
        return {"allowed": True, "reason": "free"}
    trial_end = parse_datetime(user.get("trial_expires_at"))
    if trial_end and now < trial_end:
        return {"allowed": True, "reason": "trial", "expires_at": trial_end.isoformat()}
    subscription_end = parse_datetime(user.get("subscription_expires_at"))
    if subscription_end and now < subscription_end:
        return {"allowed": True, "reason": "subscription", "expires_at": subscription_end.isoformat()}
    credits = user.get("analysis_credits", {})
    if isinstance(credits, dict) and int(credits.get(feature, 0) or 0) > 0:
        return {"allowed": True, "reason": "credit"}
    return {"allowed": False, "reason": "payment_required"}

def grant_subscription(user: dict[str, Any], product: str, now: datetime | None = None) -> datetime:
    """Extend an existing subscription from its expiry, or from now."""
    if product not in SUBSCRIPTION_PRODUCTS:
        raise ValueError(f"Unsupported subscription product: {product}")
    now = (now or utc_now()).astimezone(timezone.utc)
    current_end = parse_datetime(user.get("subscription_expires_at"))
    start = current_end if current_end and current_end > now else now
    end = start + timedelta(days=SUBSCRIPTION_PRODUCTS[product])
    user["subscription_expires_at"] = end.isoformat()
    user["subscription_status"] = "active"
    user["subscription_product"] = product
    return end

def grant_analysis_credit(user: dict[str, Any], analysis: str, quantity: int = 1) -> int:
    if not analysis or quantity < 1:
        raise ValueError("analysis and a positive quantity are required")
    credits = user.setdefault("analysis_credits", {})
    if not isinstance(credits, dict):
        credits = {}
        user["analysis_credits"] = credits
    credits[analysis] = int(credits.get(analysis, 0) or 0) + quantity
    return credits[analysis]

def consume_analysis_credit(user: dict[str, Any], analysis: str) -> bool:
    credits = user.get("analysis_credits", {})
    if not isinstance(credits, dict) or int(credits.get(analysis, 0) or 0) < 1:
        return False
    credits[analysis] = int(credits[analysis]) - 1
    return True
