"""Pro plan checkout with Razorpay Standard Web Checkout.

Flow:
  1. The dashboard calls POST /api/create-order. The server creates a Razorpay
     order at a price IT chooses (the browser never sets the amount) and
     remembers which account the order belongs to.
  2. The browser opens Razorpay's checkout with that order id.
  3. On success the browser posts the three values Razorpay returns to
     POST /api/verify-payment. The server recomputes
     HMAC-SHA256(order_id + "|" + payment_id, KEY_SECRET) and only if it matches
     does it upgrade the account.

A webhook (POST /api/razorpay-webhook) is the safety net: if the user pays and
closes the tab before step 3, Razorpay tells the server directly and the same
upgrade is applied. Both paths share one function, so a payment is applied once.

KEY_SECRET never leaves the server. Orders are remembered in the existing
oauth_kv table (collection "razorpay_order"), so no new table is needed.
"""
import asyncio
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
from starlette.responses import JSONResponse

from . import config, identity as identity_mod, storage
from .app import mcp
from .web import _bearer_identity

ORDERS_URL = "https://api.razorpay.com/v1/orders"
_ORDER_KV = "razorpay_order"
# An unpaid order is remembered for a week, long enough for the webhook to
# still find it if a payment completes late.
_ORDER_TTL_SECONDS = 7 * 24 * 3600
# One process applies one payment at a time, so verify and the webhook racing
# each other cannot both extend the plan.
_APPLY_LOCK = asyncio.Lock()
MIN_AMOUNT_PAISE = 100

_CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
}


def _json(payload, status=200):
    return JSONResponse(payload, status_code=status, headers=_CORS)


def compute_signature(order_id, payment_id, secret):
    """Razorpay's checkout signature: HMAC-SHA256 of "order_id|payment_id"."""
    return hmac.new(
        secret.encode("utf-8"),
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _plan_window(user, now):
    """(subscribed_at, ends_at) for a Pro purchase made `now`.

    Paying while already Pro stacks the new period after the current one.
    """
    start = now
    existing_end = (user or {}).get("subscription_ends_at")
    if existing_end and (user or {}).get("plan") == "pro":
        try:
            parsed = datetime.fromisoformat(str(existing_end).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed > now:
                start = parsed
        except ValueError:
            pass
    subscribed_at = (user or {}).get("subscribed_at") if (user or {}).get("plan") == "pro" else None
    return (
        subscribed_at or now.isoformat(timespec="seconds"),
        (start + timedelta(days=config.PRO_PERIOD_DAYS)).isoformat(timespec="seconds"),
    )


async def apply_paid_order(sub, order_id, payment_id):
    """Upgrade `sub` for a paid order, exactly once. Returns a result dict.

    Safe to call from both /api/verify-payment and the webhook: whichever comes
    second sees status "paid" and changes nothing.
    """
    async with _APPLY_LOCK:
        order, _ = storage.kv_get(_ORDER_KV, order_id)
        if not order or order.get("sub") != sub:
            return {"applied": False, "reason": "unknown_order"}

        if order.get("status") == "paid":
            user = storage.get_user(sub) or {}
            return {
                "applied": False,
                "already_applied": True,
                "plan": user.get("plan"),
                "subscription_ends_at": user.get("subscription_ends_at"),
            }

        now = datetime.now(timezone.utc)
        user = storage.get_user(sub) or {}
        subscribed_at, ends_at = _plan_window(user, now)
        storage.set_plan(sub, "pro", subscribed_at=subscribed_at, subscription_ends_at=ends_at)
        # Kept without an expiry: it is the record that this payment was applied.
        storage.kv_put(
            _ORDER_KV,
            order_id,
            {
                **order,
                "status": "paid",
                "payment_id": payment_id,
                "paid_at": now.isoformat(timespec="seconds"),
            },
        )
    identity_mod.forget_user(sub)
    return {"applied": True, "plan": "pro", "subscription_ends_at": ends_at}


@mcp.custom_route("/api/create-order", methods=["POST", "OPTIONS"])
async def api_create_order(request):
    """Create a Razorpay order for the Pro plan. Returns what checkout needs."""
    if request.method == "OPTIONS":
        return _json({})

    identity, denied = await _bearer_identity(request, _CORS)
    if denied:
        return denied

    if not config.payments_enabled():
        return _json({"error": "Payments are not configured on this server."}, 503)

    amount = config.PRO_PRICE_PAISE
    if amount < MIN_AMOUNT_PAISE:
        return _json({"error": "Server price is below Razorpay's minimum (100 paise)."}, 500)

    sub = identity["sub"]
    receipt = f"pro_{sub[-10:]}_{int(time.time())}"[:40]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                ORDERS_URL,
                auth=(config.RAZORPAY_KEY_ID, config.RAZORPAY_KEY_SECRET),
                json={
                    "amount": amount,
                    "currency": config.PRO_CURRENCY,
                    "receipt": receipt,
                    "notes": {"plan": "pro"},
                },
            )
    except httpx.HTTPError:
        return _json({"error": "Could not reach the payment provider. Try again."}, 500)

    if response.status_code != 200:
        # Includes bad provider credentials: that is our fault, not the user's
        # session, so it is a 500 and never a 401 (which would log them out).
        try:
            detail = response.json().get("error", {}).get("description")
        except Exception:
            detail = None
        return _json({"error": detail or "The payment provider rejected the order."}, 500)

    order = response.json()
    order_id = order.get("id")
    if not order_id:
        return _json({"error": "The payment provider returned no order id."}, 500)

    storage.kv_put(
        _ORDER_KV,
        order_id,
        {"sub": sub, "amount": order.get("amount", amount), "status": "created"},
        ttl_seconds=_ORDER_TTL_SECONDS,
    )
    return _json(
        {
            "order_id": order_id,
            "amount": order.get("amount", amount),
            "currency": order.get("currency", config.PRO_CURRENCY),
            # The key id is public by design; the secret is never returned.
            "key_id": config.RAZORPAY_KEY_ID,
            "plan": "pro",
            "period_days": config.PRO_PERIOD_DAYS,
        }
    )


@mcp.custom_route("/api/verify-payment", methods=["POST", "OPTIONS"])
async def api_verify_payment(request):
    """Verify Razorpay's signature and, only if it matches, upgrade the account."""
    if request.method == "OPTIONS":
        return _json({})

    identity, denied = await _bearer_identity(request, _CORS)
    if denied:
        return denied

    if not config.payments_enabled():
        return _json({"error": "Payments are not configured on this server."}, 503)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    order_id = str(body.get("razorpay_order_id") or "").strip()
    payment_id = str(body.get("razorpay_payment_id") or "").strip()
    signature = str(body.get("razorpay_signature") or "").strip()
    if not (order_id and payment_id and signature):
        return _json(
            {"error": "razorpay_order_id, razorpay_payment_id and razorpay_signature are required."},
            400,
        )

    sub = identity["sub"]
    order, _ = storage.kv_get(_ORDER_KV, order_id)
    if not order or order.get("sub") != sub:
        # Unknown, expired, or someone else's order: same answer for all three.
        return _json({"error": "Unknown order."}, 400)

    expected = compute_signature(order_id, payment_id, config.RAZORPAY_KEY_SECRET)
    if not hmac.compare_digest(expected, signature):
        return _json({"error": "Payment signature mismatch. Nothing was charged to your plan."}, 400)

    result = await apply_paid_order(sub, order_id, payment_id)
    if result.get("already_applied"):
        # Same payment verified twice (retry, double click, or the webhook got
        # there first): report success without extending again.
        return _json(
            {
                "success": True,
                "already_applied": True,
                "plan": result.get("plan"),
                "subscription_ends_at": result.get("subscription_ends_at"),
            }
        )
    if not result.get("applied"):
        return _json({"error": "Unknown order."}, 400)
    ends_at = result["subscription_ends_at"]

    return _json(
        {
            "success": True,
            "plan": "pro",
            "subscription_ends_at": ends_at,
            "payment_id": payment_id,
        }
    )


def _webhook_signature_ok(raw_body: bytes, header: str) -> bool:
    """Razorpay signs the raw request body with HMAC-SHA256 using the webhook secret."""
    expected = hmac.new(
        config.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, (header or "").strip())


@mcp.custom_route("/api/razorpay-webhook", methods=["POST"])
async def api_razorpay_webhook(request):
    """Razorpay -> Setu. Applies a captured payment even if the browser never reported it.

    Configure in Razorpay Dashboard -> Settings -> Webhooks:
      URL     https://<your-api-domain>/api/razorpay-webhook
      Events  payment.captured, order.paid
      Secret  the value of RAZORPAY_WEBHOOK_SECRET

    Answers 200 for anything it deliberately ignores so Razorpay does not retry
    it forever; 400 only for a bad signature or an unreadable body.
    """
    if not config.RAZORPAY_WEBHOOK_SECRET:
        return JSONResponse({"error": "Webhook is not configured."}, status_code=503)

    raw = await request.body()
    if not _webhook_signature_ok(raw, request.headers.get("x-razorpay-signature", "")):
        return JSONResponse({"error": "Invalid signature."}, status_code=400)

    try:
        event = json.loads(raw)
    except Exception:
        return JSONResponse({"error": "Invalid JSON."}, status_code=400)

    name = event.get("event")
    if name not in ("payment.captured", "order.paid"):
        return JSONResponse({"status": "ignored", "event": name})

    entities = (event.get("payload") or {})
    payment = ((entities.get("payment") or {}).get("entity")) or {}
    order_entity = ((entities.get("order") or {}).get("entity")) or {}
    order_id = payment.get("order_id") or order_entity.get("id")
    payment_id = payment.get("id")
    if not (order_id and payment_id):
        return JSONResponse({"status": "ignored", "reason": "missing ids"})

    order, _ = storage.kv_get(_ORDER_KV, order_id)
    if not order:
        # Not one of ours (or forgotten). Acknowledge so it is not retried.
        return JSONResponse({"status": "ignored", "reason": "unknown order"})

    if payment.get("status") not in (None, "captured"):
        return JSONResponse({"status": "ignored", "reason": "payment not captured"})
    # The amount paid must be the amount we asked for.
    if int(payment.get("amount") or order.get("amount") or 0) != int(order.get("amount") or 0):
        return JSONResponse({"status": "ignored", "reason": "amount mismatch"})

    result = await apply_paid_order(order["sub"], order_id, payment_id)
    return JSONResponse(
        {
            "status": "applied" if result.get("applied") else "already_applied",
            "order_id": order_id,
        }
    )
